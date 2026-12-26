"""Known-answer tests: the whole method on the synthetic world, with and without an effect.

Each run takes about a minute, so they only run with ATTEST_SLOW=1 (CI sets it).
"""

import os

import pytest

from attest import switches
from attest.demo import DemoParams, demo_mandate, run_demo
from attest.evaluate import POOLED, EvalPlan, evaluate_overlay
from attest.ledger import Ledger
from attest.paper import book_record

pytestmark = pytest.mark.skipif(os.environ.get("ATTEST_SLOW") != "1",
                                reason="slow; set ATTEST_SLOW=1")


def outcome(tmp_path, effect):
    run_demo(tmp_path, DemoParams(effect=effect))
    lg = Ledger(tmp_path / "ledger.sqlite", read_only=True)
    plan = EvalPlan.from_mandate(demo_mandate("demo"))
    tests = evaluate_overlay(book_record(lg, "demo"), rules_tried=lg.rules_tried("demo"),
                             plan=plan)
    st = switches.state(lg, "demo")
    assert lg.verify() == []
    lg.close()
    return next(t for t in tests if t.name == POOLED), st


def test_no_planted_effect_is_never_called_positive(tmp_path):
    pooled, st = outcome(tmp_path, 0.0)
    assert pooled.conclusion != "positive"
    assert st.overlay_verdict["action"] == "overlay_not_useful"


def test_planted_effect_is_found(tmp_path):
    pooled, st = outcome(tmp_path, 0.004)
    assert pooled.conclusion == "positive"
    assert st.overlay_verdict["action"] == "overlay_judged_useful"
