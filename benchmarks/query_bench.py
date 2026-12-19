"""SQL query benchmark matching Synapse Lab Ops route/alert SQL exactly.

Measures cold (fresh SQLite connection per sample, connection setup excluded)
vs warm (same connection, one untimed warm-up then N repeats) query latency,
plus EXPLAIN QUERY PLAN, row counts, and DB file/page metrics.
"""
import argparse
import json
import os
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

from common import (  # noqa: E402
    DEFAULT_DB, SEARCH_TERMS, require_benchmark_path, utc_stamp,
    write_raw_json,
)

ITEMS_LIST_SQL = """
    SELECT i.*, (
        SELECT l.location FROM lot l
         WHERE l.item_id = i.id AND l.quantity > 0
         ORDER BY l.expiry_date, l.id LIMIT 1
    ) AS storage_location
      FROM item i
     ORDER BY i.status = 'deprecated', i.name
"""
ITEMS_SEARCH_SQL = """
    SELECT i.*, (
        SELECT l.location FROM lot l
         WHERE l.item_id = i.id AND l.quantity > 0
         ORDER BY l.expiry_date, l.id LIMIT 1
    ) AS storage_location
      FROM item i
     WHERE i.name LIKE ? ESCAPE '\\'
     ORDER BY i.status = 'deprecated', i.name
"""
LOW_STOCK_SQL = """
    SELECT id, name, unit, quantity_on_hand, daily_burn_rate,
           safety_stock, lead_time_days
      FROM item WHERE status = 'active'
"""
EXPIRING_SQL = """
    SELECT l.id AS lot_id, l.lot_number, l.expiry_date, l.quantity,
           i.id AS item_id, i.name AS item
      FROM lot l JOIN item i ON i.id = l.item_id
     WHERE l.quantity > 0 AND i.status = 'active'
       AND l.expiry_date <= date('now', '+8 hours', '+30 day')
     ORDER BY l.expiry_date, l.id
"""
CHASE_SQL = """
    SELECT p.id, p.supplier_name, p.status, i.name AS item,
           CAST((julianday('now') - julianday(p.last_followup_at)) * 24 AS INTEGER)
               AS hours_since
      FROM purchase_order p JOIN item i ON i.id = p.item_id
     WHERE p.is_import = 1
       AND p.status NOT IN ('received', 'cancelled')
       AND p.last_followup_at <= datetime('now', ?)
     ORDER BY p.last_followup_at ASC
"""
OPEN_POS_SQL = """
    SELECT COUNT(*) FROM purchase_order
     WHERE status NOT IN ('received', 'cancelled')
"""
SPEND_SQL = """
    SELECT COALESCE(SUM(landed_cost_php), 0)
      FROM purchase_order WHERE status = 'received'
"""
ACTIVE_ITEMS_SQL = "SELECT COUNT(*) FROM item WHERE status = 'active'"
QUOTES_SQL = """
    SELECT q.*, i.name AS item
      FROM quote q JOIN item i ON i.id = q.item_id
     ORDER BY q.item_id,
              CASE q.status WHEN 'primary' THEN 0 WHEN 'backup' THEN 1
                            WHEN 'draft' THEN 2 ELSE 3 END, q.id
"""
PO_LIST_SQL = """
    SELECT p.*, i.name AS item, i.unit, q.supplier_type,
           CAST((julianday('now') - julianday(p.last_followup_at)) * 24
                AS INTEGER) AS hours_since
      FROM purchase_order p
      JOIN item i ON i.id = p.item_id
      JOIN quote q ON q.id = p.quote_id
     ORDER BY p.id DESC
"""
SETTING_SQL = "SELECT value FROM app_setting WHERE key = ?"


def like_term(term: str) -> str:
    for ch in ("\\", "%", "_"):
        term = term.replace(ch, "\\" + ch)
    return f"%{term}%"


QUERIES = [
    {
        "name": "items_list",
        "source": "app/routes/inventory.py GET /api/items (no q)",
        "sql": ITEMS_LIST_SQL,
        "params": [],
    },
    {
        "name": "items_search",
        "source": "app/routes/inventory.py GET /api/items?q=Reagent 01",
        "sql": ITEMS_SEARCH_SQL,
        "params": [like_term(SEARCH_TERMS[0])],
    },
    {
        "name": "dashboard_low_stock",
        "source": "app/alerts.py low_stock()",
        "sql": LOW_STOCK_SQL,
        "params": [],
    },
    {
        "name": "dashboard_expiring",
        "source": "app/alerts.py expiring()",
        "sql": EXPIRING_SQL,
        "params": [],
    },
    {
        "name": "dashboard_chase",
        "source": "app/alerts.py chase()",
        "sql": CHASE_SQL,
        "params": ["-48 hours"],
    },
    {
        "name": "dashboard_open_pos",
        "source": "app/alerts.py attention() open_pos",
        "sql": OPEN_POS_SQL,
        "params": [],
    },
    {
        "name": "dashboard_spend",
        "source": "app/alerts.py attention() spend",
        "sql": SPEND_SQL,
        "params": [],
    },
    {
        "name": "dashboard_active_items",
        "source": "app/alerts.py attention() active_items",
        "sql": ACTIVE_ITEMS_SQL,
        "params": [],
    },
    {
        "name": "dashboard_attention_db",
        "source": "app/alerts.py attention() all SQL statements in one pass",
        "steps": [
            (SETTING_SQL, ["boc_buffer_days"]),
            (SETTING_SQL, ["chase_hours"]),
            (LOW_STOCK_SQL, []),
            (EXPIRING_SQL, []),
            (CHASE_SQL, ["-48 hours"]),
            (OPEN_POS_SQL, []),
            (SPEND_SQL, []),
            (ACTIVE_ITEMS_SQL, []),
        ],
    },
    {
        "name": "quotes_list",
        "source": "app/routes/quotes.py GET /api/quotes (no item_id)",
        "sql": QUOTES_SQL,
        "params": [],
    },
    {
        "name": "po_list",
        "source": "app/routes/customs.py GET /api/purchase-orders",
        "sql": PO_LIST_SQL,
        "params": [],
    },
]


def open_conn(db_path):
    conn = sqlite3.connect(str(db_path), timeout=5.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 5000")
    conn.execute("PRAGMA journal_mode = WAL")
    return conn


def run_query(conn, query):
    if "steps" in query:
        for sql, params in query["steps"]:
            conn.execute(sql, params).fetchall()
        return None
    return conn.execute(query["sql"], query["params"]).fetchall()


def percentile(sorted_values, pct):
    if not sorted_values:
        return None
    rank = max(1, int((pct / 100.0) * len(sorted_values) + 0.999999))
    return sorted_values[min(rank - 1, len(sorted_values) - 1)]


def summarize_ms(samples):
    ordered = sorted(samples)
    return {
        "samples": len(samples),
        "avg_ms": round(statistics.fmean(samples), 4),
        "min_ms": round(ordered[0], 4),
        "median_ms": round(statistics.median(ordered), 4),
        "p95_ms": round(percentile(ordered, 95), 4),
        "max_ms": round(ordered[-1], 4),
    }


def db_metrics(db_path):
    conn = sqlite3.connect(str(db_path))
    try:
        page_count = conn.execute("PRAGMA page_count").fetchone()[0]
        page_size = conn.execute("PRAGMA page_size").fetchone()[0]
        freelist_count = conn.execute("PRAGMA freelist_count").fetchone()[0]
        journal_mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
    finally:
        conn.close()
    file_bytes = pathlib.Path(db_path).stat().st_size
    return {
        "db_path": str(db_path),
        "file_bytes": file_bytes,
        "page_count": page_count,
        "page_size": page_size,
        "allocated_bytes": page_count * page_size,
        "freelist_count": freelist_count,
        "journal_mode": journal_mode,
    }


def bench_query(db_path, query, cold_samples, warm_samples):
    cold_ms = []
    for _ in range(cold_samples):
        conn = open_conn(db_path)
        try:
            t0 = time.perf_counter_ns()
            run_query(conn, query)
            cold_ms.append((time.perf_counter_ns() - t0) / 1_000_000)
        finally:
            conn.close()

    conn = open_conn(db_path)
    try:
        run_query(conn, query)  # untimed warm-up
        warm_ms = []
        for _ in range(warm_samples):
            t0 = time.perf_counter_ns()
            run_query(conn, query)
            warm_ms.append((time.perf_counter_ns() - t0) / 1_000_000)

        if "steps" in query:
            plans = []
            for sql, params in query["steps"]:
                plan_rows = conn.execute("EXPLAIN QUERY PLAN " + sql, params).fetchall()
                plans.append({
                    "sql": " ".join(sql.split()),
                    "params": params,
                    "plan": [r["detail"] for r in plan_rows],
                })
            row_count = None
        else:
            plan_rows = conn.execute(
                "EXPLAIN QUERY PLAN " + query["sql"], query["params"]
            ).fetchall()
            plans = [r["detail"] for r in plan_rows]
            rows = conn.execute(query["sql"], query["params"]).fetchall()
            row_count = len(rows)
    finally:
        conn.close()

    return {
        "name": query["name"],
        "source": query["source"],
        "row_count": row_count,
        "sql": query.get("sql"),
        "params": query.get("params"),
        "explain_query_plan": plans,
        "cold_fresh_connection": summarize_ms(cold_ms),
        "cold_samples_ms": [round(v, 4) for v in cold_ms],
        "warm_same_connection": summarize_ms(warm_ms),
        "warm_samples_ms": [round(v, 4) for v in warm_ms],
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", default=str(DEFAULT_DB))
    parser.add_argument("--label", default="run", help="before, after, candidate, ...")
    parser.add_argument("--cold", type=int, default=10)
    parser.add_argument("--warm", type=int, default=30)
    args = parser.parse_args()
    db_path = require_benchmark_path(args.db)
    if not db_path.exists():
        raise SystemExit(f"database not found: {db_path}; run python benchmarks/seed.py")
    metrics_before = db_metrics(db_path)
    results = [
        bench_query(db_path, query, args.cold, args.warm) for query in QUERIES
    ]
    metrics_after = db_metrics(db_path)
    payload = {
        "label": args.label,
        "timestamp_utc": utc_stamp(),
        "db": metrics_before,
        "db_after": metrics_after,
        "method": {
            "cold": "fresh sqlite3 connection per sample; timing covers execute+fetchall only (connection and PRAGMAs outside timer); fresh connection SQLite page cache",
            "warm": "one connection; one untimed warm-up; timing covers repeated execute+fetchall",
            "connection_pragmas": ["foreign_keys=ON", "busy_timeout=5000", "journal_mode=WAL"],
            "p95": "nearest-rank ceil(0.95*n)",
        },
        "queries": results,
    }
    out = write_raw_json(f"query_{args.label}", payload)
    print(json.dumps(payload, indent=2))
    print(f"raw_output={out}")


if __name__ == "__main__":
    main()
