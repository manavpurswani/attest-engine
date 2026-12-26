"""Ledger invariants: chain integrity, books, pre-registration, label timing, go-live."""

import json
import sqlite3
from datetime import timedelta

import pytest

from attest.core import InvariantViolation
from attest.ledger import verify_chain, verify_export

from .conftest import add_idea, make_book, register_rule


def label_body(idea, rule_id="r1", version=1, label="confirmed", **kw):
    b = {"idea_id": idea.body["idea_id"], "rule_id": rule_id, "rule_version": version,
         "label": label, "decision_time": idea.body["decision_time"], "read_mode": "observed",
         "snapshot_id": "snap_x", "numbers": {"z": 2.1}}
    b.update(kw)
    return b


def golive(ledger, book="demo"):
    return ledger.append(book, "golive_criteria", {"criteria": [
        {"metric": "min_closed_paper_trades", "op": ">=", "value": 60},
        {"metric": "confirmed_minus_neutral_ci_low", "op": ">", "value": 0},
    ]})


# ----------------------------------------------------------------- chain
def test_chain_verifies_and_detects_tampering(ledger, clock, tmp_path):
    make_book(ledger)
    register_rule(ledger)
    clock.advance(timedelta(minutes=1))
    add_idea(ledger, clock)
    assert ledger.verify() == []
    out = tmp_path / "export.jsonl"
    assert ledger.export(out) == 3
    assert verify_export(out) == []
    lines = [json.loads(x) for x in out.read_text().splitlines()]
    lines[1]["body"]["trade_type"] = "energy_producer"  # rewrite history in the export
    problems = verify_chain(lines)
    assert any("does not match its hash" in p for p in problems)
    del lines[1]  # or drop an entry
    assert any("sequence" in p for p in verify_chain(lines))


def test_sql_update_and_delete_are_refused(ledger):
    make_book(ledger)
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        ledger.conn.execute("UPDATE entries SET body = '{}'")
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        ledger.conn.execute("DELETE FROM entries")


def test_tampering_that_bypasses_triggers_is_still_caught(ledger, tmp_path):
    make_book(ledger)
    register_rule(ledger)
    ledger.conn.execute("DROP TRIGGER entries_no_update")
    ledger.conn.execute("UPDATE entries SET body = replace(body, 'airline', 'insurer') "
                        "WHERE seq = 2")
    assert ledger.verify() != []


def test_books_are_isolated(ledger, clock):
    make_book(ledger, "alpha")
    make_book(ledger, "beta")
    other = register_rule(ledger, "alpha")
    with pytest.raises(InvariantViolation, match="same book"):
        ledger.append("beta", "correction", {"refers_to": other.entry_hash, "reason": "x"})
    with pytest.raises(InvariantViolation, match="does not exist"):
        ledger.append("gamma", "review_note", {"text": "hello"})
    # each book has its own chain starting at seq 1
    assert ledger.entries("beta")[0].seq == 1
    assert ledger.verify() == []


def test_book_cannot_be_created_twice(ledger):
    make_book(ledger)
    with pytest.raises(InvariantViolation, match="already exists"):
        make_book(ledger)


def test_simulated_clock_books_must_be_synthetic(ledger):
    with pytest.raises(InvariantViolation, match="synthetic"):
        ledger.append("real", "book_created", {"name": "x", "mandate_sha256": "a" * 64,
                                               "benchmark": "spy"})


# ------------------------------------------------------- pre-registration
def test_label_needs_rule_registered_before_decision(ledger, clock):
    make_book(ledger)
    idea = add_idea(ledger, clock)
    clock.advance(timedelta(minutes=1))
    register_rule(ledger)  # registered after the decision
    clock.advance(timedelta(minutes=1))
    with pytest.raises(InvariantViolation, match="registered"):
        ledger.append("demo", "label", label_body(idea))


def test_at_most_two_rules_per_trade_type_then_new_epoch(ledger):
    make_book(ledger)
    register_rule(ledger, rule_id="r1")
    register_rule(ledger, rule_id="r2")
    with pytest.raises(InvariantViolation, match="third"):
        register_rule(ledger, rule_id="r3")
    with pytest.raises(InvariantViolation, match="resets_evidence"):
        register_rule(ledger, rule_id="r3", epoch=2)
    register_rule(ledger, rule_id="r3", epoch=2, resets_evidence=True)
    with pytest.raises(InvariantViolation, match="closed"):
        register_rule(ledger, rule_id="r4", epoch=1)
    register_rule(ledger, rule_id="e1", trade_type="energy_producer")  # other types unaffected
    assert ledger.rules_tried("demo") == 4


def test_retiring_does_not_free_a_slot_in_the_epoch(ledger):
    make_book(ledger)
    register_rule(ledger, rule_id="r1")
    register_rule(ledger, rule_id="r2")
    ledger.append("demo", "rule_retired", {"rule_id": "r1", "version": 1, "reason": "decayed"})
    with pytest.raises(InvariantViolation, match="third"):
        register_rule(ledger, rule_id="r3")


def test_rule_version_cannot_be_registered_twice(ledger):
    make_book(ledger)
    register_rule(ledger)
    with pytest.raises(InvariantViolation, match="new version"):
        register_rule(ledger)


def test_rule_feed_must_be_in_registry(ledger):
    make_book(ledger)
    with pytest.raises(InvariantViolation, match="registry"):
        register_rule(ledger, feed="tips_from_a_friend")


# ------------------------------------------------------- base layer only
def test_idea_from_alternative_data_is_rejected(ledger, clock):
    make_book(ledger)
    with pytest.raises(InvariantViolation, match="never create one"):
        add_idea(ledger, clock, input_feeds=("synthetic_prices", "synthetic_activity"))
    with pytest.raises(InvariantViolation, match="never create one"):
        add_idea(ledger, clock, input_feeds=("adsblol_aircraft",))
    with pytest.raises(InvariantViolation):
        add_idea(ledger, clock, input_feeds=())
    with pytest.raises(InvariantViolation, match="role None"):
        add_idea(ledger, clock, input_feeds=("unregistered_feed",))


# ---------------------------------------------------------- label timing
def test_label_after_judgment_start_is_rejected(ledger, clock):
    make_book(ledger)
    register_rule(ledger)
    clock.advance(timedelta(minutes=1))
    idea = add_idea(ledger, clock, judgment_in=timedelta(hours=1))
    clock.advance(timedelta(hours=1))  # exactly at the first price: too late
    with pytest.raises(InvariantViolation, match="first price"):
        ledger.append("demo", "label", label_body(idea))


def test_label_after_outcome_is_rejected_and_outcome_after_label_is_fine(ledger, clock):
    make_book(ledger)
    register_rule(ledger, rule_id="r1")
    register_rule(ledger, rule_id="r2")
    clock.advance(timedelta(minutes=1))
    idea = add_idea(ledger, clock)
    ledger.append("demo", "label", label_body(idea, rule_id="r1"))
    js = idea.body["judgment_start"]
    clock.advance(timedelta(days=30))
    ledger.append("demo", "outcome", {"idea_id": "i1", "return": 0.02, "benchmark_return": 0.01,
                                      "price_times": [js, clock.now().isoformat()]})
    with pytest.raises(InvariantViolation):
        ledger.append("demo", "label", label_body(idea, rule_id="r2"))


def test_outcome_cannot_use_future_or_pre_judgment_prices(ledger, clock):
    make_book(ledger)
    idea = add_idea(ledger, clock)
    clock.advance(timedelta(days=2))
    with pytest.raises(InvariantViolation, match="before the judgment"):
        ledger.append("demo", "outcome", {"idea_id": "i1", "return": 0, "benchmark_return": 0,
                                          "price_times": [idea.body["decision_time"]]})
    with pytest.raises(InvariantViolation, match="does not exist yet"):
        ledger.append("demo", "outcome", {"idea_id": "i1", "return": 0, "benchmark_return": 0,
                                          "price_times": [(clock.now() + timedelta(days=1))
                                                          .isoformat()]})


def test_labels_are_never_recomputed(ledger, clock):
    make_book(ledger)
    register_rule(ledger)
    clock.advance(timedelta(minutes=1))
    idea = add_idea(ledger, clock)
    e = ledger.append("demo", "label", label_body(idea))
    with pytest.raises(InvariantViolation, match="never recomputed"):
        ledger.append("demo", "label", label_body(idea, label="neutral"))
    with pytest.raises(InvariantViolation, match="never recomputed"):
        ledger.append("demo", "correction", {"refers_to": e.entry_hash, "reason": "oops"})


def test_label_must_use_point_in_time_reads(ledger, clock):
    make_book(ledger)
    register_rule(ledger)
    clock.advance(timedelta(minutes=1))
    idea = add_idea(ledger, clock)
    with pytest.raises(InvariantViolation, match="point-in-time"):
        ledger.append("demo", "label", label_body(idea, read_mode="assumed"))


def test_evaluated_label_must_cite_snapshot_and_not_evaluated_may_skip_rule(ledger, clock):
    make_book(ledger)
    register_rule(ledger)
    clock.advance(timedelta(minutes=1))
    idea = add_idea(ledger, clock)
    with pytest.raises(InvariantViolation, match="snapshot"):
        ledger.append("demo", "label", label_body(idea, snapshot_id=None))
    ledger.append("demo", "label", {"idea_id": "i1", "rule_id": None, "rule_version": None,
                                    "label": "not_evaluated", "reason": "no rule",
                                    "decision_time": idea.body["decision_time"],
                                    "read_mode": "observed"})


def test_rule_trade_type_must_match_idea(ledger, clock):
    make_book(ledger)
    register_rule(ledger, trade_type="energy_producer")
    clock.advance(timedelta(minutes=1))
    idea = add_idea(ledger, clock, trade_type="airline")
    with pytest.raises(InvariantViolation, match="trade type"):
        ledger.append("demo", "label", label_body(idea))


# ------------------------------------------------------------- go-live
def test_golive_written_once_before_trading_and_never_a_date(ledger, clock):
    make_book(ledger)
    with pytest.raises(InvariantViolation, match="date"):
        ledger.append("demo", "golive_criteria", {"criteria": [
            {"metric": "min_closed_paper_trades", "op": ">=", "value": 10,
             "note": "after 2027-02-01"}]})
    with pytest.raises(InvariantViolation, match="milestone"):
        ledger.append("demo", "golive_criteria", {"criteria": [
            {"metric": "min_closed_paper_trades", "op": ">=", "value": 10,
             "note": "when I turn 18"}]})
    with pytest.raises(InvariantViolation, match="not allowed"):
        ledger.append("demo", "golive_criteria", {"criteria": [
            {"metric": "feels_ready", "op": "==", "value": True}]})
    golive(ledger)
    with pytest.raises(InvariantViolation, match="never edited"):
        golive(ledger)


def test_paper_trade_needs_golive_entered_decision_and_simulated_flag(ledger, clock):
    make_book(ledger)
    idea = add_idea(ledger, clock)
    clock.advance(timedelta(days=1))
    fill = {"idea_id": "i1", "fill_time": idea.body["judgment_start"], "fill_price": 10.0,
            "size": 100, "side": "buy", "costs": 0.5, "simulated": True}
    with pytest.raises(InvariantViolation, match="go-live"):
        ledger.append("demo", "paper_entry", fill)
    golive(ledger)
    with pytest.raises(InvariantViolation, match="entered"):
        ledger.append("demo", "paper_entry", fill)
    with pytest.raises(InvariantViolation, match="reason"):
        ledger.append("demo", "decision", {"idea_id": "i1", "action": "entered"})
    ledger.append("demo", "decision", {"idea_id": "i1", "action": "entered", "reason": "rank 1"})
    with pytest.raises(InvariantViolation, match="simulated"):
        ledger.append("demo", "paper_entry", {**fill, "simulated": False})
    ledger.append("demo", "paper_entry", fill)
    with pytest.raises(InvariantViolation, match="never edited|before paper trading"):
        ledger.append("demo", "golive_criteria", {"criteria": [
            {"metric": "min_closed_paper_trades", "op": ">=", "value": 1}]})


def test_skipped_ideas_are_logged_with_reason(ledger, clock):
    make_book(ledger)
    add_idea(ledger, clock)
    e = ledger.append("demo", "decision", {"idea_id": "i1", "action": "skipped",
                                           "reason": "sector limit reached"})
    assert e.body["action"] == "skipped"


def test_feed_exception_rules(ledger, clock):
    make_book(ledger)
    body = {"feed": "massive_prices", "terms_ref": "massive_prices@abc", "approved_by": "owner",
            "approved_on": "2026-12-26", "reason": "single price source",
            "conditions": ["no_ml_training"]}
    with pytest.raises(InvariantViolation, match="private books"):
        ledger.append("demo", "feed_exception", body)


def test_ledger_time_cannot_run_backwards(ledger, clock):
    make_book(ledger)
    clock.current = clock.current - timedelta(seconds=1)
    with pytest.raises(InvariantViolation, match="backwards"):
        register_rule(ledger)
