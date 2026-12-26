from datetime import UTC, datetime, timedelta

import pytest

from attest.core import SimulatedClock
from attest.ledger import Ledger
from attest.registry import load_registry
from attest.store import EvidenceStore

T0 = datetime(2025, 1, 6, 12, 0, tzinfo=UTC)


@pytest.fixture
def clock():
    return SimulatedClock(T0)


@pytest.fixture
def store(tmp_path, clock):
    s = EvidenceStore(tmp_path / "data", clock=clock)
    yield s
    s.close()


@pytest.fixture
def registry():
    return load_registry()


@pytest.fixture
def ledger(tmp_path, clock, registry):
    lg = Ledger(tmp_path / "data" / "ledger.sqlite", clock=clock, feed_roles=registry.role)
    yield lg
    lg.close()


def make_book(ledger, book_id="demo"):
    return ledger.append(book_id, "book_created", {
        "name": "Example Team demo book", "mandate_sha256": "a" * 64,
        "benchmark": "equal_weight_universe", "synthetic": True,
    })


def register_rule(ledger, book_id="demo", rule_id="r1", version=1, trade_type="airline",
                  epoch=1, **extra):
    body = {"rule_id": rule_id, "version": version, "trade_type": trade_type,
            "rule_sha256": "b" * 64, "epoch": epoch, "feed": "synthetic_activity"}
    body.update(extra)
    return ledger.append(book_id, "rule_registered", body)


def add_idea(ledger, clock, book_id="demo", idea_id="i1", trade_type="airline",
             input_feeds=("synthetic_prices",), judgment_in=timedelta(days=1)):
    now = clock.now()
    return ledger.append(book_id, "idea", {
        "idea_id": idea_id, "ticker": "SYN001", "direction": "long", "base_score": 1.2,
        "model_version": "composite@1", "factors": {"momentum": 0.8},
        "decision_time": now.isoformat(), "judgment_start": (now + judgment_in).isoformat(),
        "trade_type": trade_type, "input_feeds": list(input_feeds),
    })
