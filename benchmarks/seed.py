"""Deterministic, idempotent synthetic benchmark seed for Synapse Lab Ops.

Target: 100,005 rows across the app's 9 tables (sessions/throttle empty):
  3 app_user, 2 app_setting, 10,000 item, 20,000 quote, 10,000 purchase_order,
  20,000 lot, 40,000 audit_log.
Only benchmarks/bench.db* is ever created or reset by this script.
"""
import argparse
import json
import math
import os
import pathlib
import random
import secrets
import sqlite3
import sys

BENCH_DIR = pathlib.Path(__file__).resolve().parent
REPO_ROOT = BENCH_DIR.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(BENCH_DIR) not in sys.path:
    sys.path.insert(0, str(BENCH_DIR))

from common import (  # noqa: E402
    AUDIT_COUNT, BLOCKED_ITEM_MAX, DEFAULT_DB, EXPECTED_TOTAL_ROWS,
    HIGH_STOCK_ITEM_IDS, ITEM_COUNT, LOT_COUNT, PO_COUNT, QUOTE_COUNT, SEED,
    STAGES, USER_COUNT, SETTING_COUNT, require_benchmark_path, utc_stamp,
    write_raw_json,
)

DB_PATH = require_benchmark_path(DEFAULT_DB)
os.environ["DB_PATH"] = str(DB_PATH)

import app.auth as app_auth  # noqa: E402
import app.db as app_db  # noqa: E402
import app.landed as landed  # noqa: E402

CATEGORIES = ("reagent", "antibody", "media", "chemical", "consumable", "other")
UNITS = ("vial", "bottle", "rack", "tube", "box")
DEMO_USERS = (
    (1, "admin@lab.local", "Lab Admin", "admin", "lab-demo-2026"),
    (2, "member", "Lab Scientist", "member", "lab-member-2026"),
    (3, "viewer", "Lab Viewer", "viewer", "lab-viewer-2026"),
)


def _reset_only_bench():
    for suffix in ("", "-wal", "-shm"):
        pathlib.Path(str(DB_PATH) + suffix).unlink(missing_ok=True)


def _expected_counts():
    return {
        "app_user": USER_COUNT,
        "session": 0,
        "login_throttle": 0,
        "app_setting": SETTING_COUNT,
        "item": ITEM_COUNT,
        "quote": QUOTE_COUNT,
        "purchase_order": PO_COUNT,
        "lot": LOT_COUNT,
        "audit_log": AUDIT_COUNT,
    }


def _actual_counts(conn):
    tables = (
        "app_user", "session", "login_throttle", "app_setting", "item",
        "quote", "purchase_order", "lot", "audit_log",
    )
    return {
        table: conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        for table in tables
    }


def _seed_rows(conn):
    rng = random.Random(SEED)
    high_stock = set(HIGH_STOCK_ITEM_IDS)

    # Users: same demo credentials as app/seed.py, PBKDF2 via the real auth helper.
    user_rows = []
    for uid, username, full_name, role, password in DEMO_USERS:
        salt, digest, iterations = app_auth.hash_password(password)
        user_rows.append(
            (uid, username, full_name, role, digest, salt, iterations)
        )
    conn.executemany(
        """INSERT INTO app_user
               (id, username, full_name, role, password_hash, password_salt, iterations)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        user_rows,
    )
    conn.executemany(
        "INSERT INTO app_setting (key, value) VALUES (?, ?)",
        [("boc_buffer_days", "7"), ("chase_hours", "48")],
    )

    # Items: deterministic names, 128 high-stock SKUs for load writes, and some
    # low-stock rows so dashboard alerts are non-trivial.
    item_rows = []
    for i in range(1, ITEM_COUNT + 1):
        cat = CATEGORIES[(i - 1) % len(CATEGORIES)]
        prefix = cat.capitalize()
        name = f"{prefix} {i:05d} benchmark material"
        category = "reagent" if cat in ("reagent", "media") else cat
        unit = UNITS[(i - 1) % len(UNITS)]
        if i in high_stock:
            burn = round(0.5 + (i % 17) * 0.05, 2)
            safety = 50
            lead = 14
            qty = 1_000_000
        else:
            burn = round(rng.uniform(0.02, 2.5), 2)
            lead = rng.randint(3, 30)
            safety = rng.randint(0, 15)
            level = math.ceil(burn * (lead + 7) + safety)
            if i % 20 == 0:
                qty = max(0, level - rng.randint(0, min(level, 5)))
            else:
                qty = level + rng.randint(10, 120)
        cost = round(rng.uniform(85, 75_000), 2)
        item_rows.append((
            i, name, category, unit, qty, burn, safety, lead, cost,
            "active" if i % 101 else "deprecated",
        ))
    conn.executemany(
        """INSERT INTO item
               (id, name, category, unit, quantity_on_hand, daily_burn_rate,
                safety_stock, lead_time_days, unit_cost_php, status)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        item_rows,
    )

    # Quotes: two per item. Items 1..2500 are blocked by open POs; items
    # 2501..10000 have two draft quotes and no PO -> 7,500 awardable quotes.
    supplier_types = ("local_ph", "alibaba", "wechat", "us_eu")
    quote_rows = []
    for i in range(1, ITEM_COUNT + 1):
        cost = item_rows[i - 1][8]
        for j, qid in enumerate((2 * i - 1, 2 * i)):
            stype = supplier_types[(i + j) % len(supplier_types)]
            currency = "USD" if stype in ("alibaba", "us_eu") else "PHP"
            fx = 58.5 if currency == "USD" else 1.0
            price = round(max(cost / fx * (0.45 + 0.12 * j), 0.01), 2)
            moq = 1 + ((i + j) % 10)
            ship = round(250 + ((i * 7 + j * 13) % 1900), 2)
            cold = round(400 + ((i * 11 + j * 17) % 2400), 2)
            duty = (0.03, 0.05, 0.0, 0.02)[(i + j) % 4]
            lead_days = 5 + (i % 24)
            buffer = (i + j) % 8
            if i <= BLOCKED_ITEM_MAX:
                status = "primary" if j == 0 else "draft"
            else:
                status = "draft"
            quote_rows.append((
                qid, i, f"{stype.replace('_', ' ').title()} Supplier {i:05d}-{j + 1}",
                stype, price, currency, fx, moq, ship, cold, duty, lead_days,
                buffer, status,
            ))
    conn.executemany(
        """INSERT INTO quote
               (id, item_id, supplier_name, supplier_type, unit_price, currency,
                fx_rate, moq, shipping_php, cold_chain_php, duty_rate,
                lead_time_days, boc_buffer_days, status)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        quote_rows,
    )

    # Lots: 2 per item, summing to item quantity_on_hand. Every 25th item has
    # an early lot (including some already expired) for the expiry alert.
    lot_rows = []
    for i in range(1, ITEM_COUNT + 1):
        qty = item_rows[i - 1][4]
        if i in high_stock:
            quantities = (qty // 2, qty - qty // 2)
            offsets = (1800 + (i % 20), 2400 + (i % 20))
        else:
            q1 = qty // 2
            quantities = (q1, qty - q1)
            if i % 25 == 0:
                offsets = (rng.randint(-10, 25), rng.randint(90, 700))
            else:
                offsets = (rng.randint(45, 600), rng.randint(601, 1500))
        for j, (quantity, offset) in enumerate(zip(quantities, offsets)):
            lot_rows.append((
                2 * i - 1 + j, i, f"LOT-{i:05d}-{j + 1}",
                f"{offset} day", quantity,
                ("Freezer A", "Fridge 4C", "Bench shelf", "Cabinet B")[
                    (i + j) % 4
                ],
                1 if (i + j) % 9 else 0,
            ))
    conn.executemany(
        """INSERT INTO lot
               (id, item_id, lot_number, expiry_date, quantity, location,
                cold_chain_ok, received_date)
           VALUES (?, ?, ?, date('now', '+8 hours', ?), ?, ?, ?,
                   date('now', '+8 hours', '-90 day'))""",
        lot_rows,
    )

    # Purchase orders: 4 per blocked item (items 1..2500) -> 10,000 POs.
    # Each blocked item: received on quote1, open on quote2, cancelled on both.
    po_rows = []
    pid = 0
    for i in range(1, BLOCKED_ITEM_MAX + 1):
        quote1, quote2 = 2 * i - 1, 2 * i
        q1 = quote_rows[quote1 - 1]
        q2 = quote_rows[quote2 - 1]
        for quote_row, status, followup in (
            (q1, "received", -240 - (i % 96)),
            (q2, STAGES[(i - 1) % len(STAGES)],
             -(72 + (i % 48)) if i % 3 == 0 else -(1 + (i % 20))),
            (q1, "cancelled", -300 - (i % 120)),
            (q2, "cancelled", -180 - (i % 80)),
        ):
            pid += 1
            qty = quote_row[7] + (i % 5)
            cost = landed.landed_cost(
                quote_row[4], quote_row[5], quote_row[6], qty,
                quote_row[8], quote_row[9], quote_row[10],
            )
            is_import = 0 if quote_row[3] == "local_ph" else 1
            po_rows.append((
                pid, quote_row[0], i, quote_row[2], is_import, qty, cost,
                status, followup,
            ))
    for pid, qid, item_id, supplier, is_import, qty, cost, status, followup in po_rows:
        recv_sql = "datetime('now', '+8 hours', '-30 day')" if status == "received" else "NULL"
        conn.execute(
            f"""INSERT INTO purchase_order
                    (id, quote_id, item_id, supplier_name, is_import, quantity,
                     landed_cost_php, status, last_followup_at, created_by, received_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, datetime('now', ?), 1, {recv_sql})""",
            (pid, qid, item_id, supplier, is_import, qty, cost, status, f"{followup} hours"),
        )

    # Audit ledger: 4 deterministic rows per item = 40,000 rows.
    audit_rows = []
    actions = ("item.create", "stock.restock", "stock.consume", "stock.recount")
    for i in range(1, ITEM_COUNT + 1):
        for j, action in enumerate(actions):
            aid = (i - 1) * 4 + j + 1
            uid = 1 if j % 2 == 0 else 2
            username = "admin@lab.local" if uid == 1 else "member"
            audit_rows.append((
                aid, f"-{(i % 7000) + j} minutes", uid, username, action,
                "item", i, f"benchmark seed {action}",
            ))
    conn.executemany(
        """INSERT INTO audit_log
               (id, occurred_at, user_id, username, action, entity_type,
                entity_id, detail)
           VALUES (?, datetime('now', '+8 hours', ?), ?, ?, ?, ?, ?, ?)""",
        audit_rows,
    )
    conn.commit()


def seed(reset=False):
    if reset:
        _reset_only_bench()
    app_db.DB_PATH = str(DB_PATH)
    app_db.init_db(seed_demo=False)
    conn = app_db.get_conn()
    try:
        # Apply any v3 migration already in code before checking counts.
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        counts = _actual_counts(conn)
        if sum(counts.values()) != 0:
            if counts == _expected_counts():
                conn.close()
                return counts, False
            raise RuntimeError(
                "benchmarks/bench.db has unexpected row counts; rerun with --reset"
            )
        conn.execute("BEGIN")
        _seed_rows(conn)
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        counts = _actual_counts(conn)
    finally:
        conn.close()
    if counts != _expected_counts():
        raise RuntimeError(f"seed count mismatch: {counts}")
    return counts, True


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--reset", action="store_true",
                        help="delete only benchmarks/bench.db* and reseed")
    args = parser.parse_args()
    db_path = require_benchmark_path(DEFAULT_DB)
    counts, created = seed(reset=args.reset)
    conn = sqlite3.connect(str(db_path))
    try:
        page_count = conn.execute("PRAGMA page_count").fetchone()[0]
        page_size = conn.execute("PRAGMA page_size").fetchone()[0]
        journal_mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        user_version = conn.execute("PRAGMA user_version").fetchone()[0]
    finally:
        conn.close()
    result = {
        "db_path": str(db_path),
        "created_or_seeded_now": created,
        "seed": SEED,
        "row_counts": counts,
        "total_rows": sum(counts.values()),
        "expected_total_rows": EXPECTED_TOTAL_ROWS,
        "db_file_bytes": db_path.stat().st_size,
        "page_count": page_count,
        "page_size": page_size,
        "journal_mode": journal_mode,
        "user_version": user_version,
        "seed_timestamp_utc": utc_stamp(),
    }
    out = write_raw_json("seed", result)
    print(json.dumps(result, indent=2))
    print(f"raw_output={out}")


if __name__ == "__main__":
    main()
