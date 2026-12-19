"""Candidate index/query-rewrite experiments on disposable copies of bench.db.

Never writes to benchmarks/bench.db. Saves raw timings, plans, index page-size
deltas, timestamp-format checks, and chase equivalence checks under raw/.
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
WARM = 25


def make_copy(tag):
    path = require_benchmark_path(BENCH_DIR / f"_experiment_{tag}.db")
    for suffix in ("", "-wal", "-shm"):
        pathlib.Path(str(path) + suffix).unlink(missing_ok=True)
    src = sqlite3.connect(str(SOURCE))
    dst = sqlite3.connect(str(path))
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    # Start every scenario from a pre-v3 copy, even if seed used current schema.
    for name in ("idx_lot_available_fefo", "idx_item_status_name",
                 "idx_lot_expiring", "idx_po_chase", "idx_po_import_followup"):
        conn = qb.open_conn(path)
        try:
            conn.execute(f"DROP INDEX IF EXISTS {name}")
            conn.commit()
        finally:
            conn.close()
    return path


def cleanup(path):
    for suffix in ("", "-wal", "-shm"):
        pathlib.Path(str(path) + suffix).unlink(missing_ok=True)


def db_size(path):
    conn = sqlite3.connect(str(path))
    try:
        pages = conn.execute("PRAGMA page_count").fetchone()[0]
        page_size = conn.execute("PRAGMA page_size").fetchone()[0]
    finally:
        conn.close()
    return {
        "file_bytes": path.stat().st_size,
        "page_count": pages,
        "page_size": page_size,
        "allocated_bytes": pages * page_size,
    }


def apply_index(path, name, ddl):
    conn = qb.open_conn(path)
    try:
        before = db_size(path)
        conn.execute(ddl)
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()
    after = db_size(path)
    return {
        "index": name,
        "ddl": ddl,
        "pages_delta": after["page_count"] - before["page_count"],
        "allocated_bytes_delta": after["allocated_bytes"] - before["allocated_bytes"],
        "file_bytes_delta": after["file_bytes"] - before["file_bytes"],
        "db_after": after,
    }


def measure(path, sql, params=(), warm=WARM):
    conn = qb.open_conn(path)
    try:
        rows = conn.execute(sql, params).fetchall()
        row_count = len(rows)
        plan = [r["detail"] for r in conn.execute("EXPLAIN QUERY PLAN " + sql, params)]
        for _ in range(2):
            qb.run_query(conn, {"sql": sql, "params": list(params)})
        samples = []
        for _ in range(warm):
            t0 = time.perf_counter_ns()
            qb.run_query(conn, {"sql": sql, "params": list(params)})
            samples.append((time.perf_counter_ns() - t0) / 1_000_000)
    finally:
        conn.close()
    ordered = sorted(samples)
    return {
        "row_count": row_count,
        "plan": plan,
        "warm_ms": {
            "samples": len(samples),
            "avg_ms": round(statistics.fmean(samples), 4),
            "median_ms": round(statistics.median(samples), 4),
            "min_ms": round(ordered[0], 4),
            "p95_ms": round(qb.percentile(ordered, 95), 4),
            "max_ms": round(ordered[-1], 4),
        },
    }


def verify_chase_timestamp_and_equivalence():
    conn = sqlite3.connect(str(SOURCE))
    try:
        total = conn.execute("SELECT COUNT(*) FROM purchase_order").fetchone()[0]
        canonical = conn.execute(
            """SELECT COUNT(*) FROM purchase_order
                WHERE last_followup_at GLOB
                  '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9] [0-9][0-9]:[0-9][0-9]:[0-9][0-9]'"""
        ).fetchone()[0]
        has_t = conn.execute(
            "SELECT COUNT(*) FROM purchase_order WHERE last_followup_at LIKE '%T%'"
        ).fetchone()[0]
        has_tz = conn.execute(
            """SELECT COUNT(*) FROM purchase_order
                WHERE last_followup_at LIKE '%+%' OR last_followup_at LIKE '%Z'"""
        ).fetchone()[0]
        refs = [
            r[0] for r in conn.execute(
                """SELECT DISTINCT substr(last_followup_at, 1, 13) || ':00:00'
                     FROM purchase_order ORDER BY 1 LIMIT 5"""
            )
        ]
        refs.append(conn.execute("SELECT datetime('now')").fetchone()[0])
        comparisons = []
        old_sql = """
            SELECT p.id FROM purchase_order p
             WHERE p.is_import = 1
               AND p.status NOT IN ('received', 'cancelled')
               AND (julianday(?) - julianday(p.last_followup_at)) * 24 >= ?
             ORDER BY p.id
        """
        new_sql = """
            SELECT p.id FROM purchase_order p
             WHERE p.is_import = 1
               AND p.status NOT IN ('received', 'cancelled')
               AND p.last_followup_at <= datetime(?, ?)
             ORDER BY p.id
        """
        equal = True
        for ref in refs:
            for hours in (0, 1, 24, 48, 72, 168):
                old_ids = [r[0] for r in conn.execute(old_sql, (ref, hours))]
                new_ids = [r[0] for r in conn.execute(new_sql, (ref, f"-{hours} hours"))]
                same = old_ids == new_ids
                equal = equal and same
                comparisons.append({
                    "reference_now": ref,
                    "hours": hours,
                    "old_count": len(old_ids),
                    "new_count": len(new_ids),
                    "ids_identical": same,
                })
    finally:
        conn.close()
    return {
        "purchase_order_rows": total,
        "canonical_space_timestamp_rows": canonical,
        "contains_T_rows": has_t,
        "contains_timezone_suffix_rows": has_tz,
        "format_verified": canonical == total and has_t == 0 and has_tz == 0,
        "equivalence_all_cases": equal,
        "cases": comparisons,
    }


def main():
    if not SOURCE.exists():
        raise SystemExit("run python benchmarks/seed.py first")
    chase_check = verify_chase_timestamp_and_equivalence()
    if not chase_check["format_verified"] or not chase_check["equivalence_all_cases"]:
        raise SystemExit("chase rewrite preconditions failed")

    items_rewrite = qb.ITEMS_LIST_SQL.replace(
        "ORDER BY i.status = 'deprecated', i.name",
        "ORDER BY i.status, i.name",
    )
    items_search_rewrite = qb.ITEMS_SEARCH_SQL.replace(
        "ORDER BY i.status = 'deprecated', i.name",
        "ORDER BY i.status, i.name",
    )
    chase_rewrite = """
        SELECT p.id, p.supplier_name, p.status, i.name AS item,
               CAST((julianday('now') - julianday(p.last_followup_at)) * 24 AS INTEGER)
                   AS hours_since
          FROM purchase_order p JOIN item i ON i.id = p.item_id
         WHERE p.is_import = 1
           AND p.status NOT IN ('received', 'cancelled')
           AND p.last_followup_at <= datetime('now', ?)
         ORDER BY p.last_followup_at ASC
    """
    quotes_no_order = """
        SELECT q.*, i.name AS item
          FROM quote q JOIN item i ON i.id = q.item_id
    """

    lot_fefo_ddl = (
        "CREATE INDEX idx_lot_available_fefo ON lot"
        "(item_id, expiry_date, id, location) WHERE quantity > 0"
    )
    item_status_ddl = "CREATE INDEX idx_item_status_name ON item(status, name)"
    lot_expiry_ddl = (
        "CREATE INDEX idx_lot_expiring ON lot(expiry_date, id) WHERE quantity > 0"
    )
    po_chase_ddl = (
        "CREATE INDEX idx_po_chase ON purchase_order(last_followup_at) "
        "WHERE is_import = 1 AND status NOT IN ('received', 'cancelled')"
    )
    po_full_ddl = (
        "CREATE INDEX idx_po_import_followup ON purchase_order(is_import, last_followup_at)"
    )

    experiments = []
    index_sizes = []

    # Item list: FEFO covering partial index + status/name ordering rewrite.
    for tag, ddls, sql, params in (
        ("items_base", [], qb.ITEMS_LIST_SQL, []),
        ("items_fefo", [( "idx_lot_available_fefo", lot_fefo_ddl)], qb.ITEMS_LIST_SQL, []),
        ("items_order_rewrite_only", [], items_rewrite, []),
        ("items_status_index_only", [("idx_item_status_name", item_status_ddl)],
         items_rewrite, []),
        ("items_both", [("idx_lot_available_fefo", lot_fefo_ddl),
                        ("idx_item_status_name", item_status_ddl)], items_rewrite, []),
        ("items_search_both", [("idx_lot_available_fefo", lot_fefo_ddl),
                               ("idx_item_status_name", item_status_ddl)],
         items_search_rewrite, [qb.like_term("Reagent 01")]),
    ):
        path = make_copy(tag)
        try:
            applied = [apply_index(path, name, ddl) for name, ddl in ddls]
            if tag in ("items_fefo", "items_status_index_only", "items_both",
                       "items_search_both"):
                index_sizes.extend(applied)
            experiments.append({
                "scenario": tag,
                "query": "items_list" if "search" not in tag else "items_search",
                "result": measure(path, sql, params),
            })
        finally:
            cleanup(path)

    # Expiring lots.
    for tag, ddls, sql in (
        ("expiring_base", [], qb.EXPIRING_SQL),
        ("expiring_index", [("idx_lot_expiring", lot_expiry_ddl)], qb.EXPIRING_SQL),
    ):
        path = make_copy(tag)
        try:
            applied = [apply_index(path, name, ddl) for name, ddl in ddls]
            if tag == "expiring_index":
                index_sizes.extend(applied)
            experiments.append({
                "scenario": tag,
                "query": "dashboard_expiring",
                "result": measure(path, sql),
            })
        finally:
            cleanup(path)

    # Chase predicate/order rewrite and index variants.
    for tag, ddls, sql, params in (
        ("chase_base", [], qb.CHASE_SQL, [48]),
        ("chase_rewrite_only", [], chase_rewrite, ["-48 hours"]),
        ("chase_partial_index", [("idx_po_chase", po_chase_ddl)],
         chase_rewrite, ["-48 hours"]),
        ("chase_full_index", [("idx_po_import_followup", po_full_ddl)],
         chase_rewrite, ["-48 hours"]),
    ):
        path = make_copy(tag)
        try:
            applied = [apply_index(path, name, ddl) for name, ddl in ddls]
            if tag in ("chase_partial_index", "chase_full_index"):
                index_sizes.extend(applied)
            experiments.append({
                "scenario": tag,
                "query": "dashboard_chase",
                "result": measure(path, sql, params),
            })
        finally:
            cleanup(path)

    # Quotes list: redundant SQL ORDER BY removed (route sorts deterministically).
    for tag, sql in (
        ("quotes_base", qb.QUOTES_SQL),
        ("quotes_no_sql_order", quotes_no_order),
    ):
        path = make_copy(tag)
        try:
            experiments.append({
                "scenario": tag,
                "query": "quotes_list",
                "result": measure(path, sql),
            })
        finally:
            cleanup(path)

    payload = {
        "timestamp_utc": utc_stamp(),
        "source_db": str(SOURCE),
        "warm_samples": WARM,
        "chase_timestamp_and_equivalence": chase_check,
        "index_sizes": index_sizes,
        "experiments": experiments,
    }
    out = write_raw_json("index_experiment", payload)
    print(json.dumps(payload, indent=2))
    print(f"raw_output={out}")


if __name__ == "__main__":
    main()
