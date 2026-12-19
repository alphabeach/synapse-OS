"""50-way synchronized consume test against the real FastAPI server.

Dedicated benchmarks/concurrency.db is created fresh, seeded with stock=5 and
one lot=5, then removed after the raw proof is written.
"""
import collections
import inspect
import json
import os
import pathlib
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import requests

BENCH_DIR = pathlib.Path(__file__).resolve().parent
REPO_ROOT = BENCH_DIR.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(BENCH_DIR) not in sys.path:
    sys.path.insert(0, str(BENCH_DIR))

from common import RAW_DIR, require_benchmark_path, utc_stamp  # noqa: E402

CONCURRENCY = 50
INITIAL_STOCK = 5
DB_PATH = require_benchmark_path(BENCH_DIR / "concurrency.db")


def cleanup_db():
    for suffix in ("", "-wal", "-shm"):
        pathlib.Path(str(DB_PATH) + suffix).unlink(missing_ok=True)


def free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def seed_concurrency_db():
    cleanup_db()
    os.environ["DB_PATH"] = str(DB_PATH)
    import app.auth as app_auth
    import app.db as app_db

    app_db.DB_PATH = str(DB_PATH)
    app_db.init_db(seed_demo=False)
    conn = app_db.get_conn()
    try:
        salt, digest, iterations = app_auth.hash_password("lab-member-2026")
        conn.execute(
            """INSERT INTO app_user
                   (id, username, full_name, role, password_hash, password_salt, iterations)
               VALUES (1, 'member', 'Lab Scientist', 'member', ?, ?, ?)""",
            (digest, salt, iterations),
        )
        conn.executemany(
            "INSERT INTO app_setting (key, value) VALUES (?, ?)",
            [("boc_buffer_days", "7"), ("chase_hours", "48")],
        )
        conn.execute(
            """INSERT INTO item
                   (id, name, category, unit, quantity_on_hand, daily_burn_rate,
                    safety_stock, lead_time_days, unit_cost_php)
               VALUES (1, 'Concurrency Test SKU', 'reagent', 'vial', ?, 0, 0, 0, 100)""",
            (INITIAL_STOCK,),
        )
        conn.execute(
            """INSERT INTO lot
                   (id, item_id, lot_number, expiry_date, quantity, location,
                    cold_chain_ok, received_date)
               VALUES (1, 1, 'CONC-LOT-1', date('now', '+8 hours', '+365 day'),
                       ?, 'Bench A', 1, date('now', '+8 hours'))""",
            (INITIAL_STOCK,),
        )
        conn.commit()
        pragmas = {
            "journal_mode": conn.execute("PRAGMA journal_mode").fetchone()[0],
            "busy_timeout": conn.execute("PRAGMA busy_timeout").fetchone()[0],
            "foreign_keys": conn.execute("PRAGMA foreign_keys").fetchone()[0],
        }
        user_version = conn.execute("PRAGMA user_version").fetchone()[0]
    finally:
        conn.close()
    import app.routes.inventory as inventory
    import app.routes.quotes as quotes

    source_checks = {}
    for name, fn in (
        ("consume", inventory.consume),
        ("award_quote", quotes.award_quote),
    ):
        src = inspect.getsource(fn)
        source_checks[name] = {
            "uses_begin_immediate": 'conn.execute("BEGIN IMMEDIATE")' in src,
            "uses_get_conn_pragmas": "db.get_conn()" in src,
            "is_sync_def": not inspect.iscoroutinefunction(fn),
        }
    return {
        "pragmas_from_app_db_get_conn": pragmas,
        "schema_user_version": user_version,
        "source_checks": source_checks,
    }


def wait_for_health(base, proc, deadline_sec=25):
    deadline = time.time() + deadline_sec
    last_error = None
    while time.time() < deadline:
        if proc.poll() is not None:
            out = proc.stdout.read() if proc.stdout else ""
            raise RuntimeError(f"server exited early ({proc.returncode}): {out}")
        try:
            response = requests.get(base + "/health", timeout=0.5)
            if response.status_code == 200:
                return response
            last_error = f"status={response.status_code}"
        except requests.RequestException as exc:
            last_error = repr(exc)
        time.sleep(0.1)
    raise RuntimeError(f"server not healthy in {deadline_sec}s: {last_error}")


def fire(idx, base, cookies, headers, barrier):
    try:
        barrier.wait(timeout=30)
    except threading.BrokenBarrierError as exc:
        return {"i": idx, "error": f"barrier: {exc!r}"}
    start = time.perf_counter()
    try:
        response = requests.post(
            base + "/api/items/1/consume",
            json={"quantity": 1, "note": "concurrency-50"},
            cookies=cookies,
            headers=headers,
            timeout=30,
        )
        elapsed_ms = round((time.perf_counter() - start) * 1000, 2)
        try:
            body = response.json()
        except ValueError:
            body = {"raw": response.text}
        return {
            "i": idx,
            "status": response.status_code,
            "elapsed_ms": elapsed_ms,
            "body": body,
        }
    except Exception as exc:  # preserve transport failures in raw output
        return {
            "i": idx,
            "error": repr(exc),
            "elapsed_ms": round((time.perf_counter() - start) * 1000, 2),
        }


def db_reconcile():
    import app.db as app_db

    conn = app_db.get_conn()
    try:
        item = conn.execute(
            "SELECT quantity_on_hand, status FROM item WHERE id = 1"
        ).fetchone()
        lots = [
            dict(r) for r in conn.execute(
                "SELECT id, lot_number, quantity FROM lot WHERE item_id = 1 ORDER BY id"
            )
        ]
        audit = [
            dict(r) for r in conn.execute(
                """SELECT id, action, entity_type, entity_id, detail, username
                     FROM audit_log WHERE entity_type = 'item' AND entity_id = 1
                      AND action = 'stock.consume' ORDER BY id"""
            )
        ]
        other_audit = conn.execute(
            "SELECT COUNT(*) FROM audit_log WHERE action LIKE 'stock.%' "
            "AND NOT (entity_type = 'item' AND entity_id = 1 AND action = 'stock.consume')"
        ).fetchone()[0]
    finally:
        conn.close()
    consumed_from_ledger = 0
    for row in audit:
        detail = (row["detail"] or "").strip()
        if detail.startswith("-"):
            consumed_from_ledger += abs(int(detail.split()[0]))
    final_stock = item["quantity_on_hand"]
    lot_sum = sum(lot["quantity"] for lot in lots)
    return {
        "initial_stock": INITIAL_STOCK,
        "final_item_stock": final_stock,
        "item_status": item["status"],
        "lots": lots,
        "final_lot_sum": lot_sum,
        "consume_audit_rows": audit,
        "consume_audit_count": len(audit),
        "consumed_from_audit_ledger": consumed_from_ledger,
        "ledger_reconcile_initial_minus_consumed": INITIAL_STOCK - consumed_from_ledger,
        "ledger_matches_final_stock": INITIAL_STOCK - consumed_from_ledger == final_stock,
        "unrelated_stock_audit_rows": other_audit,
    }


def main():
    stamp = utc_stamp()
    RAW_DIR.mkdir(parents=True, exist_ok=True)
    raw_path = RAW_DIR / f"concurrency_{stamp}.txt"
    server_log_path = RAW_DIR / f"concurrency_server_{stamp}.log"
    proc = None
    server_log_handle = None
    raw = {}
    try:
        raw["environment_checks"] = seed_concurrency_db()
        port = free_port()
        base = f"http://127.0.0.1:{port}"
        env = os.environ.copy()
        env.update({
            "DB_PATH": str(DB_PATH),
            "HOST": "127.0.0.1",
            "PORT": str(port),
            "PYTHONUNBUFFERED": "1",
        })
        # Direct to a file: an undrained stdout pipe blocks uvicorn's event loop
        # after enough access-log lines and stalls concurrent requests.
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
        raw["server"] = {
            "base_url": base,
            "health_status": health.status_code,
            "health_body": health.json(),
            "db_path": str(DB_PATH),
        }

        login = requests.post(
            base + "/api/login",
            json={"username": "member", "password": "lab-member-2026"},
            timeout=30,
        )
        raw["login"] = {"status": login.status_code, "body": login.json()}
        if login.status_code != 200:
            raise RuntimeError(f"login failed: {login.status_code} {login.text}")
        session_cookie = login.cookies.get("synapse_session")
        csrf_cookie = login.cookies.get("synapse_csrf")
        cookies = {
            "synapse_session": session_cookie,
            "synapse_csrf": csrf_cookie,
        }
        headers = {"X-CSRF-Token": csrf_cookie}

        # Short-lived SQLite trace on the app connection confirms the PRAGMAs
        # and transaction statement before the HTTP test.
        traced = []
        import app.db as app_db
        conn = app_db.get_conn()
        try:
            conn.set_trace_callback(lambda sql: traced.append(sql))
            conn.execute("PRAGMA journal_mode").fetchone()
            conn.execute("PRAGMA busy_timeout").fetchone()
            conn.execute("BEGIN IMMEDIATE")
            conn.rollback()
        finally:
            conn.set_trace_callback(None)
            conn.close()
        raw["traced_pragmas_and_begin"] = traced

        barrier = threading.Barrier(CONCURRENCY)
        with ThreadPoolExecutor(max_workers=CONCURRENCY) as pool:
            futures = [
                pool.submit(fire, idx, base, cookies, headers, barrier)
                for idx in range(CONCURRENCY)
            ]
            results = [future.result(timeout=60) for future in futures]
        results.sort(key=lambda item: item.get("i", -1))
        raw["concurrency"] = {
            "fired": CONCURRENCY,
            "synchronization": "threading.Barrier(50); one HTTP POST per thread",
            "request": {
                "method": "POST",
                "path": "/api/items/1/consume",
                "json": {"quantity": 1, "note": "concurrency-50"},
                "auth": "member session cookie + matching X-CSRF-Token header",
            },
            "responses": results,
        }
        raw["reconciliation"] = db_reconcile()

        statuses = collections.Counter(
            r.get("status", f"ERROR:{r.get('error')}") for r in results
        )
        successes = [r for r in results if r.get("status") == 200]
        rejections = [r for r in results if r.get("status") == 400]
        insufficient = [
            r for r in rejections
            if "insufficient stock" in str(r.get("body", {}).get("detail", ""))
        ]
        server_errors = [
            r for r in results
            if isinstance(r.get("status"), int) and r["status"] >= 500
        ]
        transport_errors = [r for r in results if "error" in r]
        rec = raw["reconciliation"]
        checks = {
            "exactly_5_successes": len(successes) == 5,
            "exactly_45_insufficient_400s": len(insufficient) == 45,
            "zero_5xx": len(server_errors) == 0,
            "zero_transport_errors": len(transport_errors) == 0,
            "final_item_stock_zero": rec["final_item_stock"] == 0,
            "final_lot_sum_zero": rec["final_lot_sum"] == 0,
            "consume_audit_count_5": rec["consume_audit_count"] == 5,
            "consumed_from_ledger_5": rec["consumed_from_audit_ledger"] == 5,
            "ledger_5_minus_5_zero": rec["ledger_reconcile_initial_minus_consumed"] == 0,
            "ledger_matches_final_stock": rec["ledger_matches_final_stock"],
            "pragma_journal_mode_wal": raw["environment_checks"][
                "pragmas_from_app_db_get_conn"
            ]["journal_mode"] == "wal",
            "pragma_busy_timeout_5000": raw["environment_checks"][
                "pragmas_from_app_db_get_conn"
            ]["busy_timeout"] == 5000,
            "consume_and_award_begin_immediate": all(
                c["uses_begin_immediate"] for c in raw["environment_checks"][
                    "source_checks"
                ].values()
            ),
        }
        raw["summary"] = {
            "status_counts": dict(statuses),
            "success_count": len(successes),
            "rejection_count": len(rejections),
            "insufficient_stock_count": len(insufficient),
            "server_errors": len(server_errors),
            "transport_errors": len(transport_errors),
            "sample_success_body": successes[0]["body"] if successes else None,
            "sample_rejection_body": rejections[0]["body"] if rejections else None,
        }
        raw["checks"] = checks
        raw["all_checks_passed"] = all(checks.values())
        raw["timestamp_utc"] = stamp

        lines = [
            "Synapse OS concurrency / overselling proof (seeded synthetic local benchmark)",
            f"timestamp_utc={stamp}",
            f"db_path={DB_PATH}",
            "environment_checks=" + json.dumps(raw["environment_checks"], indent=2),
            "server=" + json.dumps(raw["server"], indent=2),
            "login=" + json.dumps(raw["login"], indent=2),
            "traced=" + json.dumps(raw["traced_pragmas_and_begin"], indent=2),
            "summary=" + json.dumps(raw["summary"], indent=2),
            "checks=" + json.dumps(checks, indent=2),
            "reconciliation=" + json.dumps(rec, indent=2),
            "responses=" + json.dumps(results, indent=2),
            f"all_checks_passed={raw['all_checks_passed']}",
        ]
        raw_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        print("\n".join(lines[:8]))
        print(f"raw_output={raw_path}")
        if not raw["all_checks_passed"]:
            raise AssertionError(json.dumps(checks, indent=2))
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
        cleanup_db()
        if server_log_path.exists():
            print(f"server_log={server_log_path}")


if __name__ == "__main__":
    main()
