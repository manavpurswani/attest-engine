"""Paper-book timing: when an idea starts to be judged."""

from datetime import UTC, date, datetime

from attest.paper import close_time, judgment_start


def test_judgment_is_the_next_close_after_the_last_bar():
    # Decided on Tuesday evening with Tuesday's bar: judged from Wednesday's close.
    dt = datetime(2026, 12, 29, 23, 0, tzinfo=UTC)
    assert judgment_start(date(2026, 12, 29), dt) == close_time(date(2026, 12, 30))


def test_judgment_skips_closes_that_already_passed():
    # The newest bar in the store is Wednesday's, but the decision runs Thursday night
    # (Thursday's bar not served yet): Thursday's close has passed, so Friday's is next.
    dt = datetime(2027, 1, 1, 0, 30, tzinfo=UTC)  # 2026-12-31 19:30 in New York
    js = judgment_start(date(2026, 12, 30), dt)
    assert js > dt and js == close_time(date(2027, 1, 1))


def test_judgment_skips_the_weekend():
    dt = datetime(2027, 1, 2, 15, 0, tzinfo=UTC)  # Saturday
    assert judgment_start(date(2026, 12, 31), dt) == close_time(date(2027, 1, 4))


def test_mandate_position_limit_must_fit_equal_positions():
    import pytest

    from attest.core import InvariantViolation
    from attest.paper import BookConfig

    with pytest.raises(InvariantViolation, match="max_position_pct"):
        BookConfig("b", "p", None, {}, max_open_positions=5, max_position_pct=10)
    cfg = BookConfig("b", "p", None, {}, max_open_positions=10, max_position_pct=10,
                     max_sector_pct=40)
    assert cfg.max_per_trade_type() == 4



def test_decide_skips_ideas_past_the_sector_limit(store, registry, ledger, clock, monkeypatch):
    from types import SimpleNamespace

    import pandas as pd

    from attest import base as base_layer
    from attest.books import create_book
    from attest.demo import demo_mandate
    from attest.paper import BookConfig, decide

    create_book(ledger, demo_mandate("demo"), synthetic=True)
    tickers = {f"T{i}": ("tanker" if i < 6 else "airline") for i in range(8)}
    day = clock.now().date()
    monkeypatch.setattr(base_layer, "check_model_allowed", lambda *a: None)
    monkeypatch.setattr(base_layer, "load_panel", lambda *a, **k: SimpleNamespace(
        close=pd.DataFrame(index=[day])))
    monkeypatch.setattr(base_layer, "factor_scores", lambda *a: pd.DataFrame({"m": [0.0]}))
    monkeypatch.setattr(base_layer, "composite", lambda s: pd.Series(range(8)))
    monkeypatch.setattr(base_layer, "rank", lambda *a, **k: [
        base_layer.RankedIdea(t, "long", 1.0, r, {"m": 1.0})
        for r, t in enumerate(tickers, start=1)])
    cfg = BookConfig("demo", "synthetic_prices", None, tickers, top_n=8,
                     max_open_positions=10, max_position_pct=10, max_sector_pct=40)
    decide(store, registry, ledger, cfg, decision_time=clock.now())
    acts = [(e.body["action"], e.body["reason"])
            for e in ledger.entries("demo", kinds=("decision",))]
    entered = [a for a in acts if a[0] == "entered"]
    skipped = [a for a in acts if "sector limit" in a[1]]
    assert len(entered) == 6 and len(skipped) == 2  # 4 tankers, 2 airlines; 2 tankers skipped
