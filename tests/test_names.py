"""Company names from the SEC ticker map: collected, versioned, read point-in-time."""

import json
from datetime import timedelta

import httpx

from attest.books import create_book
from attest.collectors import run_collector
from attest.collectors.sec import SECCompanyTickers
from attest.demo import demo_mandate
from attest.names import company_names, label
from attest.report import to_markdown, weekly_report

UA = "attest-engine tests example@example.com"


def body(name="Example Airlines Inc."):
    return json.dumps({
        "0": {"cik_str": 1111, "ticker": "EXA", "title": name},
        "1": {"cik_str": 1111, "ticker": "EXA-P", "title": name},
        "2": {"cik_str": 2222, "ticker": "exb", "title": "Example Tankers Ltd"},
        "3": {"cik_str": 3333, "ticker": "EXA", "title": "A later duplicate listing"},
        "4": {"cik_str": 4444, "ticker": "", "title": "No ticker"},
    }).encode()


def collect(store, registry, payload):
    seen = []

    def handler(req):
        seen.append(req)
        return httpx.Response(200, content=payload,
                              headers={"content-type": "application/json"})
    c = SECCompanyTickers(httpx.Client(transport=httpx.MockTransport(handler)), key=UA,
                          sleep=lambda _: None)
    rep = run_collector(c, store, registry)
    return rep, seen


def test_ticker_map_is_stored_once_and_versioned_on_change(store, registry, clock):
    rep, seen = collect(store, registry, body())
    assert rep.status == "ok" and rep.records_written == 3
    assert seen[0].headers["user-agent"] == UA
    clock.advance(timedelta(days=1))
    rep, _ = collect(store, registry, body())
    assert rep.records_written == 0  # nothing changed, nothing new
    t_before = clock.now()
    clock.advance(timedelta(days=30))
    rep, _ = collect(store, registry, body("Example Air Group Inc."))
    assert rep.records_written == 2  # only EXA and EXA-P (same company) changed
    clock.advance(timedelta(minutes=1))
    assert company_names(store, ["EXA", "EXB", "NOPE"], as_of=clock.now()) == {
        "EXA": "Example Air Group Inc.", "EXB": "Example Tankers Ltd"}
    # Read as of before the rename: the old name, point-in-time.
    assert company_names(store, ["exa"], as_of=t_before) == {"EXA": "Example Airlines Inc."}


def test_unknown_ticker_keeps_no_name():
    assert label("ZZZ", {}) == "ZZZ"
    assert label("EXA", {"EXA": "Example Airlines Inc."}) == "EXA (Example Airlines Inc.)"


def test_weekly_report_lists_ideas_with_company_names(store, registry, ledger, clock):
    collect(store, registry, body())
    create_book(ledger, demo_mandate("real"), synthetic=True)
    clock.advance(timedelta(hours=1))
    now = clock.now()
    for i, t in enumerate(["EXA", "ZZZ"]):
        ledger.append("real", "idea", {
            "idea_id": f"i{i}", "ticker": t, "direction": "long", "base_score": 1.0,
            "model_version": "composite@1", "factors": {"m": 1.0},
            "decision_time": now.isoformat(),
            "judgment_start": (now + timedelta(days=1)).isoformat(),
            "trade_type": "airline", "input_feeds": ["synthetic_prices"]})
    clock.advance(timedelta(minutes=1))
    md = to_markdown(weekly_report(store, registry, ledger, "real", now=clock.now()))
    assert "| Ticker | Company |" in md
    assert "| EXA | Example Airlines Inc. |" in md and "| ZZZ |  |" in md
