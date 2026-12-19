"""Shared benchmark constants and path/JSON helpers.

Everything here is deterministic and confined to the benchmarks/ directory.
"""
import json
import pathlib
from datetime import datetime, timezone

BENCH_DIR = pathlib.Path(__file__).resolve().parent
REPO_ROOT = BENCH_DIR.parent
RAW_DIR = BENCH_DIR / "raw"
DEFAULT_DB = BENCH_DIR / "bench.db"

SEED = 20261219
ITEM_COUNT = 10_000
QUOTE_COUNT = 20_000
PO_COUNT = 10_000
LOT_COUNT = 20_000
AUDIT_COUNT = 40_000
USER_COUNT = 3
SETTING_COUNT = 2
EXPECTED_TOTAL_ROWS = (
    ITEM_COUNT + QUOTE_COUNT + PO_COUNT + LOT_COUNT + AUDIT_COUNT
    + USER_COUNT + SETTING_COUNT
)

BLOCKED_ITEM_MAX = 2_500
AWARD_START_ITEM = 2_501
AWARD_END_ITEM = 10_000
HIGH_STOCK_ITEM_IDS = tuple(range(7_001, 7_129))  # 128 x 1,000,000 units
STAGE_AWARD_ITEMS = {
    "warmup": (2_501, 3_500),
    "10": (3_501, 4_500),
    "25": (4_501, 6_500),
    "50": (6_501, 10_000),
}
SEARCH_TERMS = (
    "Reagent 01",
    "Antibody 02",
    "Media 03",
    "Chemical 04",
    "Consumable 05",
    "Other 06",
)
STAGES = (
    "po_placed", "shipped_awb", "pre_arrival_docs", "at_boc_filing",
    "permit_clearance", "duties_assessed", "released_in_transit",
)
DEMO_MEMBER = {"username": "member", "password": "lab-member-2026"}


def require_benchmark_path(path) -> pathlib.Path:
    """Refuse any benchmark DB_PATH outside benchmarks/."""
    resolved = pathlib.Path(path).resolve()
    try:
        resolved.relative_to(BENCH_DIR.resolve())
    except ValueError as exc:
        raise ValueError(
            f"refusing DB_PATH outside benchmarks/: {resolved}"
        ) from exc
    if resolved == BENCH_DIR.resolve():
        raise ValueError("DB_PATH must name a file inside benchmarks/")
    return resolved


def utc_stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def write_raw_json(prefix: str, payload: dict) -> pathlib.Path:
    RAW_DIR.mkdir(parents=True, exist_ok=True)
    path = RAW_DIR / f"{prefix}_{utc_stamp()}.json"
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return path
