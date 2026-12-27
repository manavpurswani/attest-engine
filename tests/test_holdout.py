"""The untouched holdout: sealed after the judgment, opened once, by itself."""

from datetime import timedelta

import pytest

from attest import monitor, switches
from attest.core import InvariantViolation
from attest.evaluate import EvalPlan
from attest.holdout import holdout_rows
from attest.paper import book_record
from tests.test_evaluate import rows_with
from tests.test_monitor import FAST, book
from tests.test_overlay import make

VERDICT = {"trigger": "judge_overlay_after_trades", "action": "overlay_judged_useful",
           "detail": "test judgment", "numbers": {"diff": 0.02, "traded": 200}}


def test_outcomes_after_the_judgment_are_sealed_until_the_holdout_opens(ledger, clock):
    make(ledger, clock)  # idea i1, judged from tomorrow
    ledger.append("demo", "kill_switch", VERDICT)
    start = clock.now() + timedelta(days=1)
    clock.advance(timedelta(days=3))
    ledger.append("demo", "outcome", {"idea_id": "i1", "traded": True, "return": 0.01,
                                      "benchmark_return": 0.0,
                                      "price_times": [start.isoformat(), start.isoformat()]})
    (row,) = book_record(ledger, "demo")
    assert row["outcome"] is None and row["sealed"] is True
    (raw,) = book_record(ledger, "demo", sealed=False)
    assert raw["outcome"]["return"] == 0.01
    ledger.append("demo", "holdout_opened", {"trades": 100, "numbers": {}, "detail": "x"})
    (row,) = book_record(ledger, "demo")
    assert row["outcome"]["return"] == 0.01 and "sealed" not in row


def test_ledger_opens_the_holdout_once_and_only_after_the_judgment(ledger, clock):
    book(ledger)
    body = {"trades": 100, "numbers": {}, "detail": "x"}
    with pytest.raises(InvariantViolation, match="after the overlay judgment"):
        ledger.append("demo", "holdout_opened", body)
    ledger.append("demo", "kill_switch", VERDICT)
    ledger.append("demo", "holdout_opened", body)
    with pytest.raises(InvariantViolation, match="opened once"):
        ledger.append("demo", "holdout_opened", body)


def _later(rows, action="entered"):
    for r in rows:
        r["decision_time"] = r["decision_time"].replace("2024-", "2025-")
        r["action"] = action
    return rows


def test_holdout_is_the_next_n_paper_trades_after_the_judgment():
    before = [dict(r, action="entered") for r in rows_with(0.0, n_dates=5)]
    after = _later(rows_with(0.0, n_dates=20, seed=1))
    after[0]["action"] = "skipped"  # a skipped idea is in the holdout but not a trade
    after[0]["outcome"] = {"traded": False}
    hold, closed = holdout_rows(before + after, "2024-12-31T00:00:00+00:00", 50)
    assert all(r["decision_time"].startswith("2025-") for r in hold)
    assert sum(r["action"] == "entered" for r in hold) == 50 and closed == 50
    assert len(hold) == 51
    after[5]["outcome"] = None  # one trade still open
    _, closed = holdout_rows(before + after, "2024-12-31T00:00:00+00:00", 50)
    assert closed == 49


def test_monitor_opens_the_holdout_once_when_its_last_trade_closes(ledger, clock):
    book(ledger)
    ledger.append("demo", "kill_switch", VERDICT)
    st = switches.state(ledger, "demo")
    plan = EvalPlan(n_boot=FAST.n_boot, n_perm=FAST.n_perm, holdout_trades=90)
    rows = _later(rows_with(0.05, n_dates=20))  # 120 trades decided after the judgment
    judged = st.overlay_verdict["recorded_at"]
    for r in rows:
        r["decision_time"] = r["decision_time"].replace("2025-", "2099-")
    few = [dict(r, outcome=None) if i >= 60 else r for i, r in enumerate(rows)]
    (f,) = monitor.check_holdout(ledger, "demo", few, st, plan)
    assert f.trigger == "holdout_sealed" and f.active and f.numbers["closed"] == 60
    (f,) = monitor.check_holdout(ledger, "demo", rows, st, plan)
    assert f.action == "open_holdout" and f.numbers["same_sign"] is True
    assert f.numbers["judged_at"] == judged
    (e,) = monitor.apply(ledger, "demo", [f])
    assert e.kind == "holdout_opened" and e.body["trades"] == 90
    (again,) = monitor.check_holdout(ledger, "demo", rows, st, plan)
    assert again.active and again.action == "none"


def test_no_holdout_before_the_judgment(ledger):
    book(ledger)
    st = switches.state(ledger, "demo")
    assert monitor.check_holdout(ledger, "demo", rows_with(0.0), st, FAST) == []
