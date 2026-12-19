"""Staged Locust load test against a disposable copy of benchmarks/bench.db.

Copies the seeded DB to benchmarks/load.db, starts a dedicated server, logs in
once, then runs warm-up (10 users, 10s) and 10/25/50-user stages (30s each).
Raw Locust CSV and stdout files are saved under benchmarks/raw/. The load DB
and its WAL/SHM files are removed on exit. Never touches synapse_lab.db or
bgc_lab.db.
"""
import csv
import json
import os
import pathlib
import socket
import sqlite3
import subprocess
import sys
import time

import requests

BENCH_DIR = pathlib.Path(__file__).resolve().parent
REPO_ROOT = BENCH_DIR.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(BENCH_DIR) not in sys.path:
    sys.path.insert(0, str(BENCH_DIR))

from common import (  # noqa: E402
    DEFAULT_DB, DEMO_MEMBER, RAW_DIR, STAGE_AWARD_ITEMS,
    require_benchmark_path, utc_stamp,
)

SOURCE_DB = require_benchmark_path(DEFAULT_DB)
LOAD_DB = require_benchmark_path(BENCH_DIR / "load.db")
LOCUSTFILE = BENCH_DIR / "locustfile.py"

# Spawn rate equals target users so each stage holds its target concurrency for
# essentially the whole timed window.
STAGES = (
    {"name": "warmup", "users": 10, "duration_s": 10, "steady_state": False},
    {"name": "10", "users": 10, "duration_s": 30, "steady_state": True},
    {"name": "25", "users": 25, "duration_s": 30, "steady_state": True},
    {"name": "50", "users": 50, "duration_s": 30, "steady_state": True},
)


def cleanup_load_db():
    for suffix in ("", "-wal", "-shm"):
        pathlib.Path(str(LOAD_DB) + suffix).unlink(missing_ok=True)


def free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def copy_seeded_db():
    cleanup_load_db()
    src = sqlite3.connect(str(SOURCE_DB))
    dst = sqlite3.connect(str(LOAD_DB))
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    conn = sqlite3.connect(str(LOAD_DB))
    try:
        tables = (
            "app_user", "session", "login_throttle", "app_setting", "item",
            "quote", "purchase_order", "lot", "audit_log",
        )
        counts = {
            table: conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            for table in tables
        }
        user_version = conn.execute("PRAGMA user_version").fetchone()[0]
        journal_mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
    finally:
        conn.close()
    return {
        "source_db": str(SOURCE_DB),
        "load_db": str(LOAD_DB),
        "row_counts": counts,
        "total_rows": sum(counts.values()),
        "user_version": user_version,
        "journal_mode": journal_mode,
    }


def wait_for_health(base, proc, deadline_sec=25):
    deadline = time.time() + deadline_sec
    last_error = None
    while time.time() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(
                f"load server exited early with code {proc.returncode}"
            )
        try:
            response = requests.get(base + "/health", timeout=0.5)
            if response.status_code == 200:
                return response
            last_error = f"status={response.status_code}"
        except requests.RequestException as exc:
            last_error = repr(exc)
        time.sleep(0.1)
    raise RuntimeError(f"load server not healthy in {deadline_sec}s: {last_error}")


def extract_stage_metrics(stats_path, failures_path):
    with open(stats_path, encoding="utf-8", newline="") as fh:
        rows = list(csv.DictReader(fh))
    rows_by_name = {row["Name"]: row for row in rows}
    if "Aggregated" not in rows_by_name:
        raise RuntimeError(f"Aggregated row missing from {stats_path}")

    def numeric(row, column):
        return float(row[column])

    def summarize(row):
        request_count = int(float(row["Request Count"]))
        failure_count = int(float(row["Failure Count"]))
        return {
            "request_count": request_count,
            "failure_count": failure_count,
            "error_rate_pct": round(
                (failure_count / request_count * 100.0) if request_count else 0.0,
                4,
            ),
            "requests_per_sec": round(numeric(row, "Requests/s"), 4),
            "failures_per_sec": round(numeric(row, "Failures/s"), 4),
            "median_ms": round(numeric(row, "Median Response Time"), 2),
            "avg_ms": round(numeric(row, "Average Response Time"), 2),
            "min_ms": round(numeric(row, "Min Response Time"), 2),
            "p95_ms": round(numeric(row, "95%"), 2),
            "p99_ms": round(numeric(row, "99%"), 2),
            "max_ms": round(numeric(row, "Max Response Time"), 2),
        }

    endpoints = {
        name: summarize(row)
        for name, row in rows_by_name.items()
        if name != "Aggregated"
    }
    slowest_by_p95 = max(
        endpoints.items(), key=lambda pair: (pair[1]["p95_ms"], pair[1]["avg_ms"])
    )
    slowest_by_avg = max(
        endpoints.items(), key=lambda pair: (pair[1]["avg_ms"], pair[1]["p95_ms"])
    )
    with open(failures_path, encoding="utf-8", newline="") as fh:
        failures = list(csv.DictReader(fh))
    return {
        "aggregated": summarize(rows_by_name["Aggregated"]),
        "endpoints": endpoints,
        "slowest_endpoint_by_p95": {
            "name": slowest_by_p95[0], **slowest_by_p95[1]
        },
        "slowest_endpoint_by_avg": {
            "name": slowest_by_avg[0], **slowest_by_avg[1]
        },
        "failure_rows": failures,
    }


def main():
    stamp = utc_stamp()
    RAW_DIR.mkdir(parents=True, exist_ok=True)
    if not SOURCE_DB.exists():
        raise SystemExit("run python benchmarks/seed.py first")

    server_log_path = RAW_DIR / f"load_server_{stamp}.log"
    server_log_handle = None
    proc = None
    summary = {
        "timestamp_utc": stamp,
        "dataset": "seeded synthetic local benchmark",
        "source_db": str(SOURCE_DB),
        "load_db": str(LOAD_DB),
        "locust_version": "2.48.0",
        "method": {
            "wait_time": "between(0.1, 0.2) seconds",
            "task_weights": {
                "GET /api/items?q=...": 5,
                "POST /api/items/{id}/restock": 2,
                "POST /api/items/{id}/consume": 2,
                "POST /api/quotes/{id}/award": 1,
            },
            "spawn_rate": "equal to target user count per stage",
            "note": (
                "Each stage is a fresh Locust process; warm-up is not included "
                "in steady-state metrics. Login runs once outside Locust."
            ),
        },
        "stages": [],
    }
    stage_results = []
    try:
        summary["load_db_copy"] = copy_seeded_db()
        port = free_port()
        base = f"http://127.0.0.1:{port}"
        env = os.environ.copy()
        env.update({
            "DB_PATH": str(LOAD_DB),
            "HOST": "127.0.0.1",
            "PORT": str(port),
            "PYTHONUNBUFFERED": "1",
        })
        # File output avoids stalling uvicorn when access logs outgrow a pipe.
        server_log_handle = server_log_path.open("w", encoding="utf-8")
        proc = subprocess.Popen(
            [sys.executable, "run.py"],
            cwd=str(REPO_ROOT),
            env=env,
            stdout=server_log_handle,
            stderr=subprocess.STDOUT,
            text=True,
        )
        health = wait_for_health(base, proc)
        summary["server"] = {
            "base_url": base,
            "health_status": health.status_code,
            "health_body": health.json(),
            "server_log": str(server_log_path),
        }

        login_start = time.perf_counter()
        login = requests.post(
            base + "/api/login",
            json=DEMO_MEMBER,
            timeout=30,
        )
        login_ms = (time.perf_counter() - login_start) * 1000.0
        if login.status_code != 200:
            raise RuntimeError(f"login failed: {login.status_code} {login.text}")
        session_token = login.cookies.get("synapse_session")
        csrf_token = login.cookies.get("synapse_csrf")
        if not session_token or not csrf_token:
            raise RuntimeError("login did not return session and CSRF cookies")
        summary["login"] = {
            "status": login.status_code,
            "elapsed_ms": round(login_ms, 2),
            "note": "PBKDF2 210k login performed once outside Locust; excluded from RPS",
        }

        for stage in STAGES:
            name = stage["name"]
            prefix = RAW_DIR / f"load_{stamp}_{name}"
            stdout_path = RAW_DIR / f"load_{stamp}_{name}_stdout.txt"
            stage_env = env.copy()
            stage_env.update({
                "BENCH_STAGE": name,
                "BENCH_RUN_ID": stamp,
                "BENCH_SESSION_TOKEN": session_token,
                "BENCH_CSRF_TOKEN": csrf_token,
            })
            cmd = [
                sys.executable, "-m", "locust",
                "-f", str(LOCUSTFILE),
                "--headless",
                "--host", base,
                "--users", str(stage["users"]),
                "--spawn-rate", str(stage["users"]),
                "--run-time", f"{stage['duration_s']}s",
                "--only-summary",
                "--csv", str(prefix),
                "--csv-full-history",
                "--stop-timeout", "5",
                "--exit-code-on-error", "1",
            ]
            started_at = time.time()
            with open(stdout_path, "w", encoding="utf-8") as out:
                completed = subprocess.run(
                    cmd,
                    cwd=str(REPO_ROOT),
                    env=stage_env,
                    stdout=out,
                    stderr=subprocess.STDOUT,
                    timeout=stage["duration_s"] + 30,
                )
            raw_stats = pathlib.Path(str(prefix) + "_stats.csv")
            raw_history = pathlib.Path(str(prefix) + "_stats_history.csv")
            raw_failures = pathlib.Path(str(prefix) + "_failures.csv")
            metrics = extract_stage_metrics(raw_stats, raw_failures)
            result = {
                "name": name,
                "users": stage["users"],
                "duration_s": stage["duration_s"],
                "steady_state": stage["steady_state"],
                "started_unix": round(started_at, 3),
                "returncode": completed.returncode,
                "quote_pool_size": (
                    (STAGE_AWARD_ITEMS[name][1] - STAGE_AWARD_ITEMS[name][0] + 1)
                ),
                "raw": {
                    "stdout": str(stdout_path),
                    "stats_csv": str(raw_stats),
                    "stats_history_csv": str(raw_history),
                    "failures_csv": str(raw_failures),
                },
                "metrics": metrics,
            }
            stage_results.append(result)
            summary["stages"].append(result)
            # HTTP-level failures are measured benchmark results (recorded in
            # the raw CSV/JSON); only a missing or corrupted Locust run aborts.
            if completed.returncode != 0 and not metrics["failure_rows"]:
                raise RuntimeError(
                    f"stage {name} exited {completed.returncode} without "
                    "a Locust failure report"
                )
            if metrics["failure_rows"]:
                result["application_http_failures_observed"] = sum(
                    int(row["Occurrences"]) for row in metrics["failure_rows"]
                )

        summary["steady_state_stages"] = [
            {
                "name": item["name"],
                "users": item["users"],
                "duration_s": item["duration_s"],
                **item["metrics"]["aggregated"],
                "slowest_endpoint_by_p95": item["metrics"][
                    "slowest_endpoint_by_p95"
                ]["name"],
            }
            for item in stage_results if item["steady_state"]
        ]
    finally:
        if proc is not None:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)
        if server_log_handle is not None:
            server_log_handle.close()
        cleanup_load_db()
        summary["cleanup"] = {
            "load_db_removed": not pathlib.Path(str(LOAD_DB)).exists(),
            "load_db_wal_removed": not pathlib.Path(str(LOAD_DB) + "-wal").exists(),
            "load_db_shm_removed": not pathlib.Path(str(LOAD_DB) + "-shm").exists(),
        }
        summary_path = RAW_DIR / f"load_run_{stamp}.json"
        summary_path.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
        summary["raw_summary"] = str(summary_path)

    print(json.dumps(summary, indent=2))
    print(f"raw_summary={summary['raw_summary']}")


if __name__ == "__main__":
    main()
