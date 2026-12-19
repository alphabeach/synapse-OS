"""Fixed write-overhead microbenchmark: pre-v3 indexes vs post-v3 indexes.

Uses disposable copies of benchmarks/bench.db; never touches the source DB.
Each workload runs 50 warm-up + 500 measured BEGIN IMMEDIATE transactions.
"""
import json
import pathlib
import sqlite3
import statistics
import sys
import time

BENCH_DIR = pathlib.Path(__file__).resolve().parent
REPO_ROOT = BENCH_DIR.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(BENCH_DIR) not in sys.path:
    sys.path.insert(0, str(BENCH_DIR))

from common import DEFAULT_DB, require_benchmark_path, utc_stamp, write_raw_json  # noqa: E402
import query_bench as qb  # noqa: E402

SOURCE = require_benchmark_path(DEFAULT_DB)
WARMUP = 50
MEASURED = 500
V3_INDEXES = ("idx_lot_expiring", "idx_po_chase")


def copy_db(tag, drop_v3):
    path = require_benchmark_path(BENCH_DIR / f"_write_{tag}.db")
    for suffix in ("", "-wal", "-shm"):
        pathlib.Path(str(path) + suffix).unlink(missing_ok=True)
    src = sqlite3.connect(str(SOURCE))
    dst = sqlite3.connect(str(path))
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    conn = qb.open_conn(path)
    try:
        if drop_v3:
            for name in V3_INDEXES:
                conn.execute(f"DROP INDEX IF EXISTS {name}")
            conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()
    return path


def cleanup(path):
    for suffix in ("", "-wal", "-shm"):
        pathlib.Path(str(path) + suffix).unlink(missing_ok=True)


def summarize(samples_ms, total_ms):
    ordered = sorted(samples_ms)
    return {
        "ops": len(samples_ms),
        "total_ms": round(total_ms, 4),
        "avg_ms": round(statistics.fmean(samples_ms), 4),
        "median_ms": round(statistics.median(samples_ms), 4),
        "min_ms": round(ordered[0], 4),
        "p95_ms": round(qb.percentile(ordered, 95), 4),
        "max_ms": round(ordered[-1], 4),
        "ops_per_sec": round(len(samples_ms) / (total_ms / 1000.0), 2),
    }


def run_txn(conn, work):
    conn.execute("BEGIN IMMEDIATE")
    work()
    conn.execute(
        """INSERT INTO audit_log
               (occurred_at, user_id, username, action, entity_type, entity_id, detail)
           VALUES (datetime('now', '+8 hours'), 2, 'member', 'bench.write',
                   'benchmark', 1, 'write overhead')"""
    )
    conn.commit()


def run_workload(path, audit_count_start):
    conn = qb.open_conn(path)
    try:
        high_item = 7001
        lot_id = conn.execute(
            """SELECT id FROM lot WHERE item_id = ? AND quantity > 0
                ORDER BY expiry_date, id LIMIT 1""",
            (high_item,),
        ).fetchone()[0]
        po_id = conn.execute(
            """SELECT id FROM purchase_order
                WHERE is_import = 1 AND status NOT IN ('received', 'cancelled')
                ORDER BY id LIMIT 1"""
        ).fetchone()[0]

        def consume():
            conn.execute(
                "UPDATE item SET quantity_on_hand = quantity_on_hand - 1 WHERE id = ?",
                (high_item,),
            )
            conn.execute(
                "UPDATE lot SET quantity = quantity - 1 WHERE id = ? AND quantity > 0",
                (lot_id,),
            )

        restock_seq = 0

        def restock():
            nonlocal restock_seq
            restock_seq += 1
            conn.execute(
                """INSERT INTO lot
                       (item_id, lot_number, expiry_date, quantity, location,
                        cold_chain_ok, received_date)
                   VALUES (?, ?, date('now', '+8 hours', '+400 day'), 10,
                           'Write bench', 1, date('now', '+8 hours'))""",
                (high_item, f"WRITE-{restock_seq:06d}"),
            )
            conn.execute(
                "UPDATE item SET quantity_on_hand = quantity_on_hand + 10 WHERE id = ?",
                (high_item,),
            )

        def followup():
            conn.execute(
                "UPDATE purchase_order SET last_followup_at = datetime('now') WHERE id = ?",
                (po_id,),
            )

        results = {}
        for name, work in (
            ("consume_transaction", consume),
            ("restock_transaction", restock),
            ("followup_transaction", followup),
        ):
            for _ in range(WARMUP):
                run_txn(conn, work)
            samples = []
            total_start = time.perf_counter_ns()
            for _ in range(MEASURED):
                t0 = time.perf_counter_ns()
                run_txn(conn, work)
                samples.append((time.perf_counter_ns() - t0) / 1_000_000)
            total_ms = (time.perf_counter_ns() - total_start) / 1_000_000
            results[name] = summarize(samples, total_ms)
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        audit_added = (
            conn.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0]
            - audit_count_start
        )
    finally:
        conn.close()
    return results, audit_added


def main():
    if not SOURCE.exists():
        raise SystemExit("run python benchmarks/seed.py first")
    before_path = copy_db("before", drop_v3=True)
    after_path = copy_db("after", drop_v3=False)
    try:
        def index_names(path):
            conn = sqlite3.connect(str(path))
            try:
                return {
                    r[0] for r in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type = 'index'"
                    )
                }
            finally:
                conn.close()

        before_indices = index_names(before_path)
        after_indices = index_names(after_path)
        # Three workloads each add (WARMUP + MEASURED) audit rows.
        added = 3 * (WARMUP + MEASURED)
        before_base = 40_000
        before_results, before_added = run_workload(before_path, before_base)
        after_results, after_added = run_workload(after_path, before_base)
        delta = {}
        for name in before_results:
            b = before_results[name]
            a = after_results[name]
            delta[name] = {
                "avg_ms_change": round(a["avg_ms"] - b["avg_ms"], 4),
                "avg_pct_change": round((a["avg_ms"] - b["avg_ms"]) / b["avg_ms"] * 100, 2),
                "ops_per_sec_pct_change": round(
                    (a["ops_per_sec"] - b["ops_per_sec"]) / b["ops_per_sec"] * 100, 2
                ),
            }
        payload = {
            "timestamp_utc": utc_stamp(),
            "source_db": str(SOURCE),
            "method": (
                "disposable copies; 50 warm-up + 500 measured BEGIN IMMEDIATE "
                "transactions per workload; each transaction updates row(s) plus "
                "one audit_log insert and commits"
            ),
            "v3_indexes": list(V3_INDEXES),
            "before_v3_indexes_present": {
                name: name in before_indices for name in V3_INDEXES
            },
            "after_v3_indexes_present": {
                name: name in after_indices for name in V3_INDEXES
            },
            "before": before_results,
            "after": after_results,
            "delta": delta,
            "audit_rows_added_before": before_added,
            "audit_rows_added_after": after_added,
            "expected_audit_rows_added_each": added,
        }
    finally:
        cleanup(before_path)
        cleanup(after_path)
    out = write_raw_json("write_overhead", payload)
    print(json.dumps(payload, indent=2))
    print(f"raw_output={out}")


if __name__ == "__main__":
    main()
