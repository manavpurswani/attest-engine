"""The terminal contract (v1): read-only, loopback-only, chain re-hashable by the reader."""

import hashlib
import json
import threading

import httpx
import pytest

from attest.api import make_server
from attest.demo import DemoParams, run_demo


def rehash(e):
    core = {k: e[k] for k in ("book_id", "seq", "kind", "recorded_at", "body", "prev_hash")}
    text = json.dumps(core, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(text.encode()).hexdigest()


@pytest.fixture(scope="module")
def base(tmp_path_factory):
    d = tmp_path_factory.mktemp("api")
    run_demo(d, DemoParams(years=1.9, tickers_per_type=4))
    srv = make_server(d, 0)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()
    srv.server_close()


def get(base, path, **params):
    return httpx.get(base + path, params=params, timeout=10)


def test_health_speaks_contract_1(base):
    h = get(base, "/v1/health").json()
    assert h["contract"] == "1" and h["as_of"].endswith("Z")
    (feed,) = h["feeds"]
    assert feed["id"] == "synthetic_activity"
    assert feed["status"] in ("running", "gap", "silent", "retired")


def test_ideas_carry_labels_checks_and_ledger_refs(base):
    ideas = get(base, "/v1/ideas", book="demo").json()
    assert ideas
    i = next(x for x in ideas if x["checks"] and x["checks"][0]["evidence_snapshot_id"])
    assert i["label"]["value"] in ("confirmed", "neutral", "contradicted", "not_evaluated")
    c = i["checks"][0]
    assert c["registered_at"] < i["created_at"]
    one = get(base, f"/v1/ideas/{i['idea_id']}").json()
    ref = one["label"]["ledger_ref"]
    assert any(h["seq"] == ref["seq"] and h["kind"] == "label" for h in one["history"])
    snap = get(base, f"/v1/evidence/snapshots/{c['evidence_snapshot_id']}").json()
    assert snap["idea_id"] == i["idea_id"] and snap["records"]
    latest = get(base, "/v1/evidence/snapshots/latest", subject=i["subject"]).json()
    assert latest["snapshot_id"].startswith("snap")


def test_ledger_rehashes_with_the_terminal_formula(base):
    entries = get(base, "/v1/ledger").json()
    prev = "0" * 64
    for e in entries:
        assert e["prev_hash"] == prev and rehash(e) == e["entry_hash"]
        prev = e["entry_hash"]
    since = entries[-5]["recorded_at"]
    later = get(base, "/v1/ledger", since=since).json()
    assert len(later) == sum(1 for e in entries if e["recorded_at"] > since) > 0


def test_label_stats_and_changes(base):
    stats = get(base, "/v1/label-stats").json()
    assert [s["label"] for s in stats] == ["confirmed", "neutral", "contradicted",
                                           "not_evaluated"]
    assert sum(s["n"] for s in stats) > 0
    ch = get(base, "/v1/changes").json()
    assert ch and ch[0]["at"] >= ch[-1]["at"]


def test_evidence_serves_alternative_data_only(base):
    ev = get(base, "/v1/evidence", entity="SYN-A01", start="2019-06-01",
             end="2019-07-01").json()
    assert ev and {e["feed_id"] for e in ev} == {"synthetic_activity"}
    assert ev[0]["unit"] == "count" and ev[0]["ingestion_time"].endswith("Z")


def test_missing_objects_are_404(base):
    assert get(base, "/v1/ideas/nope").status_code == 404
    assert get(base, "/v1/evidence/snapshots/nope").status_code == 404
    assert get(base, "/v1/nothing").status_code == 404


def test_writes_are_refused(base):
    for method in ("POST", "PUT", "PATCH", "DELETE"):
        r = httpx.request(method, base + "/v1/ideas", timeout=10)
        assert r.status_code == 405


def test_non_loopback_host_header_is_refused(base):
    r = httpx.get(base + "/v1/health", headers={"Host": "evil.example"}, timeout=10)
    assert r.status_code == 403
