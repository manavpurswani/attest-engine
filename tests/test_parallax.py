"""Perception-lab intake, tested on an export written by the lab's own code.

The fixture is a synthetic export the lab produced from its generated "crossing"
scene (no third-party footage; machine details replaced with "example").
"""

import copy
import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from attest import monitor
from attest.books import create_book, register_rule
from attest.collectors.parallax import FEED_ID, import_export, validate
from attest.core import SimulatedClock
from attest.demo import demo_mandate
from attest.ledger import Ledger
from attest.overlay import label_idea
from attest.store import EvidenceStore

FIXTURE = Path(__file__).parent / "fixtures" / "parallax_synthetic_export.json"
TODAY = date(2026, 12, 28)
CLIP_START = datetime(2026, 12, 20, 15, 0, tzinfo=UTC)


def synthetic():
    return json.loads(FIXTURE.read_text("utf-8"))


def real(doc=None):
    """The same numbers, as if the clip were real footage recorded at CLIP_START."""
    doc = copy.deepcopy(doc or synthetic())
    doc["source"]["synthetic"] = False
    doc["source"]["stream_id"] = "example-street-cam"
    doc["time_basis"] = {"kind": "wall_clock", "clip_start": CLIP_START.isoformat()}
    for s in doc["series"]:
        for p in s["points"]:
            p["start"] = (CLIP_START + timedelta(seconds=p["start_offset_s"])).isoformat()
            p["end"] = (CLIP_START + timedelta(seconds=p["end_offset_s"])).isoformat()
    return doc


@pytest.fixture
def late(tmp_path):
    clock = SimulatedClock(datetime(2026, 12, 28, 9, 0, tzinfo=UTC))
    s = EvidenceStore(tmp_path / "late", clock=clock)
    yield s, clock
    s.close()


def write(tmp_path, doc, name="export.json"):
    p = tmp_path / name
    p.write_text(json.dumps(doc), "utf-8")
    return p


def test_lab_export_passes_every_check():
    assert validate(synthetic(), today=TODAY) == ([], [])
    assert validate(real(), today=TODAY) == ([], [])


def test_synthetic_export_is_a_pipeline_test_and_stores_nothing(late, registry, tmp_path):
    store, clock = late
    rep = import_export(store, registry, write(tmp_path, synthetic()), today=TODAY)
    assert rep.status == "ok" and rep.synthetic and rep.written == 0
    assert any("pipeline test" in w for w in rep.warnings)
    assert store.query(as_of=clock.now() + timedelta(days=1), feed_id=FEED_ID) == []


def test_real_export_is_stored_with_ranges_and_both_times(late, registry, tmp_path):
    store, clock = late
    doc = real()
    path = write(tmp_path, doc)
    rep = import_export(store, registry, path, today=TODAY)
    n = sum(len(s["points"]) for s in doc["series"])
    assert rep.status == "ok" and rep.written == n
    clock.advance(timedelta(minutes=1))
    recs = store.query(as_of=clock.now(), feed_id=FEED_ID)
    assert len(recs) == n
    r = min(recs, key=lambda r: (r.entity_id, r.event_time))
    assert r.event_time >= CLIP_START and r.region == "example-street-cam"
    assert {"value", "low", "high", "unit", "export_id"} <= set(r.payload)
    again = import_export(store, registry, path, today=TODAY)
    assert again.written == 0 and again.unchanged == n


def test_gap_buckets_are_kept_and_recorded_as_gaps(late, registry, tmp_path):
    store, _clock = late
    doc = real()
    p = doc["series"][0]["points"][1]
    p.update(value=None, low=None, high=None, gap=True, gap_seconds=2.0)
    rep = import_export(store, registry, write(tmp_path, doc), today=TODAY)
    assert rep.status == "ok" and rep.gaps == 1
    (g,) = store.gaps(FEED_ID)
    assert "dropped frames" in g["reason"]


def test_condition_mismatch_is_carried_forward(late, registry, tmp_path):
    store, clock = late
    doc = real()
    doc["uncertainty"]["condition_mismatch"] = True
    rep = import_export(store, registry, write(tmp_path, doc), today=TODAY)
    assert rep.status == "ok" and rep.warnings
    clock.advance(timedelta(minutes=1))
    recs = store.query(as_of=clock.now(), feed_id=FEED_ID)
    assert recs and all("condition_mismatch" in r.quality_flags for r in recs)


def _gate(doc, gid):
    next(g for g in doc["gates"] if g["id"] == gid)["passed"] = False


def _first(doc):
    return doc["series"][0]["points"][0]


@pytest.mark.parametrize("break_it,reason", [
    (lambda d: _gate(d, "terms"), "gate terms did not pass"),
    (lambda d: _gate(d, "calibration"), "gate calibration did not pass"),
    (lambda d: d.update(gates=d["gates"][:3]), "is missing"),
    (lambda d: d["source"].update(analysis_allowed="unknown"), "explicit 'yes'"),
    (lambda d: d["source"].update(owner=""), "unknown terms count as no"),
    (lambda d: d["source"].update(terms_checked="2026-06-01"), "more than 90 days"),
    (lambda d: d["source"].update(terms_checked="2026-12-31"), "after exported_at"),
    (lambda d: d.update(version="2.0.0"), "not a 1.x export"),
    (lambda d: d.update(format="something-else"), "format must be"),
    (lambda d: d.update(contains_images=True), "contains_images must be false"),
    (lambda d: d["provenance"].update(thumbnail="data:image/png;base64,AAAA"), "image"),
    (lambda d: _first(d).update(low=5), "low <= value <= high"),
    (lambda d: _first(d).update(value=0.5, low=0, high=1), "whole numbers"),
    (lambda d: _first(d).update(value=None), "only allowed in a gap"),
    (lambda d: _first(d).update(end_offset_s=4.0), "not contiguous"),
    (lambda d: _first(d).update(start=(CLIP_START + timedelta(hours=1)).isoformat()),
     "disagree with clip_start"),
    (lambda d: d["series"][0].update(status="unvalidated"), "is not validated"),
    (lambda d: d["series"][0].update(unit="m/s"), "need provenance.calibration"),
    (lambda d: d.update(time_basis={"kind": "clip_offset", "clip_start": None}),
     "cannot be placed on any date"),
])
def test_bad_exports_are_refused_with_the_reason(late, registry, tmp_path, break_it, reason):
    store, clock = late
    doc = real()
    break_it(doc)
    rep = import_export(store, registry, write(tmp_path, doc), today=TODAY)
    assert rep.status == "refused", rep
    assert any(reason in p for p in rep.problems), rep.problems
    assert rep.written == 0
    assert store.query(as_of=clock.now() + timedelta(days=1), feed_id=FEED_ID) == []


def test_camera_counts_are_quarantined_until_a_review_releases_them(late, registry, tmp_path):
    store, clock = late
    import_export(store, registry, write(tmp_path, real()), today=TODAY)
    lg = Ledger(tmp_path / "late" / "ledger.sqlite", clock=clock, feed_roles=registry.role)
    try:
        create_book(lg, demo_mandate("demo"), synthetic=True)
        register_rule(lg, "demo", {
            "rule_id": "street_28d", "version": 1, "trade_type": "local_retail",
            "feed": FEED_ID, "measure": "sum_payload", "window_days": 28,
            "entity_link": {"field": "region", "map": {"SYN-A01": ["example-street-cam"]},
                            "public_basis": "test"},
            "baseline": {"kind": "own_history", "windows": 8}, "threshold": {"z": 1.0}})
        clock.advance(timedelta(minutes=1))
        now = clock.now()

        def idea(i):
            return lg.append("demo", "idea", {
                "idea_id": f"i{i}", "ticker": "SYN-A01", "direction": "long",
                "base_score": 1.0, "model_version": "composite@1",
                "factors": {"momentum_12_1": 1.0}, "decision_time": now.isoformat(),
                "judgment_start": (now + timedelta(days=1)).isoformat(),
                "trade_type": "local_retail", "input_feeds": ["synthetic_prices"]})

        (lab,) = label_idea(store, registry, lg, "demo", idea(1))
        assert lab.body["label"] == "not_evaluated"
        assert "quarantined on intake" in lab.body["reason"]
        monitor.lift(lg, "demo", "release_feed", "Checked the clip terms and the counts.",
                     feed=FEED_ID)
        (lab,) = label_idea(store, registry, lg, "demo", idea(2))
        assert "quarantined" not in lab.body["reason"]
    finally:
        lg.close()
