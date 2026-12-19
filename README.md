# Synapse Lab Ops

A general-purpose R&D lab operations console: wet-lab inventory, supplier quote
comparison, and import customs tracking. FastAPI + SQLite + a buildless vanilla
ES-module SPA. No npm, no bundler, no CDN.

**Positioning:** `Inventory & Operations Prototype` — a working single-node lab
operations console with real transactional inventory/quotes/customs workflows,
not a production ERP or multi-tenant platform.

```mermaid
flowchart LR
    SPA["Vanilla ES-module SPA<br/>(web/js, no build step)"] -->|"HTTP + session cookie<br/>CSRF on writes"| API
    subgraph APP["Single Uvicorn worker (FastAPI)"]
        API["Sync route handlers<br/>app/routes/*"] --> AUTH["Route dependency gates<br/>app/auth.py: PBKDF2 + sessions"]
        API --> OPS["Operations logic<br/>inventory / quotes / customs"]
        OPS --> ALERTS["Derived counters<br/>app/alerts.py"]
        OPS --> LANDED["Landed-cost engine<br/>app/landed.py"]
        OPS --> AUDIT["Append-only audit log<br/>app/audit.py"]
    end
    OPS --> DB[("SQLite in WAL mode<br/>BEGIN IMMEDIATE writes<br/>schema.sql + app/db.py migrations")]
    AUDIT --> DB
```

## Run

```bash
pip install -r requirements.txt
python run.py
```

Open http://localhost:8770 and press **1-click demo login** (admin), or sign in
with the demo accounts shown on the login card:

| Role | Username | Password |
| --- | --- | --- |
| Admin | `admin@lab.local` | `lab-demo-2026` |
| Scientist | `member` | `lab-member-2026` |
| Viewer | `viewer` | `lab-viewer-2026` |

`HOST` (default `0.0.0.0`) and `PORT` (default `8770`) come from the environment,
so the same command works locally and on Render / Railway / Fly. Set
`COOKIE_SECURE=1` on any HTTPS deployment.

The first boot creates `synapse_lab.db`, applies the schema, seeds the demo lab,
and starts one Uvicorn worker. Delete the file to start over.

## What the demo contains

- Six common molecular-biology reagents with burn rates, safety stock, lead
  times, and lot-level storage locations (`-80°C`, `-20°C`, `4°C`, `RT`).
- Competing quotes for a phospho-tau antibody: local PH distributor, US direct,
  and Alibaba — each priced to a PHP landed cost including freight, dry ice,
  Bureau of Customs duty, and 12% VAT.
- One lot 18 days from expiry (B-27 supplement).
- One import PO sitting in `at_boc_filing`, last followed up three days ago, so
  the 48-hour watchdog is red on first boot.

## The three workflows

1. **Inventory** — search the item register, consume stock atomically, restock
   with a vendor lot, recount against the live quantity, or deprecate an item.
   Clicking a row opens the lot inspector with expiry countdowns and freezer
   locations.
2. **Quotes** — pick an item, compare PHP unit price, landed cost, and effective
   lead time, then *Award → PO*. The award runs in one transaction: the chosen
   quote becomes `primary`, the cheapest rival becomes `backup`, and the PO is
   created. The Alibaba panel lists three fresh import deals and marks any deal
   already in the quote table as **Imported**.
3. **Customs** — move an order through the clearance stages, tick the four
   import documents, set the permit (NONE/FDA/PDEA/DENR), and chase anything the
   broker has gone quiet on. *Log follow-up* clears the badge.

Receiving requires the vendor lot number, expiry, cold-chain status, and storage
location before a lot is minted and stock increments. Short shipment, broken
cold chain, or wrong spec opens a discrepancy hold instead.

## Philippine import compliance

The landed-cost engine in `app/landed.py` is the single source of truth used by
both the API and the UI:

```
goods   = unit_price × fx_rate × quantity      (fx = 1 for PHP quotes)
freight = shipping_php + cold_chain_php
duties  = (goods + freight) × duty_rate        (BOC tariff)
VAT     = (goods + freight + duties) × 12%
landed  = goods + freight + duties + VAT
```

Lead time is supplier lead time plus a configurable BOC buffer. The customs
workflow tracks the documents and permits that regional imports commonly need:

- **BOC** — invoice, packing list, AWB, CoA/MSDS, duty assessment.
- **FDA** — for regulated reagents and diagnostic inputs.
- **PDEA** — for controlled substances.
- **DENR** — for hazardous or environmental-regulated materials.

These are operational checklists, not legal advice; confirm requirements with the
relevant agency for each shipment.

## Layout

```
run.py                boot: init/migrate, seed, serve
schema.sql            fresh DB, all CHECKs and the one-primary-quote index
app/db.py             connection, migrations (one transaction per step)
app/auth.py           PBKDF2 210k, sessions, role gates, DB-backed throttle
app/audit.py          append-only audit writes, logged on failure
app/landed.py         the single PHP landed-cost calculation
app/alerts.py         the single source of counters + Attention Needed
app/routes/{auth,inventory,quotes,customs}.py
web/js/{app,ui,dashboard,inventory,quotes,customs}.js
tests/                API, concurrency, migration, and landed-cost tests
```

Views import only `web/js/ui.js`. `app.js` imports the views, so a view can be
deleted without touching the others.

## Design decisions worth knowing

- **Roles** are enforced only by FastAPI route dependencies. The SPA reads the
  role from `/api/me` and uses it to hide navigation and buttons; it is never the
  control itself.
- **Stock** is one conditional UPDATE (`... WHERE quantity_on_hand >= ?`). Lots
  are drained earliest-expiry-first in the same transaction. Manual recounts use
  `WHERE quantity_on_hand = <expected>` and return 409 if someone else moved the
  stock first.
- **GETs never write.** Alerts are derived on read, so there is nothing to
  reconcile, no write lock in a poll, and no duplicate alerts.
- **No hard deletes.** Items are `deprecated`, quotes are `rejected`, POs are
  `cancelled`. The audit log is append-only.
- **No legacy tables.** Spend is `SUM(landed_cost_php)` over received POs.

## Benchmarks (seeded synthetic local)

All numbers below are **seeded synthetic local benchmarks** (seed `20261219`,
100,005 rows, dedicated DBs under `benchmarks/`; existing `synapse_lab.db`,
`bgc_lab.db`, and `.opencode/` are never touched). Full commands, raw file
references, environment, and per-query plans are in
[`benchmarks/RESULTS.md`](benchmarks/RESULTS.md).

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

`benchmarks/requirements-bench.txt` pins `locust==2.48.0`; main
`requirements.txt` is unchanged. Seeded fixtures include 2,500 PO-blocked
items, 7,500 items with awardable quotes, and 128 high-stock SKUs
(`7001..7128`) for the load run's consume/restock traffic.

| Area | Verified measurement (local, single Uvicorn worker) |
| --- | --- |
| Kept indexes | `idx_lot_expiring` + `idx_po_chase` add `483,328` bytes (`+3.79%`, `3,114→3,232` pages) |
| Controlled query wins | `dashboard_expiring` warm avg `5.0595→2.4129 ms` (`2.10×`), p95 `5.7412→2.9903 ms`; `dashboard_chase` `1.8338→0.8761 ms` (`2.09×`), p95 `2.0991→1.0378 ms` |
| Final seeded DB query run | `dashboard_expiring` warm avg `11.0302→3.5928 ms` (`3.07×`); `items_list` `50.0287→33.2607 ms` (`1.50×`); no plan changes beyond the two indexed alerts |
| Write overhead | 500 `BEGIN IMMEDIATE` txs/workload after 50 warm-ups: consume avg `0.5864→0.5783 ms` (`-1.38%`), restock `0.5579→0.5627 ms` (`+0.86%`), followup `0.5187→0.5182 ms` (`-0.10%`) |
| 50-way concurrent consume | Stock `5`, one lot `5`: **5×HTTP 200**, **45×HTTP 400**, **0×5xx**, **0 transport errors**; final stock `0`, lot sum `0`, audit ledger `5 - 5 = 0` |
| Staged Locust (10→25→50 users, 30s each, after 10s warm-up) | 10u: `49.4449` RPS, `0%` err, p95 `98 ms` · 25u: `84.9631` RPS, `0%` err, p95 `270 ms` · 50u: `85.7703` RPS, `0.3580%` err (`9` HTTP 500s), p95 `1,600 ms` |
| Tests | `python -m pytest -q -p no:cacheprovider`: **59 passed** |

The 50-user failures were genuine measured `sqlite3.OperationalError: database
is locked` HTTP 500s after the 5s `busy_timeout` (5 restock, 4 consume); they
are reported as-is, not retried or hidden. Login (`232.63 ms`, PBKDF2 210k) ran
once outside Locust and is excluded from steady-state RPS; write endpoints are
sync `def` handlers sharing AnyIO's default 40-thread pool and SQLite's
single-writer path.

### Measured tradeoffs

1. **Query wins fit in +3.79% storage with flat single-writer writes.** Two
   partial indexes delivered ~2.1× warm-avg speedups on the two alert scans in
   the controlled experiment; consume/restock/followup transaction averages
   moved by -1.38%/+0.86%/-0.10%. Broader indexes (FEFO covering, status+name)
   and candidate SQL rewrites were measured and rejected/skipped when not clear
   wins.
2. **Throughput plateaus before 50 users on this single-node stack.** RPS went
   `49.44→84.96→85.77` from 10→25→50 users while p95 rose `98→270→1,600 ms` and
   error rate rose from `0%` to `0.358%`; the measured ceiling is SQLite
   `BEGIN IMMEDIATE` contention behind a single worker and the 40-thread AnyIO
   pool, not undersized seed data.
3. **Transactional stock correctness held under 50-way contention.** All 50
   synchronized consume requests were accounted for with exactly 5 successes
   and 45 stock rejections, and final stock/lots/audit ledger reconciled to
   zero; this is independent of the load-stage lock timeout under mixed writes.

### Changed files (benchmark work)

- App/schema changes carrying the two kept indexes and chase rewrite:
  `schema.sql`, `app/db.py` (`SCHEMA_VERSION = 3` migration), `app/alerts.py`
  (`chase()` cutoff predicate/order), `tests/test_migrations.py`.
- Reversible index SQL: `benchmarks/migrations/001_bench_indexes.sql`,
  `benchmarks/migrations/001_bench_indexes_down.sql`.
- Benchmark harnesses: `benchmarks/common.py`, `benchmarks/seed.py`,
  `benchmarks/query_bench.py`, `benchmarks/index_experiment.py`,
  `benchmarks/write_overhead.py`, `benchmarks/concurrency_test.py`,
  `benchmarks/locustfile.py`, `benchmarks/run_load.py`,
  `benchmarks/requirements-bench.txt`, `benchmarks/__init__.py`.
- Documentation and raw evidence: `benchmarks/RESULTS.md`,
  `benchmarks/raw/*` (seeded baseline/after query JSON, index experiment,
  write-overhead JSON, concurrency raw outputs, staged load CSVs/stdout/server
  logs and summaries). Disposable DB copies (`load.db*`, `concurrency.db*`,
  experiment DBs) and `candidate.db` were removed; only seeded
  `benchmarks/bench.db` remains (gitignored).

### Not run / limits of this verification

- The benchmark suite is Windows 11, Python 3.13.6, SQLite 3.50.4, single
  Uvicorn worker only; no multi-worker, Linux, container, or remote-database
  load test was run.
- No live supply-chain/BOC/FDA integration or browser-driven SPA E2E test was
  run; tests exercise the HTTP API and local deterministic seed only.
- Staged load results cover one fixed 30s window per user level and one run of
  the 50-way concurrency script (after two preserved harness failures caused by
  an undrained server stdout pipe); they are not a soak or capacity guarantee.

## Tests

```bash
python -m pytest -q
```

Covers role enforcement, CSRF rejection, session invalidation on password change,
20-way concurrent consumption (never negative), FEFO, optimistic recount 409,
quote→PO conversion with primary/backup, Alibaba deal discovery, lot-captured
receiving, discrepancy holds, the watchdog, LIKE escaping, migrations, and the
landed-cost math.

## Deliberate limits

- One PO = one item (no `po_line` table yet).
- Storage locations are free-text strings, not a tree, so there is no cycle to
  guard.
- `POST /receive` receives the full PO quantity; partial receipt is the next step.
- The request-body cap reads `Content-Length`; a chunked body without that header
  is not measured.
- Alibaba deals are a deterministic local catalog, not a live marketplace API.

## Resume bullets (verified in this repo)

- Built a reproducible seeded synthetic benchmark suite for a FastAPI + SQLite
  lab-operations console (100,005 rows), measuring cold/warm query latency,
  candidate index plans, storage deltas, write overhead, and staged Locust load.
- Added two partial SQLite indexes plus an equivalent timestamp predicate in the
  import-chase query, cutting measured warm-avg alert scan latency ~2.1× in
  controlled tests for +3.79% DB size while keeping transaction write overhead
  within ±1.4%; shipped as schema/migration v3 with reversible SQL.
- Proved 50-way concurrent stock deduction correctness (5 successes, 45 stock
  rejections, zero oversell, ledger reconciled) and surfaced real 50-user
  SQLite lock contention (0.358% HTTP 500s, p95 1.6s) under mixed API load
  instead of masking it.
