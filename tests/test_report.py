"""Reports: honest order, disclaimers, no outside requests, rebuilt from the ledger alone."""

import re
from datetime import timedelta

import pytest

from attest import monitor, report
from attest.core import DISCLAIMER, SimulatedClock
from attest.demo import DemoParams, demo_mandate, run_demo
from attest.evaluate import EvalPlan
from attest.ledger import Ledger
from attest.registry import load_registry
from attest.store import EvidenceStore

SMALL = DemoParams(years=1.9, tickers_per_type=4)


@pytest.fixture(scope="module")
def demo(tmp_path_factory):
    d = tmp_path_factory.mktemp("demo")
    run_demo(d, SMALL)
    lg = Ledger(d / "ledger.sqlite", read_only=True)
    now = lg.all_entries()[-1].recorded_at + timedelta(minutes=1)
    st = EvidenceStore(d, clock=SimulatedClock(now), read_only=True)
    yield st, lg, now
    st.close()
    lg.close()


def build(demo, kind):
    st, lg, now = demo
    plan = EvalPlan(n_boot=300, n_perm=300)
    reg = load_registry()
    if kind == "evaluation":
        return report.evaluation_report(st, reg, lg, "demo", now=now, plan=plan)
    pol = monitor.KillPolicy.from_mandate(demo_mandate("demo"))
    return report.weekly_report(st, reg, lg, "demo", now=now, plan=plan, policy=pol)


def test_trust_verdict_comes_before_any_return(demo):
    md = report.to_markdown(build(demo, "evaluation"))
    lines = md.splitlines()
    assert lines[0] == "# Evaluation report" and DISCLAIMER in lines[2]
    assert "Synthetic data" in md
    trust = md.index("## Can this be trusted?")
    first_return = md.index("Mean excess return")
    assert trust < first_return
    m = re.search(r"Labels written before their outcome \| (\d+) of (\d+)", md)
    assert m and m.group(1) == m.group(2) and int(m.group(2)) > 0
    assert "| Ledger hash chain | intact |" in md
    assert md.rstrip().endswith(DISCLAIMER)


def test_html_is_self_contained_and_escaped(demo):
    for kind in ("evaluation", "weekly"):
        page = report.to_html(build(demo, kind))
        assert "<script" not in page
        assert not re.search(r"""(src|href)=["']?https?:""", page)
        assert "@import" not in page and "url(" not in page
        assert page.count(DISCLAIMER) >= 2
        assert 'lang=en' in page and 'name=viewport' in page


def test_report_is_reproducible_from_the_same_ledger(demo):
    a, b = build(demo, "evaluation"), build(demo, "evaluation")
    assert a.body_hash() == b.body_hash()


def test_inline_markup_cannot_inject_html():
    assert report._inline("<b>x</b> **y** `z`") == \
        "&lt;b&gt;x&lt;/b&gt; <strong>y</strong> <code class=mono>z</code>"


def test_weekly_lists_feeds_and_switches(demo):
    md = report.to_markdown(build(demo, "weekly"))
    assert "synthetic_activity" in md and "## Kill rules" in md
    assert "Rules near retirement" in md
