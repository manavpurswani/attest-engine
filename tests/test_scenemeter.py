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
from attest.collectors.scenemeter import FEED_ID, import_export, validate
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
    (lambda d: d.update(version="3.0.0"), "not a 1.x or 2.x export"),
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


# ---------------------------------------------------------------- export version 2
FIXTURE_V2 = Path(__file__).parent / "fixtures" / "parallax_v2_synthetic_export.json"


def synthetic_v2():
    """The lab's own v2 example (docs/examples/evidence-export-v2-synthetic.json)."""
    return json.loads(FIXTURE_V2.read_text("utf-8"))


def real_v2(source="typed"):
    doc = real(synthetic_v2())
    doc["time_basis"].update(clip_start_source=source, clip_start_time_zone="UTC-03:00",
                             clip_start_confirmed_at="2026-12-26T12:00:00+00:00")
    return doc


def _occ(doc):
    return next(s for s in doc["series"] if s["kind"] == "zone_occupancy")


def test_lab_v2_example_passes_every_check():
    doc = synthetic_v2()
    assert doc["version"].startswith("2.") and any(
        s["kind"] == "zone_occupancy" for s in doc["series"])
    assert validate(doc, today=TODAY) == ([], [])
    assert validate(real_v2(), today=TODAY) == ([], [])


def test_v2_synthetic_export_stores_nothing(late, registry, tmp_path):
    store, _clock = late
    rep = import_export(store, registry, write(tmp_path, synthetic_v2()), today=TODAY)
    assert rep.status == "ok" and rep.synthetic and rep.written == 0


def test_v2_occupancy_is_stored_as_a_mean_with_object_seconds(late, registry, tmp_path):
    store, clock = late
    doc = real_v2()
    rep = import_export(store, registry, write(tmp_path, doc), today=TODAY)
    assert rep.status == "ok" and rep.written == sum(len(s["points"]) for s in doc["series"])
    clock.advance(timedelta(minutes=1))
    occ = [r for r in store.query(as_of=clock.now(), feed_id=FEED_ID)
           if r.payload["kind"] == "zone_occupancy"]
    assert occ
    for r in occ:
        assert r.payload["unit"] == "objects" and r.payload["clip_start_source"] == "typed"
        assert r.payload["sum_value"] == pytest.approx(r.payload["value"] *
                                                       r.payload["bucket_seconds"])
        assert r.payload["measured_error"]["labelled_frames"] > 0
        assert r.payload["low"] <= r.payload["value"] <= r.payload["high"]

    from attest.overlay import _count
    assert _count(occ, "sum_payload") == pytest.approx(sum(r.payload["sum_value"] for r in occ))


def test_file_modified_time_start_is_flagged_and_shown(late, registry, tmp_path):
    store, clock = late
    rep = import_export(store, registry, write(tmp_path, real_v2("file_modified_time")),
                        today=TODAY)
    assert rep.status == "ok"
    assert any("weakest source" in w for w in rep.warnings)
    clock.advance(timedelta(minutes=1))
    recs = store.query(as_of=clock.now(), feed_id=FEED_ID)
    assert recs and all("start_from_file_modified_time" in r.quality_flags for r in recs)


def test_metadata_start_is_accepted_without_a_flag(late, registry, tmp_path):
    store, clock = late
    doc = real_v2("metadata:com.apple.quicktime.creationdate")
    rep = import_export(store, registry, write(tmp_path, doc), today=TODAY)
    assert rep.status == "ok" and not rep.warnings
    clock.advance(timedelta(minutes=1))
    recs = store.query(as_of=clock.now(), feed_id=FEED_ID)
    assert all("start_from_file_modified_time" not in r.quality_flags for r in recs)


@pytest.mark.parametrize("break_it,reason", [
    (lambda d: d["time_basis"].update(clip_start_source=None), "clip_start_source"),
    (lambda d: d["time_basis"].update(clip_start_source="guessed"), "clip_start_source"),
    (lambda d: d["time_basis"].update(clip_start_source="metadata:"), "clip_start_source"),
    (lambda d: d["time_basis"].update(clip_start_time_zone=None), "time_zone is missing"),
    (lambda d: d["time_basis"].update(clip_start_confirmed_at="2026-12-19T00:00:00+00:00"),
     "confirmed before the recording began"),
    (lambda d: d["time_basis"].update(clip_start_confirmed_at="2027-01-05T00:00:00+00:00"),
     "confirmed after the export was written"),
    (lambda d: _occ(d).update(mean_dwell_s=12.0), "dwell field"),
    (lambda d: d["uncertainty"].update(dwell={"p50": 3}), "dwell field"),
    (lambda d: _occ(d)["points"][0].update(value=0.0, low=-0.2, high=0.2),
     "occupancy cannot be negative"),
    (lambda d: _occ(d).pop("measured_error"), "needs its measured_error"),
    (lambda d: _occ(d).update(statistic="sum"), "must be time_weighted_mean of objects"),
    (lambda d: _occ(d)["target"].update(type="line"), "measured on a zone"),
    (lambda d: d.update(version="1.0.0"), "is not one of"),  # occupancy did not exist in v1
])
def test_bad_v2_exports_are_refused(late, registry, tmp_path, break_it, reason):
    store, clock = late
    doc = real_v2()
    break_it(doc)
    rep = import_export(store, registry, write(tmp_path, doc), today=TODAY)
    assert rep.status == "refused", rep
    assert any(reason in p for p in rep.problems), rep.problems
    assert store.query(as_of=clock.now() + timedelta(days=1), feed_id=FEED_ID) == []


def test_v2_clip_offset_must_not_carry_a_start():
    doc = synthetic_v2()
    doc["time_basis"]["clip_start"] = CLIP_START.isoformat()
    problems, _ = validate(doc, today=TODAY)
    assert any("carries a clip_start" in p for p in problems)
