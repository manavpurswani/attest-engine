"""The research assistant: read-only, cited, honest about empty results, licence-aware."""

import asyncio
import json
from datetime import timedelta

import pytest

from attest.mcp_server import TOOLS, Assistant, Refused, build_server
from attest.store import NewRecord
from tests.conftest import T0, make_book

PRICES = "massive_prices"  # licence bars AI-tool access


def seed(store, registry, feed, n, entity="SYN-A01", flags=()):
    terms = registry.get(feed).terms_ref
    raw = store.put_raw(feed, "test", {}, f"{feed}{n}".encode(), terms_ref=terms)
    store.add_records(feed, "test", [NewRecord(
        record_key=f"{entity}:{i}", event_time=T0 - timedelta(days=i), payload={"value": i},
        entity_type="company", entity_id=entity, quality_flags=tuple(flags))
        for i in range(n)], raw_ids=[raw.raw_id], parser="t@1", terms_ref=terms)


@pytest.fixture
def assistant(tmp_path, store, ledger, registry, clock):
    seed(store, registry, "synthetic_activity", 5, flags=("tz_assumed_utc",))
    seed(store, registry, PRICES, 3, entity="DAL")
    make_book(ledger, "demo")
    clock.advance(timedelta(minutes=1))
    ledger.append("demo", "idea", {
        "idea_id": "i1", "ticker": "DAL", "direction": "long", "base_score": 1.0,
        "model_version": "composite@1", "factors": {"m": 1.0},
        "decision_time": clock.now().isoformat(),
        "judgment_start": (clock.now() + timedelta(days=1)).isoformat(),
        "trade_type": "airline", "input_feeds": [PRICES]})
    return Assistant(tmp_path / "data", registry)


def test_records_come_with_citations_sample_size_and_flags(assistant):
    out = assistant.query_records("synthetic_activity")
    assert out["sample_size"] == 5 and out["quality_flags"] == {"tz_assumed_utc": 5}
    assert all(r["record_id"].startswith("rec") for r in out["records"])
    assert "not investment advice" in out["notice"]


def test_empty_result_says_so(assistant):
    out = assistant.query_records("synthetic_activity", entity_id="NOBODY")
    assert out["sample_size"] == 0 and "not evidence that nothing happened" in \
        out["answer_hint"]


def test_point_in_time_as_of_hides_later_ingestion(assistant):
    out = assistant.query_records("synthetic_activity", as_of="2000-01-01")
    assert out["records"] == []


def test_licence_restricted_feed_is_never_served(assistant):
    with pytest.raises(Refused, match="AI-tool access"):
        assistant.query_records(PRICES)
    with pytest.raises(Refused):
        assistant.count_records(PRICES, "2024-01-01", "2026-01-01")
    row = next(f for f in assistant.list_feeds()["feeds"] if f["feed_id"] == PRICES)
    assert row["assistant_can_read"] is False and row["records"] is None
    ov = assistant.book_overview("demo")
    assert ov["returns"] is None and PRICES in ov["returns_note"]


def test_counts_cite_the_records_behind_them(assistant):
    out = assistant.count_records("synthetic_activity", "2024-12-01", "2025-02-01")
    (g,) = out["groups"]
    assert g["group"] == "SYN-A01" and g["count"] == len(g["record_ids"]) == 5


def test_assistant_cannot_write(assistant, tmp_path):
    d = assistant.draft_journal_entry("demo", "Looks like a receiver outage.")
    assert d["written"] is False
    st = assistant._store()
    with pytest.raises(Exception, match="readonly|read-only"):
        st.conn.execute("DELETE FROM records")
    st.close()


def test_server_exposes_only_read_only_tools(assistant, tmp_path):
    server = build_server(tmp_path / "data")
    tools = asyncio.run(server.list_tools())
    assert sorted(t.name for t in tools) == sorted(TOOLS)
    assert all(t.annotations.read_only_hint for t in tools)
    res = asyncio.run(server.call_tool("query_records", {"feed_id": PRICES}))
    text = json.dumps(res.model_dump(), default=str)
    assert "AI-tool access" in text and "DAL" not in text


def test_bad_input_is_refused_without_a_stack_trace(assistant, tmp_path):
    server = build_server(tmp_path / "data")
    res = asyncio.run(server.call_tool("query_records", {"feed_id": "synthetic_activity",
                                                         "as_of": "not-a-date"}))
    text = json.dumps(res.model_dump(), default=str)
    assert "invalid request" in text and "Traceback" not in text


def test_unknown_idea_is_refused_cleanly(assistant, tmp_path):
    server = build_server(tmp_path / "data")
    res = asyncio.run(server.call_tool("idea_evidence", {"book_id": "demo",
                                                         "idea_id": "nope"}))
    assert "invalid request" in json.dumps(res.model_dump(), default=str)


def test_private_aircraft_identity_is_withheld(store, registry, tmp_path, clock):
    terms = registry.get("adsblol_aircraft").terms_ref
    raw = store.put_raw("adsblol_aircraft", "t", {}, b"x", terms_ref=terms)
    store.add_records("adsblol_aircraft", "t", [
        NewRecord(record_key="a", event_time=T0, entity_type="aircraft", entity_id="a1b2c3",
                  payload={"flight": "DAL123", "r": "N101DA"}, region="KATL"),
        NewRecord(record_key="b", event_time=T0, entity_type="aircraft", entity_id="d4e5f6",
                  payload={"flight": "N12345", "r": "N12345"}, region="KATL")],
        raw_ids=[raw.raw_id], parser="t@1", terms_ref=terms)
    a = Assistant(tmp_path / "data", registry)
    out = a.query_records("adsblol_aircraft")
    by = {r["record_id"]: r for r in out["records"]}
    text = json.dumps(out)
    assert "N12345" not in text and "d4e5f6" not in text
    assert "DAL123" in text
    counts = json.dumps(a.count_records("adsblol_aircraft", "2024-01-01", "2026-01-01"))
    assert "d4e5f6" not in counts and len(by) == 2
