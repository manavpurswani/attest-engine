"""Evidence store invariants: point-in-time reads, immutability, versions, lineage."""

import gzip
import sqlite3
from datetime import UTC, datetime, timedelta

import pytest

from attest.core import InvariantViolation, SimulatedClock, SystemClock
from attest.store import EvidenceStore, NewRecord

TERMS = "synthetic_activity@test"


def put(store, body=b'{"n": 1}'):
    return store.put_raw("synthetic_activity", "generated", {"q": 1}, body, terms_ref=TERMS)


def rec(key="k1", n=1, event=datetime(2025, 1, 1, tzinfo=UTC), **kw):
    return NewRecord(record_key=key, event_time=event, payload={"n": n},
                     entity_type="company", entity_id="SYN001", **kw)


def write(store, *records):
    raw = put(store)
    return store.add_records("synthetic_activity", "generated", records, raw_ids=[raw.raw_id],
                             parser="test@1", terms_ref=TERMS)


def test_read_requires_as_of(store):
    with pytest.raises(TypeError):
        store.query()  # as_of is keyword-only and required
    with pytest.raises(InvariantViolation):
        store.query(as_of=None)


def test_point_in_time_hides_records_ingested_at_or_after_as_of(store, clock):
    t_ingest = clock.now()
    write(store, rec())
    assert store.query(as_of=t_ingest) == []  # strictly before: equal time is not visible
    assert len(store.query(as_of=t_ingest + timedelta(microseconds=1))) == 1


def test_event_time_in_past_does_not_make_record_visible_earlier(store, clock):
    # An event from 2024 learned about today is invisible to a 2024 decision.
    write(store, rec(event=datetime(2024, 3, 1, tzinfo=UTC)))
    assert store.query(as_of=datetime(2024, 6, 1, tzinfo=UTC)) == []


def test_revision_becomes_new_version_and_old_version_stays_visible_in_the_past(store, clock):
    write(store, rec(n=1))
    t1 = clock.now()
    clock.advance(timedelta(hours=1))
    write(store, rec(n=2))
    t2 = clock.now()
    past = store.query(as_of=t1 + timedelta(seconds=1))
    now = store.query(as_of=t2 + timedelta(seconds=1))
    assert [r.payload["n"] for r in past] == [1]
    assert [r.payload["n"] for r in now] == [2]
    assert now[0].version == 2 and "revised_by_source" in now[0].quality_flags
    assert now[0].supersedes == past[0].record_id


def test_identical_reobservation_is_a_duplicate_not_a_new_row(store, clock):
    write(store, rec())
    clock.advance(timedelta(minutes=5))
    res = write(store, rec())
    assert res.written == [] and res.duplicates == 1


def test_records_cannot_be_updated_or_deleted(store):
    write(store, rec())
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        with store.conn:
            store.conn.execute("UPDATE records SET payload = '{}'")
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        with store.conn:
            store.conn.execute("DELETE FROM records")
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        with store.conn:
            store.conn.execute("DELETE FROM raw_responses")


def test_fix_is_a_new_version_naming_its_rule(store, clock):
    r = write(store, rec()).written[0]
    with pytest.raises(InvariantViolation, match="name the rule"):
        store.add_fix(r, {"n": 9}, fix_rule=" ")
    clock.advance(timedelta(hours=1))
    fixed = store.add_fix(r, {"n": 9}, fix_rule="clip_negative_counts@1")
    hist = store.history("synthetic_activity", "k1")
    assert [h.payload["n"] for h in hist] == [1, 9]
    assert hist[1].record_id == fixed and hist[1].fix_rule == "clip_negative_counts@1"
    assert "fixed" in hist[1].quality_flags
    assert store.get_record(r).payload == {"n": 1}  # original untouched


def test_fix_on_backfilled_record_is_not_visible_in_assumed_past(store, clock):
    write(store, rec(available_time_assumed=datetime(2024, 1, 2, tzinfo=UTC)))
    r = store.query(as_of=clock.now() + timedelta(seconds=1))[0]
    clock.advance(timedelta(hours=1))
    store.add_fix(r.record_id, {"n": 5}, fix_rule="rule@1")
    past = store.query(as_of=datetime(2024, 6, 1, tzinfo=UTC), mode="assumed")
    assert [x.payload["n"] for x in past] == [1]
    assert "availability_assumed" in past[0].quality_flags
    assert store.query(as_of=datetime(2024, 6, 1, tzinfo=UTC)) == []  # observed mode: nothing


def test_clean_record_needs_lineage(store):
    with pytest.raises(InvariantViolation, match="lineage"):
        store.add_records("synthetic_activity", "x", [rec()], raw_ids=[], parser="p",
                          terms_ref=TERMS)
    with pytest.raises(InvariantViolation, match="does not hold"):
        store.add_records("synthetic_activity", "x", [rec()], raw_ids=["raw_missing"],
                          parser="p", terms_ref=TERMS)


def test_raw_blob_is_verified_on_read(store):
    raw = put(store, b"hello")
    assert store.read_raw(raw.raw_id) == b"hello"
    path = next((store.data_dir / "raw").rglob("*.gz"))
    path.chmod(0o644)
    with gzip.open(path, "wb") as fh:
        fh.write(b"tampered")
    with pytest.raises(InvariantViolation, match="hash"):
        store.read_raw(raw.raw_id)
    assert store.verify_raw() == [raw.raw_id]


def test_naive_datetimes_are_rejected(store):
    with pytest.raises(ValueError, match="naive"):
        store.query(as_of=datetime(2025, 1, 1))


def test_simulated_and_system_clocks_never_mix(tmp_path):
    EvidenceStore(tmp_path, clock=SimulatedClock(datetime(2025, 1, 1, tzinfo=UTC))).close()
    with pytest.raises(InvariantViolation, match="never mix"):
        EvidenceStore(tmp_path, clock=SystemClock())


def test_snapshot_freezes_versions_and_detects_change(store, clock):
    write(store, rec())
    as_of = clock.now() + timedelta(seconds=1)
    recs = store.query(as_of=as_of)
    snap = store.snapshot(recs, as_of=as_of, mode="observed", query={"feed": "x"})
    assert store.verify_snapshot(snap.snapshot_id)
    clock.advance(timedelta(hours=1))
    write(store, rec(n=3))  # a later revision does not change what the snapshot froze
    assert store.verify_snapshot(snap.snapshot_id)


def test_gaps_are_recorded_and_queryable(store, clock):
    gid = store.record_gap("synthetic_activity", datetime(2025, 1, 1, tzinfo=UTC),
                           datetime(2025, 1, 2, tzinfo=UTC), "receiver outage")
    got = store.gaps("synthetic_activity", start=datetime(2025, 1, 1, 12, tzinfo=UTC))
    assert [g["gap_id"] for g in got] == [gid]


def test_run_health_shows_crashed_runs(store):
    run = store.run_started("synthetic_activity")
    runs = store.runs("synthetic_activity")
    assert runs[0]["run_id"] == run and runs[0]["finished"] is None
    store.run_finished(run, "synthetic_activity", status="ok", raw_count=1, records_written=1,
                       duplicates=0, errors=[])
    assert store.runs("synthetic_activity")[0]["status"] == "ok"


def test_entity_links_need_public_basis_and_refuse_private_persons(store, clock):
    with pytest.raises(InvariantViolation, match="public basis"):
        store.add_entity_link("aircraft", "abc123", "company", "SYN", relation="operated_by",
                              source="x", confidence=0.9, valid_from=clock.now(),
                              public_basis="")
    with pytest.raises(InvariantViolation, match="private persons"):
        store.add_entity_link("aircraft", "abc123", "person", "someone", relation="owned_by",
                              source="x", confidence=0.9, valid_from=clock.now(),
                              public_basis="registry")


def test_read_only_store_cannot_write(tmp_path, clock):
    EvidenceStore(tmp_path, clock=clock).close()
    ro = EvidenceStore(tmp_path, read_only=True)
    with pytest.raises(Exception, match="read-only|readonly"):
        ro.put_raw("synthetic_activity", "x", {}, b"x", terms_ref=TERMS)


def test_read_only_open_works_with_spaces_in_path_and_refuses_writes(tmp_path, clock):
    from attest.store import EvidenceStore, StoreError

    d = tmp_path / "dir with spaces"
    EvidenceStore(d, clock=clock).close()
    ro = EvidenceStore(d, clock=clock, read_only=True)
    with pytest.raises((StoreError, sqlite3.OperationalError)):
        ro.put_raw("usgs_earthquakes", "x", {}, b"x", terms_ref="t")
    with pytest.raises(sqlite3.OperationalError):
        ro.conn.execute("CREATE TABLE sneaky (x)")
    ro.close()
