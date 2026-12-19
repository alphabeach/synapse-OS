"""Locust workload for Synapse OS on a seeded synthetic local copy.

One pre-authenticated session token is injected by run_load.py; every write
carries the matching double-submit CSRF header. Quote IDs are allocated once
per award request and the stage slices are disjoint across stages.
"""
import os
import pathlib
import sys

from gevent.lock import Semaphore
from locust import HttpUser, between, task

BENCH_DIR = pathlib.Path(__file__).resolve().parent
if str(BENCH_DIR) not in sys.path:
    sys.path.insert(0, str(BENCH_DIR))

from common import (  # noqa: E402
    HIGH_STOCK_ITEM_IDS, SEARCH_TERMS, STAGE_AWARD_ITEMS, utc_stamp,
)

STAGE = os.environ["BENCH_STAGE"]
RUN_ID = os.environ.get("BENCH_RUN_ID", utc_stamp())
SESSION_TOKEN = os.environ["BENCH_SESSION_TOKEN"]
CSRF_TOKEN = os.environ["BENCH_CSRF_TOKEN"]

if STAGE not in STAGE_AWARD_ITEMS:
    raise RuntimeError(f"unknown BENCH_STAGE: {STAGE!r}")


def _stage_quote_ids(stage):
    start_item, end_item = STAGE_AWARD_ITEMS[stage]
    # For items 2501..10000, quote 2*item_id-1 is the awardable draft quote.
    return [2 * item_id - 1 for item_id in range(start_item, end_item + 1)]


QUOTE_IDS = _stage_quote_ids(STAGE)
_quote_index = 0
_quote_lock = Semaphore(1)
_user_slot = 0
_user_lock = Semaphore(1)


def next_user_slot():
    global _user_slot
    _user_lock.acquire()
    try:
        slot = _user_slot
        _user_slot += 1
        return slot
    finally:
        _user_lock.release()


def next_quote_id():
    global _quote_index
    _quote_lock.acquire()
    try:
        if _quote_index >= len(QUOTE_IDS):
            raise RuntimeError(
                f"award quote pool exhausted for stage {STAGE}: {len(QUOTE_IDS)}"
            )
        quote_id = QUOTE_IDS[_quote_index]
        _quote_index += 1
        return quote_id
    finally:
        _quote_lock.release()


class SynapseUser(HttpUser):
    wait_time = between(0.1, 0.2)

    def on_start(self):
        self.user_slot = next_user_slot()
        self.item_id = HIGH_STOCK_ITEM_IDS[
            self.user_slot % len(HIGH_STOCK_ITEM_IDS)
        ]
        self.restock_seq = 0
        self.search_seq = self.user_slot % len(SEARCH_TERMS)
        # One pre-authenticated DB session shared by all greenlets; the CSRF
        # header is sent on every write below.
        self.client.headers.update({
            "Cookie": (
                f"synapse_session={SESSION_TOKEN}; "
                f"synapse_csrf={CSRF_TOKEN}"
            ),
        })

    @task(5)
    def list_items(self):
        term = SEARCH_TERMS[self.search_seq % len(SEARCH_TERMS)]
        self.search_seq += 1
        self.client.get(
            "/api/items",
            params={"q": term},
            name="/api/items?q=...",
        )

    @task(2)
    def restock(self):
        self.restock_seq += 1
        lot_number = (
            f"LOAD-{RUN_ID}-{STAGE}-{self.user_slot}-{self.restock_seq}"
        )
        self.client.post(
            f"/api/items/{self.item_id}/restock",
            json={
                "quantity": 5,
                "lot_number": lot_number,
                "expiry_date": "2035-12-31",
                "location": "Bench shelf",
                "cold_chain_ok": True,
            },
            headers={"X-CSRF-Token": CSRF_TOKEN},
            name="/api/items/{id}/restock",
        )

    @task(2)
    def consume(self):
        self.client.post(
            f"/api/items/{self.item_id}/consume",
            json={"quantity": 1, "note": f"load-{STAGE}"},
            headers={"X-CSRF-Token": CSRF_TOKEN},
            name="/api/items/{id}/consume",
        )

    @task(1)
    def award(self):
        quote_id = next_quote_id()
        self.client.post(
            f"/api/quotes/{quote_id}/award",
            json={},
            headers={"X-CSRF-Token": CSRF_TOKEN},
            name="/api/quotes/{id}/award",
        )
