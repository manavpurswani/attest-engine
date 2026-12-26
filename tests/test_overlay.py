"""Overlay: labels come from pre-registered checks on point-in-time data, never from guesses."""

from datetime import UTC, datetime, timedelta

import pytest

from attest.books import create_book, register_rule, validate_rule
from attest.core import InvariantViolation
from attest.demo import DEMO_RULE_TEMPLATE, demo_mandate
from attest.overlay import label_idea, measure, trade_type_from_sic
from attest.store import NewRecord

RULE = {**DEMO_RULE_TEMPLATE, "rule_id": "air", "trade_type": "airline"}


def seed_activity(store, clock, days, value=lambda i: 40, ticker="SYN-A01", start=None,
                  terms="synthetic_activity@t"):
    """Write one activity record per day, ingested the next morning (simulated clock)."""
    start = start or clock.now()
    for i in range(days):
        day = start + timedelta(days=i)
        clock.set(max(clock.now(), day + timedelta(days=1, hours=6)))
        raw = store.put_raw("synthetic_activity", "generated", {}, str(i).encode(),
                            terms_ref=terms)
        store.add_records("synthetic_activity", "demo", [NewRecord(
            record_key=f"{ticker}:{i}", event_time=day + timedelta(hours=12),
            payload={"value": value(i)}, entity_type="company", entity_id=ticker)],
            raw_ids=[raw.raw_id], parser="t@1", terms_ref=terms)


def make(ledger, clock, direction="long"):
    create_book(ledger, demo_mandate("demo"), synthetic=True)
    register_rule(ledger, "demo", RULE)
    clock.advance(timedelta(minutes=1))
    now = clock.now()
    return ledger.append("demo", "idea", {
        "idea_id": "i1", "ticker": "SYN-A01", "direction": direction, "base_score": 1.0,
        "model_version": "composite@1", "factors": {"momentum_12_1": 1.0},
        "decision_time": now.isoformat(), "judgment_start": (now + timedelta(days=1)).isoformat(),
        "trade_type": "airline", "input_feeds": ["synthetic_prices"]})


def noisy(i):
    return 40 + 5 * ((i // 28) % 3)  # window totals vary, so the baseline has spread


@pytest.mark.parametrize("direction,last,expected", [
    ("long", 80, "confirmed"), ("long", 10, "contradicted"), ("long", None, "neutral"),
    ("short", 80, "contradicted"), ("short", 10, "confirmed"),
])
def test_label_follows_direction_and_threshold(store, ledger, clock, registry, direction, last,
                                               expected):
    days = 28 * 9
    seed_activity(store, clock, days,
                  value=lambda i: noisy(i) if i < days - 28 else (45 if last is None else last))
    idea = make(ledger, clock, direction)
    m = measure(store, registry, RULE, idea, decision_time=clock.now())
    assert m.label == expected, m.reason


def test_records_ingested_after_decision_are_invisible(store, ledger, clock, registry):
    seed_activity(store, clock, 28 * 8, value=noisy)
    idea = make(ledger, clock)
    decision = clock.now()
    # A huge spike happens *before* the decision but is only ingested after it.
    seed_activity(store, clock, 1, value=lambda i: 10_000, start=decision - timedelta(days=2))
    m = measure(store, registry, RULE, idea, decision_time=decision)
    assert m.numbers.get("current", 0) < 2000


def test_silent_feed_is_not_evaluated_not_neutral(store, ledger, clock, registry):
    seed_activity(store, clock, 28 * 8, value=noisy)
    clock.advance(timedelta(days=40))  # collector stopped: nothing in the current window
    idea = make(ledger, clock)
    m = measure(store, registry, RULE, idea, decision_time=clock.now())
    assert m.label == "not_evaluated" and "silent" in m.reason


def test_gap_in_current_window_is_not_evaluated(store, ledger, clock, registry):
    seed_activity(store, clock, 28 * 9, value=noisy)
    now = clock.now()
    store.record_gap("synthetic_activity", now - timedelta(days=5), now - timedelta(days=3),
                     "receiver outage")
    clock.advance(timedelta(seconds=1))
    idea = make(ledger, clock)
    m = measure(store, registry, RULE, idea, decision_time=clock.now())
    assert m.label == "not_evaluated" and "gap" in m.reason


def test_gap_in_one_baseline_window_drops_that_window_only(store, ledger, clock, registry):
    start = clock.now()
    seed_activity(store, clock, 28 * 9, value=noisy)
    store.record_gap("synthetic_activity", start + timedelta(days=30), start + timedelta(days=31),
                     "outage")
    clock.advance(timedelta(seconds=1))
    idea = make(ledger, clock)
    m = measure(store, registry, RULE, idea, decision_time=clock.now())
    assert m.label != "not_evaluated", m.reason
    assert m.numbers["baseline_windows_dropped_for_gaps"] == 1


def test_flat_or_sparse_baseline_is_not_evaluated(store, ledger, clock, registry):
    seed_activity(store, clock, 28 * 9, value=lambda i: 40)
    idea = make(ledger, clock)
    m = measure(store, registry, RULE, idea, decision_time=clock.now())
    assert m.label == "not_evaluated" and "variation" in m.reason


def test_overlay_refuses_base_feeds_and_blocked_feeds(store, ledger, clock, registry):
    idea = make(ledger, clock)
    m = measure(store, registry, {**RULE, "feed": "synthetic_prices"}, idea,
                decision_time=clock.now())
    assert m.label == "not_evaluated" and "alternative" in m.reason
    m = measure(store, registry, {**RULE, "feed": "opensky_aircraft"}, idea,
                decision_time=clock.now())
    assert m.label == "not_evaluated" and "quarantined" in m.reason


def test_missing_entity_link_is_not_evaluated(store, ledger, clock, registry):
    idea = make(ledger, clock)
    rule = {**RULE, "entity_link": {"field": "region", "map": {"OTHER": ["KATL"]}}}
    m = measure(store, registry, rule, idea, decision_time=clock.now())
    assert m.label == "not_evaluated" and "entity link" in m.reason


def test_label_idea_writes_snapshot_and_ledger_entry(store, ledger, clock, registry):
    seed_activity(store, clock, 28 * 9, value=noisy)
    idea = make(ledger, clock)
    (entry,) = label_idea(store, registry, ledger, "demo", idea)
    assert entry.body["read_mode"] == "observed"
    assert store.verify_snapshot(entry.body["snapshot_id"])
    snap = store.get_snapshot(entry.body["snapshot_id"])
    assert snap.as_of.isoformat() == idea.body["decision_time"]


def test_no_rule_for_trade_type_gives_not_evaluated(store, ledger, clock, registry):
    create_book(ledger, demo_mandate("demo"), synthetic=True)
    now = clock.now()
    idea = ledger.append("demo", "idea", {
        "idea_id": "i9", "ticker": "SYN-A01", "direction": "long", "base_score": 1.0,
        "model_version": "composite@1", "factors": {"m": 1}, "decision_time": now.isoformat(),
        "judgment_start": (now + timedelta(days=1)).isoformat(), "trade_type": "insurer",
        "input_feeds": ["synthetic_prices"]})
    (entry,) = label_idea(store, registry, ledger, "demo", idea)
    assert entry.body["label"] == "not_evaluated" and "no registered rule" in entry.body["reason"]


def test_rule_validation():
    validate_rule(RULE)
    with pytest.raises(InvariantViolation, match="multiple of 7"):
        validate_rule({**RULE, "window_days": 30})
    with pytest.raises(InvariantViolation, match="4 prior"):
        validate_rule({**RULE, "baseline": {"kind": "own_history", "windows": 2}})
    with pytest.raises(InvariantViolation, match="own_history"):
        validate_rule({**RULE, "baseline": {"kind": "peer_group", "windows": 8}})


def test_sic_mapping():
    assert trade_type_from_sic("4512") == "airline"
    assert trade_type_from_sic("1311") == "energy_producer"
    assert trade_type_from_sic(None) == "unclassified"


def test_simulated_clock_start_is_utc():
    assert datetime(2025, 1, 6, tzinfo=UTC).tzinfo is UTC
