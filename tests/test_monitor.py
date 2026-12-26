"""Kill rules, each tested against a simulated failure."""

from datetime import timedelta

import pytest

from attest import monitor, switches
from attest.books import create_book, register_rule
from attest.core import InvariantViolation
from attest.demo import demo_mandate
from attest.evaluate import EvalPlan
from attest.monitor import KillPolicy
from attest.overlay import label_idea
from attest.registry import load_registry
from tests.test_evaluate import rows_with
from tests.test_overlay import RULE, make, noisy, seed_activity

FAST = EvalPlan(n_boot=300, n_perm=300)
TERMS = load_registry().get("synthetic_activity").terms_ref


def book(ledger):
    create_book(ledger, demo_mandate("demo"), synthetic=True)
    register_rule(ledger, "demo", {**RULE, "rule_id": "r1"})


def run(store, registry, ledger, clock, policy=None, **kw):
    policy = policy or KillPolicy()
    found = monitor.check(store, registry, ledger, "demo", now=clock.now(), policy=policy,
                          plan=FAST, **kw)
    monitor.apply(ledger, "demo", found)
    return found


def test_policy_reads_mandate_and_refuses_unknown_keys():
    m = demo_mandate("demo") | {"kill_rules": {"max_silence_hours": 12}}
    p = KillPolicy.from_mandate(m)
    assert p.max_silence_hours == 12 and p.max_drawdown == 0.20
    with pytest.raises(InvariantViolation, match="unknown kill_rules"):
        KillPolicy.from_mandate({"kill_rules": {"be_lenient": True}})


def test_silent_collector_pauses_labels_then_recovers(store, ledger, clock, registry):
    seed_activity(store, clock, 28 * 9, value=noisy, terms=TERMS)
    clock.advance(timedelta(hours=72))
    idea = make(ledger, clock)  # creates the book and rule "air"
    found = run(store, registry, ledger, clock)
    assert [f.action for f in found] == ["pause_labels"]
    st = switches.state(ledger, "demo")
    assert "synthetic_activity" in st.labels_paused
    # An idea labelled now is not evaluated, with the reason, even though records exist.
    (lab,) = label_idea(store, registry, ledger, "demo", idea,
                        blocked_feeds=st.blocked_feeds())
    assert lab.body["label"] == "not_evaluated" and "paused" in lab.body["reason"]
    # Running the monitor again does not write a second pause.
    n = len(ledger.entries("demo"))
    run(store, registry, ledger, clock)
    assert len(ledger.entries("demo")) == n
    # The collector comes back: labels resume on their own.
    seed_activity(store, clock, 1, value=noisy, start=clock.now(), terms=TERMS,
                  ticker="SYN-A02")
    clock.advance(timedelta(minutes=1))
    found = run(store, registry, ledger, clock)
    assert [f.action for f in found] == ["resume_labels"]
    assert switches.state(ledger, "demo").labels_paused == {}


def test_terms_change_quarantines_and_release_needs_review(store, ledger, clock):
    seed_activity(store, clock, 10)  # records collected under terms "synthetic_activity@t"
    make(ledger, clock)
    reg = load_registry()  # current terms_ref differs from "@t": the terms changed
    found = run(store, reg, ledger, clock)
    q = [f for f in found if f.action == "quarantine_feed"]
    assert q and "terms changed" in q[0].detail
    assert "synthetic_activity" in switches.state(ledger, "demo").quarantined
    with pytest.raises(InvariantViolation, match="written review"):
        ledger.append("demo", "kill_switch", {"trigger": "x", "action": "release_feed",
                                              "feed": "synthetic_activity"})
    monitor.lift(ledger, "demo", "release_feed", "Re-read the terms page; nothing changed.",
                 feed="synthetic_activity")
    assert switches.state(ledger, "demo").quarantined == {}


def test_stale_terms_check_quarantines(store, ledger, clock, registry):
    feed = registry.get("usgs_earthquakes")
    later = feed.checked + timedelta(days=200)
    found = monitor.check_terms(store, registry, {"usgs_earthquakes": ["r1@v1"]},
                                switches.SwitchState(), KillPolicy(), later)
    assert found and "last checked" in found[0].detail


def test_drawdown_pauses_new_trades_until_review(ledger, clock):
    book(ledger)
    rows = [{"outcome": {"traded": True, "return": -0.3,
                         "price_times": [f"2024-01-{d:02d}T21:00:00Z"] * 2}}
            for d in range(1, 11)]
    found = monitor.check_drawdown(rows, switches.state(ledger, "demo"), KillPolicy(), 0.1)
    assert found[0].action == "pause_new_trades" and found[0].numbers["max_drawdown"] > 0.2
    monitor.apply(ledger, "demo", found)
    assert switches.state(ledger, "demo").trades_paused
    with pytest.raises(InvariantViolation, match="written review"):
        ledger.append("demo", "kill_switch", {"trigger": "x", "action": "resume_trades"})
    monitor.lift(ledger, "demo", "resume_trades", "Reviewed the losses; sizing was wrong.")
    assert switches.state(ledger, "demo").trades_paused is None


def test_quality_incidents_freeze_the_overlay(store, ledger, clock, registry):
    seed_activity(store, clock, 28 * 9, value=noisy, terms=TERMS)
    idea = make(ledger, clock)
    now = clock.now()
    for i in range(6):
        store.record_gap("synthetic_activity", now - timedelta(days=30 + i),
                         now - timedelta(days=29 + i), f"simulated receiver outage {i}", None)
    clock.advance(timedelta(minutes=1))
    found = run(store, registry, ledger, clock)
    assert [f.action for f in found] == ["freeze_overlay"]
    assert found[0].numbers["count"] == 6
    st = switches.state(ledger, "demo")
    (lab,) = label_idea(store, registry, ledger, "demo", idea,
                        frozen=st.overlay_frozen is not None)
    assert lab.body["label"] == "not_evaluated" and "frozen" in lab.body["reason"]


def test_failing_rule_is_retired_with_its_numbers(ledger, clock):
    book(ledger)
    rows = rows_with(-0.05, n_dates=40)  # confirmed ideas do clearly worse than neutral
    found = monitor.check_rules(ledger, "demo", rows, KillPolicy(retire_min_per_group=20),
                                clock.now(), FAST)
    assert [f.rule for f in found] == [("r1", 1)]
    monitor.apply(ledger, "demo", found)
    assert ("r1", 1) not in ledger.active_rules("demo")
    retired = ledger.entries("demo", kinds=("rule_retired",))[0]
    assert retired.body["numbers"]["ci"][1] < 0


def test_rule_with_too_few_outcomes_is_left_alone(ledger, clock):
    book(ledger)
    rows = rows_with(-0.05, n_dates=10)
    assert monitor.check_rules(ledger, "demo", rows, KillPolicy(), clock.now(), FAST) == []


def test_overlay_is_judged_once_at_the_registered_point(ledger, clock):
    book(ledger)
    pol = KillPolicy(judge_overlay_after_trades=200)
    st = switches.state(ledger, "demo")
    rows = rows_with(0.0, n_dates=80)
    assert monitor.check_overlay_useful(ledger, "demo", rows[:50], st, pol, FAST) == []
    found = monitor.check_overlay_useful(ledger, "demo", rows, st, pol, FAST)
    assert [f.action for f in found] == ["overlay_not_useful"] and not found[0].active
    monitor.apply(ledger, "demo", found)
    st = switches.state(ledger, "demo")
    assert st.overlay_not_useful and st.overlay_verdict["numbers"]["traded"] == 480
    # Later, better data does not overturn the registered judgment.
    good = rows_with(0.05, n_dates=120)
    again = monitor.check_overlay_useful(ledger, "demo", good, st, pol, FAST)
    assert again[0].active and again[0].action == "overlay_not_useful"


def test_positive_judgment_is_recorded_too(ledger, clock):
    book(ledger)
    pol = KillPolicy(judge_overlay_after_trades=200)
    found = monitor.check_overlay_useful(ledger, "demo", rows_with(0.05, n_dates=80),
                                         switches.state(ledger, "demo"), pol, FAST)
    assert found[0].action == "overlay_judged_useful"
    monitor.apply(ledger, "demo", found)
    st = switches.state(ledger, "demo")
    assert st.overlay_verdict["action"] == "overlay_judged_useful"
    assert st.overlay_not_useful is None


def test_underpowered_sample_is_not_judged(ledger, clock):
    book(ledger)
    rows = rows_with(0.0, n_dates=80)
    for r in rows:  # almost nothing confirmed
        if r["labels"]["r1@v1"]["label"] == "confirmed" and int(r["idea_id"].split("-")[0]) > 5:
            r["labels"]["r1@v1"]["label"] = "neutral"
    found = monitor.check_overlay_useful(ledger, "demo", rows, switches.state(ledger, "demo"),
                                         KillPolicy(judge_overlay_after_trades=200), FAST)
    assert found[0].trigger == "overlay_judgment_waiting" and found[0].active
    assert monitor.apply(ledger, "demo", found) == []


def test_unknown_or_unscoped_actions_are_refused(ledger):
    book(ledger)
    with pytest.raises(InvariantViolation, match="unknown kill-switch action"):
        ledger.append("demo", "kill_switch", {"trigger": "x", "action": "liquidate"})
    with pytest.raises(InvariantViolation, match="needs the feed"):
        ledger.append("demo", "kill_switch", {"trigger": "x", "action": "pause_labels"})
