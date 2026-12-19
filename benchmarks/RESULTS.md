# Synapse Lab Ops — Seeded Synthetic Local Benchmark Results

All results below are **seeded synthetic local benchmarks**. They were measured
on disposable SQLite copies inside `benchmarks/`; no existing `synapse_lab.db`,
`bgc_lab.db`, or `.opencode/` file was opened or modified. Timestamps are UTC
as written by the benchmark scripts. The base git commit before these working
tree changes was `4724f49e5502eda5df93e73e42a2469c06a1ef2e`.

## Environment

| Item | Value |
| --- | --- |
| OS | Microsoft Windows 11 Home, Version 10.0.26300, Build 26300, 64-bit |
| CPU | 11th Gen Intel(R) Core(TM) i5-1135G7 @ 2.40GHz, 4 cores / 8 logical processors |
| Physical memory | 12,674,457,600 bytes |
| Python | 3.13.6 |
| SQLite | 3.50.4 |
| FastAPI / Starlette / Uvicorn | 0.165.0 / 1.10.0 / 0.54.0 |
| Pydantic / AnyIO | 2.12.2 / 4.11.0 |
| Locust / requests | 2.48.0 / 2.34.2 |
| pytest | 9.0.3 |

## Exact commands run

```powershell
pip install -r requirements.txt
pip install -r benchmarks/requirements-bench.txt
python benchmarks/seed.py --reset
python benchmarks/query_bench.py --db benchmarks/bench.db --label before
python benchmarks/index_experiment.py
python benchmarks/seed.py
python -m pytest -q -p no:cacheprovider
python benchmarks/query_bench.py --db benchmarks/bench.db --label after
python benchmarks/write_overhead.py
python benchmarks/concurrency_test.py
python benchmarks/run_load.py
python -m pytest -q -p no:cacheprovider
```

`benchmarks/requirements-bench.txt` contains only `locust==2.48.0`; main
`requirements.txt` is unchanged (`fastapi==0.165.0`, `uvicorn==0.54.0`).

## Dataset and seed

`python benchmarks/seed.py --reset` produced `benchmarks/bench.db` with fixed
seed `20261219` (raw: `raw/seed_20261219T160029Z.json`):

| Table | Rows |
| --- | ---: |
| `app_user` | 3 |
| `session` | 0 |
| `login_throttle` | 0 |
| `app_setting` | 2 |
| `item` | 10,000 |
| `quote` | 20,000 |
| `purchase_order` | 10,000 |
| `lot` | 20,000 |
| `audit_log` | 40,000 |
| **Total** | **100,005** |

Initial DB metrics: `12,754,944` bytes, `3,114` pages × `4,096` bytes, WAL,
`user_version=2`. Seeded layout:

- Items `1..2500` are blocked by open/received/cancelled POs (4 POs each).
- Items `2501..10000` have no POs and two draft quotes; the awardable pool is
  quote `2*item_id-1` (odd IDs `5001..19999`; 7,500 awardable quotes).
- Items `7001..7128` are the high-stock pool (128 SKUs, each `quantity_on_hand =
  1,000,000`, two 500,000-unit lots).
- A second `python benchmarks/seed.py` rerun was idempotent:
  `created_or_seeded_now=false`, same 100,005 rows, now `user_version=3`
  (raw: `raw/seed_20261219T160259Z.json`).

## Task 1 — Query/index benchmark

Method:

- `query_bench.py`: exact route/alert SQL, 10 cold samples (fresh SQLite
  connection per sample; connection setup/PRAGMAs excluded from the timer) and
  30 warm samples (same connection, one untimed warm-up). Times cover
  `execute + fetchall` only; `p95` is nearest-rank `ceil(0.95*n)`.
- `index_experiment.py`: every candidate starts from a **pre-v3 copy** and is
  measured on disposable `_experiment_*.db` copies; generated copies are
  removed by the script.
- `write_overhead.py`: 50 warm-up + 500 measured `BEGIN IMMEDIATE` transactions
  per workload, each updating row(s) and inserting one `audit_log` row.

### Baseline (pre-v3, raw: `raw/query_before_20261219T160048Z.json`)

All values in milliseconds, shown as `avg / min / median / p95 / max`.

| Query | Rows | Cold ms | Warm ms |
| --- | ---: | ---: | ---: |
| `items_list` | 10,000 | 57.3589 / 39.2015 / 58.3365 / 72.4673 / 72.4673 | 50.0287 / 37.0184 / 47.3874 / 80.6316 / 82.4534 |
| `items_search` | 167 | 5.4731 / 3.1613 / 5.5213 / 7.1837 / 7.1837 | 2.6055 / 1.6748 / 2.3381 / 4.3931 / 5.2636 |
| `dashboard_low_stock` | 9,901 | 29.7512 / 19.4479 / 31.4322 / 35.8906 / 35.8906 | 21.8445 / 15.1470 / 18.0309 / 32.8522 / 49.4200 |
| `dashboard_expiring` | 390 | 11.4729 / 7.0539 / 11.5021 / 16.8912 / 16.8912 | 11.0302 / 6.1955 / 9.9750 / 20.9773 / 23.4829 |
| `dashboard_chase` | 624 | 7.4553 / 5.6504 / 6.4019 / 14.6800 / 14.6800 | 4.9313 / 2.5491 / 4.2704 / 9.4752 / 9.4987 |
| `dashboard_open_pos` | 1 | 2.2629 / 1.2659 / 2.4091 / 2.8636 / 2.8636 | 1.0283 / 0.6406 / 0.9536 / 1.7557 / 1.8728 |
| `dashboard_spend` | 1 | 3.9971 / 2.6815 / 3.6415 / 6.3330 / 6.3330 | 0.6637 / 0.5112 / 0.6022 / 1.1123 / 1.2598 |
| `dashboard_active_items` | 1 | 2.6500 / 1.5747 / 2.8203 / 3.8940 / 3.8940 | 1.2232 / 0.7684 / 1.1300 / 1.8762 / 1.8823 |
| `dashboard_attention_db` | composite | 45.3608 / 32.7351 / 44.5635 / 60.0361 / 60.0361 | 36.6126 / 25.8317 / 35.8658 / 60.0555 / 61.2601 |
| `quotes_list` | 20,000 | 116.7266 / 91.2540 / 117.7935 / 144.5871 / 144.5871 | 88.7767 / 66.1526 / 76.6619 / 130.7892 / 177.2555 |
| `po_list` | 10,000 | 40.3868 / 38.5959 / 39.9363 / 43.5105 / 43.5105 | 42.4335 / 39.8527 / 40.9014 / 54.4207 / 62.4698 |

Baseline `EXPLAIN QUERY PLAN` highlights (full plans and exact SQL are in the
raw JSON):

- `items_list` / `items_search`: `SCAN i` → correlated subquery
  `SEARCH l USING INDEX idx_lot_item_expiry (item_id=?)` → `USE TEMP B-TREE FOR ORDER BY`.
- `dashboard_low_stock`, `dashboard_active_items`: `SCAN item`.
- `dashboard_expiring`: `SCAN i` → `SEARCH l USING INDEX idx_lot_item_expiry (item_id=? AND expiry_date<?)` → temp B-tree for order.
- `dashboard_chase`: `SCAN p` → `SEARCH i USING INTEGER PRIMARY KEY (rowid=?)` → temp B-tree for order.
- `dashboard_open_pos`: `SCAN purchase_order USING COVERING INDEX idx_po_status`.
- `dashboard_spend`: `SEARCH purchase_order USING INDEX idx_po_status (status=?)`.
- `quotes_list`: `SCAN q USING INDEX idx_quote_item` → item PK lookup → temp B-tree for last 2 ORDER BY terms.
- `po_list`: `SCAN p` → item PK lookup → quote PK lookup.

### Candidate experiments and kept changes

Raw: `raw/index_experiment_20261219T160156Z.json` (25 warm samples per
scenario). Only two candidates were kept:

| Candidate / scenario | Baseline warm avg / p95 (ms) | Candidate warm avg / p95 (ms) | Decision |
| --- | ---: | ---: | --- |
| `idx_lot_expiring` on `lot(expiry_date, id) WHERE quantity > 0` (`dashboard_expiring`) | 5.0595 / 5.7412 | 2.4129 / 2.9903 | **Kept** (2.10× avg) |
| Chase partial index `idx_po_chase` on `purchase_order(last_followup_at) WHERE is_import=1 AND status NOT IN ('received','cancelled')` + predicate/order rewrite (`dashboard_chase`) | 1.8338 / 2.0991 | 0.8761 / 1.0378 | **Kept** (2.09× avg) |
| Chase rewrite only, no new index | 1.8338 / 2.0991 | 1.7844 / 2.0484 | Not enough alone |
| Chase full index `(is_import, last_followup_at)` | 1.8338 / 2.0991 | 2.3860 / 2.6100 | Rejected (regression) |
| `items_list` plus FEFO covering index | 32.2612 / 36.5238 | 31.0501 / 35.1294 | Skipped (small, not a clear win) |
| `items_list` plus `idx_item_status_name` | 32.2612 / 36.5238 | 38.1502 / 40.5951 | Rejected (regression) |
| `items_list` plus FEFO + status index | 32.2612 / 36.5238 | 39.0939 / 43.3569 | Rejected (regression) |
| Remove redundant SQL `ORDER BY` in `quotes_list` | 77.1922 / 98.9509 | 76.2128 / 107.0302 | Skipped (no clear win; p95 worse) |

Timestamp-format verification before replacing `julianday()` in the chase
predicate: all `10,000/10,000` `purchase_order.last_followup_at` values match
`YYYY-MM-DD HH:MM:SS`; `contains_T_rows=0`; `contains_timezone_suffix_rows=0`.
Fixed-timestamp equivalence tests across 36 `(reference_now, hours)` cases all
returned identical IDs/counts. The kept rewrite is:

```sql
p.last_followup_at <= datetime('now', ?)   -- parameter e.g. '-48 hours'
ORDER BY p.last_followup_at ASC
```

Reversible SQL: `benchmarks/migrations/001_bench_indexes.sql` (up) and
`benchmarks/migrations/001_bench_indexes_down.sql` (down). The same two indexes
are mirrored in `schema.sql` and migration v3 in `app/db.py`.

### Index / storage cost

| Index | Pages delta | Allocated bytes delta |
| --- | ---: | ---: |
| `idx_lot_expiring` | 104 | 425,984 |
| `idx_po_chase` | 14 | 57,344 |
| **Kept total** | **118** | **483,328** |

DB file grew from `12,754,944` bytes (`3,114` pages) to `13,238,272` bytes
(`3,232` pages): **+483,328 bytes (+3.7893%)**, same `4,096`-byte page size.
Rejected index sizes measured in the same experiment: FEFO covering index
`700,416` bytes (171 pages), `idx_item_status_name` `483,328` bytes (118 pages),
full chase index `286,720` bytes (70 pages).

### Final query benchmark (post-v3, raw: `raw/query_after_20261219T160403Z.json`)

All values in milliseconds, `avg / min / median / p95 / max`.

| Query | Rows | Cold ms | Warm ms | Warm before→after |
| --- | ---: | ---: | ---: | ---: |
| `items_list` | 10,000 | 33.7667 / 31.0539 / 32.4404 / 38.2244 / 38.2244 | 33.2607 / 30.1612 / 32.5285 / 35.0571 / 58.3776 | 50.0287→33.2607 (1.50×) |
| `items_search` | 167 | 2.8716 / 2.2425 / 2.9242 / 3.6428 / 3.6428 | 1.9071 / 1.3400 / 1.7368 / 2.9118 / 3.3330 | 2.6055→1.9071 (1.37×) |
| `dashboard_low_stock` | 9,901 | 14.1905 / 13.7166 / 14.0150 / 15.5473 / 15.5473 | 12.9787 / 11.7430 / 12.7694 / 14.4004 / 15.2257 | 21.8445→12.9787 (1.68×) |
| `dashboard_expiring` | 390 | 4.2623 / 3.3185 / 4.0088 / 6.5729 / 6.5729 | 3.5928 / 2.1384 / 3.2169 / 5.5812 / 6.8977 | 11.0302→3.5928 (3.07×) |
| `dashboard_chase` | 624 | 7.5679 / 4.0888 / 7.1569 / 14.8831 / 14.8831 | 4.3759 / 1.8237 / 3.1479 / 9.9318 / 25.9211 | 4.9313→4.3759 (1.13×) |
| `dashboard_open_pos` | 1 | 2.2137 / 1.3822 / 2.0146 / 4.4562 / 4.4562 | 1.2964 / 0.6262 / 1.3656 / 1.5723 / 2.8292 | 1.0283→1.2964 (0.79×) |
| `dashboard_spend` | 1 | 4.4164 / 3.2696 / 4.0834 / 6.5032 / 6.5032 | 1.0026 / 0.5762 / 0.9703 / 1.9992 / 2.3063 | 0.6637→1.0026 (0.66×) |
| `dashboard_active_items` | 1 | 2.4777 / 1.4827 / 2.5644 / 3.2451 / 3.2451 | 1.5489 / 0.5416 / 1.4745 / 2.5599 / 3.7163 | 1.2232→1.5489 (0.79×) |
| `dashboard_attention_db` | composite | 42.0405 / 28.6537 / 42.2240 / 54.0162 / 54.0162 | 32.4611 / 24.0443 / 31.2895 / 44.0789 / 45.2555 | 36.6126→32.4611 (1.13×) |
| `quotes_list` | 20,000 | 114.5290 / 95.9160 / 108.9847 / 151.9256 / 151.9256 | 108.8821 / 80.2605 / 106.4851 / 150.5613 / 156.2437 | 88.7767→108.8821 (0.82×) |
| `po_list` | 10,000 | 71.7675 / 50.5098 / 67.2357 / 114.5978 / 114.5978 | 65.9064 / 48.0598 / 66.5807 / 77.7100 / 86.4019 | 42.4335→65.9064 (0.64×) |

Plan changes in the post-v3 run:

- `dashboard_expiring`: now `SEARCH l USING INDEX idx_lot_expiring (expiry_date<?)` → `SEARCH i USING INTEGER PRIMARY KEY (rowid=?)`.
- `dashboard_chase`: now `SEARCH p USING INDEX idx_po_chase (last_followup_at<?)` → `SEARCH i USING INTEGER PRIMARY KEY (rowid=?)`.
- No other query plan changed. The before/after run-to-run deltas on unrelated
  queries (including `quotes_list` and `po_list` regressions) are not attributed
  to the new indexes; the same-run controlled candidate experiment above is the
  comparison used for keeping them. `dashboard_expiring` improved from
  11.0302→3.5928 ms warm avg (3.07×) in the final run.

### Write-overhead microbenchmark

Raw: `raw/write_overhead_20261219T160445Z.json`; disposable copies, 50 warm-up
+ 500 measured transactions each; post-v3 indexes present only in `after`.

| Workload | Before avg / median / p95 ms | After avg / median / p95 ms | Avg change | Before → after ops/s |
| --- | ---: | ---: | ---: | ---: |
| `consume_transaction` | 0.5864 / 0.5637 / 0.7369 | 0.5783 / 0.5145 / 0.8909 | -1.38% | 1701.24 → 1725.88 (+1.45%) |
| `restock_transaction` | 0.5579 / 0.5349 / 0.6875 | 0.5627 / 0.5320 / 0.7222 | +0.86% | 1787.88 → 1773.63 (-0.80%) |
| `followup_transaction` | 0.5187 / 0.4916 / 0.6524 | 0.5182 / 0.4768 / 0.7072 | -0.10% | 1923.45 → 1925.89 (+0.13%) |

Both runs added the expected `1,650` audit rows per workload (`3 × (50 + 500)`).

## Task 3 — 50-way concurrency / overselling proof

Command: `python benchmarks/concurrency_test.py` (real `run.py` Uvicorn/FastAPI
server on a dedicated `benchmarks/concurrency.db`; stock `5`, one lot `5`).
Final raw: `raw/concurrency_20261219T161131Z.txt` and
`raw/concurrency_server_20261219T161131Z.log`.

- 50 threads waited on `threading.Barrier(50)`, then each sent one
  `POST /api/items/1/consume` with `{"quantity": 1, "note": "concurrency-50"}`,
  using one logged-in member session plus matching `X-CSRF-Token`.
- Environment checks from the raw run: schema `user_version=3`, WAL,
  `busy_timeout=5000`, `foreign_keys=1`; `consume` and `award_quote` are sync
  `def` handlers using `BEGIN IMMEDIATE`.
- Results: **5×HTTP 200**, **45×HTTP 400** (`insufficient stock: 0 on hand`),
  **0×5xx**, **0 transport errors**.
- Database reconciliation: final item stock **0**, final lot sum **0**, five
  `stock.consume` audit rows, ledger `5 - 5 = 0`, ledger matches final stock;
  all 13 checks in the raw file are `true`.
- Earlier raw failures `concurrency_20261219T160530Z.txt` and
  `concurrency_20261219T160630Z.txt` were preserved. They showed 4 client
  read-timeouts while the DB still reconciled to zero; root cause was the test
  harness leaving uvicorn's stdout pipe undrained, which blocked the server
  event loop on access-log writes after 46 requests. The fix was redirecting
  the server log to a file (no app change); the final run passes cleanly.
- Cleanup: `benchmarks/concurrency.db` and its WAL/SHM files are removed after
  each run.

## Task 2 — Staged Locust API load

Command: `python benchmarks/run_load.py`. Final raw artifacts use timestamp
`20261219T161701Z`:

- `raw/load_run_20261219T161701Z.json` — summary, row counts, login timing,
  cleanup checks.
- `raw/load_20261219T161701Z_{warmup,10,25,50}_stats.csv`,
  `_stats_history.csv`, `_failures.csv`, `_exceptions.csv`, `_stdout.txt`.
- `raw/load_server_20261219T161701Z.log` — dedicated server access/error log.

Method:

- Copied the seeded DB with SQLite backup to `benchmarks/load.db` (100,005 rows,
  `user_version=3`, WAL; copy removed after run).
- Dedicated server on `127.0.0.1` random port; one `member` login outside
  Locust took **232.63 ms** (PBKDF2 210,000 iterations) and is excluded from
  steady-state RPS. All Locust greenlets reused that one session cookie and sent
  the matching CSRF header on writes.
- Task weights: `GET /api/items?q=...` ×5, `POST /api/items/{id}/restock` ×2,
  `POST /api/items/{id}/consume` ×2, `POST /api/quotes/{id}/award` ×1; wait time
  `between(0.1, 0.2)` s; target users spawned at a rate equal to the target so
  each stage held its target concurrency for essentially the full window.
- Stages were separate Locust 2.48.0 processes: 10-user 10s warm-up (excluded
  from steady-state metrics), then 10, 25, and 50 users for 30s each. Award
  quote pools were disjoint per stage: warm-up 1,000, 10-user 1,000, 25-user
  2,000, 50-user 3,500; each award request popped a unique quote ID under a
  gevent lock. The high-stock pool assigned each greenlet a SKU from items
  `7001..7128` (128 SKUs × 1,000,000 starting units).
- All route handlers are sync `def`, executed through AnyIO's default
  40-worker-thread pool; 50-user concurrency therefore also queues behind that
  pool and SQLite's single-writer `BEGIN IMMEDIATE` path.

Aggregated metrics (exact CSV-derived values):

| Stage | Users | Duration | Requests | Failures | Error rate | RPS | p50 ms | p95 ms | p99 ms | Avg ms | Max ms | Slowest endpoint by p95 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| Warm-up (excluded) | 10 | 10s | 413 | 0 | 0.0000% | 46.8971 | 52.0 | 110.0 | 180.0 | 57.46 | 231.48 | `/api/items/{id}/restock` |
| 10-user | 10 | 30s | 1,428 | 0 | 0.0000% | 49.4449 | 41.0 | 98.0 | 150.0 | 46.90 | 288.74 | `/api/items?q=...` (tie at p95 with restock; higher avg) |
| 25-user | 25 | 30s | 2,464 | 0 | 0.0000% | 84.9631 | 130.0 | 270.0 | 380.0 | 140.35 | 1,675.90 | `/api/quotes/{id}/award` |
| 50-user | 50 | 30s | 2,514 | 9 | 0.3580% | 85.7703 | 240.0 | 1,600.0 | 4,000.0 | 420.77 | 5,702.95 | `/api/items/{id}/restock` |

50-user stage endpoint breakdown:

| Endpoint | Reqs | Failures | Error rate | RPS | p50 ms | p95 ms | p99 ms | Avg ms |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `POST /api/items/{id}/restock` | 536 | 5 | 0.9328% | 18.2867 | 180.0 | 2,800.0 | 5,500.0 | 541.06 |
| `POST /api/items/{id}/consume` | 532 | 4 | 0.7519% | 18.1503 | 170.0 | 2,300.0 | 4,700.0 | 487.13 |
| `GET /api/items?q=...` | 1,190 | 0 | 0.0000% | 40.5993 | 310.0 | 530.0 | 640.0 | 311.94 |
| `POST /api/quotes/{id}/award` | 256 | 0 | 0.0000% | 8.7340 | 180.0 | 2,700.0 | 5,100.0 | 536.90 |

The 9 failures at 50 users were HTTP 500s: 5 on restock and 4 on consume.
`raw/load_server_20261219T161701Z.log` contains 9 matching tracebacks ending in
`sqlite3.OperationalError: database is locked` at `BEGIN IMMEDIATE` after the
5,000 ms busy timeout. They are reported as measured results; no app retry or
lock change was attempted. An earlier exploratory load run
(`raw/load_run_20261219T161403Z.json`) is retained but superseded by the final
run above.

Cleanup confirmation: final raw summary reports `load_db_removed=true`,
`load_db_wal_removed=true`, `load_db_shm_removed=true`; no `benchmarks/load.db*`
remains. The final `python -m pytest -q -p no:cacheprovider` result was
**59 passed** (1 Starlette deprecation warning).

## Measured tradeoffs

1. **Two partial indexes cost +483,328 bytes (+3.79%) and delivered ~2.1×
   controlled warm avg on the two alert scans**, while the write microbenchmark
   stayed flat (consume -1.38%, restock +0.86%, followup -0.10% avg).
2. **50-user load did not scale past the 25-user stage**: RPS was flat/slightly
   lower (84.96→85.77) while p95 rose 270→1,600 ms and error rate rose from 0%
   to 0.358%, with 9 SQLite `database is locked` 500s at the 5s busy timeout.
   The 40-thread AnyIO pool and SQLite single-writer transaction path are the
   measured ceiling in this local single-worker setup.
3. **Concurrency correctness held under 50-way oversell pressure**: exactly 5
   requests succeeded and 45 were rejected with 400, stock/lot/ledger reconciled
   to zero. The failed exploratory runs were a stdout-pipe harness deadlock, not
   a stock-accounting failure.
