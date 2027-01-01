"""Intake for camera counts exported by the perception lab (Scenemeter, formerly parallax-lab).

Format: ``parallax.evidence-export`` versions 1.x and 2.x (spec in the lab's
``docs/EXPORT-FORMAT.md``; each file is checked with the rules of its own major
version). The lab only pushes files out; this importer never sends anything back.

An export is refused, with every reason listed, unless:

* ``format`` is right and the major version is 1 or 2;
* no key anywhere contains ``dwell`` (how long one object stayed somewhere stays in
  the lab, for privacy);
* the document holds no image or appearance data (``contains_images`` is false and
  no field looks like a base64 image, a data URL or an embedding);
* all four gates (terms, measured_error, gaps, calibration) are present and passed;
* the clip's own terms allow analysis and storing derived counts, name an origin and
  an owner, and were checked on or before the export and at most 90 days before
  intake (unknown terms count as no);
* every series is validated, its buckets are contiguous, ``low <= value <= high``,
  counts are whole and not negative, a null value only appears in a gap, speeds
  in m/s come with a calibration, and (v2) zone occupancy is a time-weighted mean of
  objects on a zone, never negative, with its measured error;
* bucket times can be placed in real time. ``wall_clock`` exports must have a start
  and end on every point that agree with ``clip_start`` plus the offset. A
  ``clip_offset`` export has no real time, so it cannot be evidence about any date and
  is refused. In v2 a wall-clock start must say where it came from
  (``clip_start_source``: typed, ``metadata:<tag>`` or ``file_modified_time``), in
  which time zone and when it was confirmed. ``file_modified_time`` is the weakest
  source (copying a file changes it): it is accepted, flagged on every record as
  ``start_from_file_modified_time`` and shown as a warning.

A ``synthetic`` export (the lab's own generated scene) is checked end to end as a
pipeline test and reported, but nothing from it enters the evidence store.

Accepted exports go raw-first into the store: one record per series and bucket,
keeping ``low`` and ``high``. Occupancy is a mean, so adding it over buckets is only
meaningful as object-seconds: its records carry ``sum_value`` (value times bucket
length), which a ``sum_payload`` rule adds instead of the mean. Gap buckets are
stored with a ``gap`` flag and recorded as gaps, so a rule window that touches one
cannot run. ``condition_mismatch`` becomes a quality flag on every record. The feed
is also quarantined on intake (registry ``intake: quarantined``): labels ignore it
in a book until a written review releases it with
``attest book lift <book> release_feed --feed scenemeter_camera_counts``.
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from attest.collectors.base import TERMS_MAX_AGE_DAYS
from attest.core import AttestError, parse_iso
from attest.registry import Registry
from attest.store import EvidenceStore, NewRecord

FEED_ID = "scenemeter_camera_counts"
FORMAT = "parallax.evidence-export"
PARSER = "scenemeter_export@2"
START_SOURCES = ("typed", "file_modified_time")  # plus any "metadata:<tag>"
#: kind -> (unit, statistic)
SERIES_KINDS = {"line_count": ("count", "sum"), "speed": ("m/s", "median"),
                "zone_occupancy": ("objects", "time_weighted_mean")}
GATES = ("terms", "measured_error", "gaps", "calibration")
MAX_BYTES = 50 * 1024 * 1024
#: seconds of disagreement allowed between a point's start and clip_start + offset
CLOCK_TOLERANCE_S = 1.0
_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_DATA_URL = re.compile(r"^data:[a-z]+/[a-z0-9.+-]+;base64,", re.IGNORECASE)
_BASE64_RUN = re.compile(r"^[A-Za-z0-9+/=\s]{2000,}$")
_IMAGE_KEYS = ("image", "thumbnail", "frame_jpeg", "frame_png", "embedding", "crop",
               "appearance", "face")


@dataclass
class IntakeReport:
    feed_id: str = FEED_ID
    export_id: str | None = None
    synthetic: bool = False
    problems: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    series: int = 0
    points: int = 0
    gaps: int = 0
    written: int = 0
    unchanged: int = 0
    status: str = "ok"


def _scan_images(obj: Any, path: str, out: list[str]) -> None:
    if isinstance(obj, dict):
        for k, v in obj.items():
            key = str(k).lower()
            if any(w in key for w in _IMAGE_KEYS) and v not in (None, False, [], {}, ""):
                if key != "contains_images":
                    out.append(f"{path}.{k} looks like image or appearance data")
            _scan_images(v, f"{path}.{k}", out)
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            _scan_images(v, f"{path}[{i}]", out)
    elif isinstance(obj, str) and (_DATA_URL.match(obj) or _BASE64_RUN.match(obj)):
        out.append(f"{path} holds an encoded payload (data URL or long base64)")


def _scan_keys(obj: Any, path: str, word: str, out: list[str]) -> None:
    if isinstance(obj, dict):
        for k, v in obj.items():
            if word in str(k).lower():
                out.append(f"{path}.{k}")
            _scan_keys(v, f"{path}.{k}", word, out)
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            _scan_keys(v, f"{path}[{i}]", word, out)


def _check_start_source(tb: dict[str, Any], clip_start: datetime | None,
                        exported: datetime | None, p: list[str], w: list[str]) -> None:
    """v2: a wall-clock start must say where it came from, in which zone, and when."""
    src = tb.get("clip_start_source")
    if not isinstance(src, str) or not (src in START_SOURCES or (
            src.startswith("metadata:") and len(src) > len("metadata:"))):
        p.append(f"time_basis.clip_start_source {src!r} must be typed, metadata:<tag> or "
                 "file_modified_time")
    elif src == "file_modified_time":
        w.append("clip start comes from the file's modified time, the weakest source (copying "
                 "or editing a file changes it); every record is flagged "
                 "start_from_file_modified_time")
    if not str(tb.get("clip_start_time_zone") or "").strip():
        p.append("time_basis.clip_start_time_zone is missing")
    confirmed = _time(tb.get("clip_start_confirmed_at"), "time_basis.clip_start_confirmed_at",
                      p)
    if confirmed and clip_start and confirmed < clip_start:
        p.append("the clip start was confirmed before the recording began")
    if confirmed and exported and confirmed > exported:
        p.append("the clip start was confirmed after the export was written")


def start_flags(doc: dict[str, Any]) -> list[str]:
    tb = doc.get("time_basis") or {}
    return ["start_from_file_modified_time"] \
        if tb.get("clip_start_source") == "file_modified_time" else []


def _time(value: Any, what: str, problems: list[str]) -> datetime | None:
    try:
        t = parse_iso(str(value))
    except (TypeError, ValueError):
        problems.append(f"{what} is not an ISO 8601 time")
        return None
    if t.tzinfo is None:
        problems.append(f"{what} has no time zone")
        return None
    return t.astimezone(UTC)


def validate(doc: Any, *, today: date) -> tuple[list[str], list[str]]:
    """Every reason the export must be refused, and warnings to carry forward."""
    p: list[str] = []
    w: list[str] = []
    if not isinstance(doc, dict):
        return ["the export is not a JSON object"], w
    if doc.get("format") != FORMAT:
        return [f"format must be {FORMAT!r}"], w
    version = str(doc.get("version", ""))
    m = re.fullmatch(r"([12])\.\d+\.\d+", version)
    if not m:
        return [f"version {version!r} is not a 1.x or 2.x export this importer knows"], w
    major = int(m.group(1))
    for k in ("export_id", "exported_at", "run_id", "analysis_id", "source", "time_basis",
              "series", "uncertainty", "provenance", "gates", "contains_images"):
        if k not in doc:
            p.append(f"missing {k}")
    if p:
        return p, w
    if doc["contains_images"] is not False:
        p.append("contains_images must be false")
    img: list[str] = []
    _scan_images(doc, "$", img)
    p.extend(img[:10])
    dwell: list[str] = []
    _scan_keys(doc, "$", "dwell", dwell)
    p.extend(f"{k} is a dwell field; dwell never leaves the lab" for k in dwell[:10])
    exported = _time(doc["exported_at"], "exported_at", p)

    gates = {g.get("id"): g for g in doc["gates"] if isinstance(g, dict)}
    for gid in GATES:
        g = gates.get(gid)
        if g is None:
            p.append(f"gate {gid} is missing")
        elif g.get("passed") is not True:
            p.append(f"gate {gid} did not pass: {str(g.get('detail', ''))[:160]}")

    src = doc["source"] if isinstance(doc["source"], dict) else {}
    for k in ("analysis_allowed", "derived_storage_allowed"):
        if src.get(k) != "yes":
            p.append(f"source.{k} is {src.get(k)!r}; only an explicit 'yes' is accepted")
    for k in ("origin", "owner", "terms"):
        if not str(src.get(k) or "").strip():
            p.append(f"source.{k} is missing: unknown terms count as no")
    if not _HEX64.match(str(src.get("video_sha256", ""))):
        p.append("source.video_sha256 must be a SHA-256 hex digest")
    if not isinstance(src.get("synthetic"), bool):
        p.append("source.synthetic must be true or false")
    try:
        checked = date.fromisoformat(str(src.get("terms_checked")))
        if exported and checked > exported.date():
            p.append("source.terms_checked is after exported_at")
        if (today - checked).days > TERMS_MAX_AGE_DAYS:
            p.append(f"source terms were last checked {checked}, more than "
                     f"{TERMS_MAX_AGE_DAYS} days ago; re-check them in the lab")
    except ValueError:
        p.append("source.terms_checked is not a date")

    tb = doc["time_basis"] if isinstance(doc["time_basis"], dict) else {}
    kind = tb.get("kind")
    clip_start = None
    if kind == "wall_clock":
        clip_start = _time(tb.get("clip_start"), "time_basis.clip_start", p)
        if major >= 2:
            _check_start_source(tb, clip_start, exported, p, w)
    elif kind == "clip_offset":
        if major >= 2 and tb.get("clip_start") is not None:
            p.append("time_basis is clip_offset but carries a clip_start")
        if not src.get("synthetic"):
            p.append("time_basis is clip_offset: the recording's real start time is unknown, "
                     "so its counts cannot be placed on any date. Enter the recording time "
                     "in the lab and export again")
    else:
        p.append("time_basis.kind must be wall_clock or clip_offset")

    prov = doc["provenance"] if isinstance(doc["provenance"], dict) else {}
    unc = doc["uncertainty"] if isinstance(doc["uncertainty"], dict) else {}
    if unc.get("condition_mismatch") is True:
        w.append("condition_mismatch: this clip's conditions differ from the footage the "
                 "error was measured on")
    if not isinstance(doc["series"], list) or not doc["series"]:
        p.append("series must be a non-empty list")
        return p, w
    for s in doc["series"]:
        sid = str(s.get("series_id", "?"))
        if s.get("status") not in ("validated", "validated elsewhere"):
            p.append(f"{sid}: status {s.get('status')!r} is not validated")
        unit, skind = s.get("unit"), s.get("kind")
        allowed = dict(SERIES_KINDS)
        if major < 2:
            allowed.pop("zone_occupancy")
        if skind not in allowed:
            p.append(f"{sid}: kind {skind!r} is not one of {sorted(allowed)} in v{major}")
        elif (unit, s.get("statistic")) != allowed[skind]:
            want = allowed[skind]
            p.append(f"{sid}: a {skind} series must be {want[1]} of {want[0]}")
        if skind == "zone_occupancy":
            if (s.get("target") or {}).get("type") != "zone":
                p.append(f"{sid}: occupancy must be measured on a zone")
            me = s.get("measured_error")
            if not isinstance(me, dict) or not me.get("scope") or \
                    not isinstance(me.get("labelled_frames"), int) or me["labelled_frames"] < 1:
                p.append(f"{sid}: occupancy needs its measured_error (scope, labelled frames)")
        if unit == "m/s" and not prov.get("calibration"):
            p.append(f"{sid}: speeds in m/s need provenance.calibration")
        pts = s.get("points") or []
        if not pts:
            p.append(f"{sid}: no points")
        prev_end = None
        for i, pt in enumerate(pts):
            where = f"{sid}[{i}]"
            a, b = pt.get("start_offset_s"), pt.get("end_offset_s")
            if not all(isinstance(x, int | float) for x in (a, b)) or b <= a or a < 0:
                p.append(f"{where}: offsets must be numbers with end after start")
                continue
            if prev_end is not None and abs(a - prev_end) > 1e-6:
                p.append(f"{where}: buckets are not contiguous ({prev_end} then {a})")
            prev_end = b
            v, lo, hi, gap = pt.get("value"), pt.get("low"), pt.get("high"), pt.get("gap")
            if not isinstance(gap, bool):
                p.append(f"{where}: gap must be true or false")
            if v is None:
                if gap is not True:
                    p.append(f"{where}: a null value is only allowed in a gap")
            else:
                nums = [x for x in (v, lo, hi) if isinstance(x, int | float)]
                if len(nums) != 3 or not all(math.isfinite(x) for x in nums):
                    p.append(f"{where}: value, low and high must be numbers")
                elif not lo <= v <= hi:
                    p.append(f"{where}: low <= value <= high does not hold")
                elif unit == "count" and (v < 0 or v != int(v)):
                    p.append(f"{where}: counts must be whole numbers, zero or more")
                elif unit == "objects" and lo < 0:
                    p.append(f"{where}: occupancy cannot be negative")
            if kind == "wall_clock" and clip_start is not None:
                st = _time(pt.get("start"), f"{where}.start", p)
                en = _time(pt.get("end"), f"{where}.end", p)
                if st and en:
                    if abs((st - clip_start).total_seconds() - a) > CLOCK_TOLERANCE_S or \
                            abs((en - clip_start).total_seconds() - b) > CLOCK_TOLERANCE_S:
                        p.append(f"{where}: start/end disagree with clip_start plus the offset")
                    if exported and en > exported:
                        p.append(f"{where}: ends after the export was written")
        if len(p) > 200:
            p.append("too many problems; stopped checking")
            break
    return p, w


def import_export(store: EvidenceStore, registry: Registry, path: Path, *,
                  today: date | None = None) -> IntakeReport:
    rep = IntakeReport()
    run_id = store.run_started(FEED_ID)

    def finish(status: str) -> IntakeReport:
        rep.status = status
        store.run_finished(run_id, FEED_ID, status="failed" if status == "refused" else status,
                           raw_count=1 if rep.written else 0,
                           records_written=rep.written, duplicates=rep.unchanged,
                           errors=rep.problems[:50])
        return rep

    try:
        feed = registry.gate(FEED_ID)
    except (AttestError, KeyError) as exc:
        rep.problems.append(str(exc))
        return finish("blocked")
    path = Path(path)
    if path.stat().st_size > MAX_BYTES:
        rep.problems.append(f"file is larger than {MAX_BYTES // (1024 * 1024)} MB")
        return finish("failed")
    body = path.read_bytes()
    try:
        doc = json.loads(body)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        rep.problems.append(f"not valid JSON: {exc}")
        return finish("failed")
    today = today or store._now().date()
    problems, warnings = validate(doc, today=today)
    rep.warnings = warnings
    if isinstance(doc, dict):
        rep.export_id = doc.get("export_id")
        rep.synthetic = bool((doc.get("source") or {}).get("synthetic"))
    if problems:
        rep.problems = problems
        return finish("refused")
    rep.series = len(doc["series"])
    rep.points = sum(len(s["points"]) for s in doc["series"])
    if rep.synthetic:
        rep.warnings.append("synthetic export: checked as a pipeline test; nothing stored "
                            "as evidence")
        return finish("ok")

    src = doc["source"]
    region = src.get("stream_id") or f"clip-{src['video_sha256'][:12]}"
    mismatch = bool(doc["uncertainty"].get("condition_mismatch"))
    # v1 had no source field; its spec says a person entered the start.
    start_source = doc["time_basis"].get("clip_start_source") or "entered (v1, source not recorded)"
    raw = store.put_raw(FEED_ID, f"file:{path.name}", {"export_id": doc["export_id"]}, body,
                        terms_ref=feed.terms_ref, content_type="application/json",
                        run_id=run_id)
    records: list[NewRecord] = []
    gap_windows: list[tuple[datetime, datetime]] = []
    for s in doc["series"]:
        for pt in s["points"]:
            start, end = parse_iso(pt["start"]), parse_iso(pt["end"])
            flags = []
            if pt["gap"]:
                flags.append("gap")
                gap_windows.append((start, end))
            if mismatch:
                flags.append("condition_mismatch")
            if s["status"] == "validated elsewhere":
                flags.append("error_measured_elsewhere")
            flags += start_flags(doc)
            extra: dict[str, Any] = {}
            if s["kind"] == "zone_occupancy":
                # A mean over time: only object-seconds add up across buckets.
                b = float(s["bucket_seconds"])
                extra = {"sum_value": None if pt["value"] is None else pt["value"] * b,
                         "measured_error": s["measured_error"]}
            records.append(NewRecord(
                record_key=f"{src['video_sha256'][:16]}:{s['series_id']}:{pt['start_offset_s']}",
                event_time=start, entity_type="camera_series",
                entity_id=f"{region}:{s['series_id']}", region=region,
                payload={"value": pt["value"], "low": pt["low"], "high": pt["high"],
                         "unit": s["unit"], "statistic": s["statistic"], "kind": s["kind"],
                         "class": s["class"], "direction": s["direction"],
                         "target": s["target"].get("id"),
                         "bucket_seconds": s["bucket_seconds"], "end": end.isoformat(),
                         "gap_seconds": pt.get("gap_seconds"), "status": s["status"],
                         "export_id": doc["export_id"], "run_id": doc["run_id"],
                         "analysis_id": doc["analysis_id"], "export_version": doc["version"],
                         "clip_start_source": start_source, **extra},
                quality_flags=flags))
    rep.gaps = len(gap_windows)
    res = store.add_records(FEED_ID, f"file:{path.name}", records, raw_ids=[raw.raw_id],
                            parser=PARSER, terms_ref=feed.terms_ref)
    rep.written, rep.unchanged = len(res.written), res.duplicates
    for a, b in sorted(set(gap_windows)):
        store.record_gap(FEED_ID, a, b, "dropped frames in the clip "
                         f"(export {doc['export_id']})", run_id)
    return finish("ok")
