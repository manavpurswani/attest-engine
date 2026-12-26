"""The evidence store: raw responses, clean records, features, gaps, collector health.

Layers (VISION section 4):

* **raw**: every response body exactly as received, gzip-compressed and addressed by
  its SHA-256, plus a row saying when it arrived and from which endpoint.
* **clean**: parsed records in one standard shape. A record is never edited. A
  re-fetch that changes a record, or a data fix, becomes a new *version* beside the
  original; a fix must name the rule that made it.
* **feature**: computed signals, each tied to the code version and input records.

Point-in-time is enforced by the read API, not left to callers: every query takes a
required ``as_of`` and returns only what the engine had ingested strictly before it.

Immutability is enforced twice: SQLite triggers refuse UPDATE and DELETE on every
evidence table, and raw blobs are verified against their hash on every read.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import shutil
import sqlite3
from collections.abc import Iterable, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

from attest.core import (
    AttestError,
    Clock,
    InvariantViolation,
    SystemClock,
    canonical_json,
    code_version,
    hash_obj,
    iso,
    new_id,
    parse_iso,
    sha256_hex,
    utc,
)

SCHEMA_VERSION = 1

ReadMode = Literal["observed", "assumed"]

IMMUTABLE_TABLES = (
    "raw_responses",
    "records",
    "run_events",
    "gaps",
    "features",
    "entity_links",
    "snapshots",
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS raw_responses (
    raw_id TEXT PRIMARY KEY,
    feed_id TEXT NOT NULL,
    endpoint TEXT NOT NULL,
    params TEXT NOT NULL,
    http_status INTEGER,
    content_type TEXT,
    body_sha256 TEXT NOT NULL,
    body_bytes INTEGER NOT NULL,
    blob_path TEXT NOT NULL,
    ingestion_time TEXT NOT NULL,
    run_id TEXT,
    terms_ref TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS records (
    record_id TEXT PRIMARY KEY,
    feed_id TEXT NOT NULL,
    record_key TEXT NOT NULL,
    version INTEGER NOT NULL,
    event_time TEXT NOT NULL,
    ingestion_time TEXT NOT NULL,
    available_time_assumed TEXT,
    source TEXT NOT NULL,
    entity_type TEXT,
    entity_id TEXT,
    lat REAL,
    lon REAL,
    region TEXT,
    payload TEXT NOT NULL,
    payload_sha256 TEXT NOT NULL,
    quality_flags TEXT NOT NULL,
    lineage TEXT NOT NULL,
    terms_ref TEXT NOT NULL,
    supersedes TEXT REFERENCES records(record_id),
    fix_rule TEXT,
    UNIQUE (feed_id, record_key, version)
);
CREATE INDEX IF NOT EXISTS ix_records_feed_time ON records(feed_id, event_time);
CREATE INDEX IF NOT EXISTS ix_records_entity ON records(entity_type, entity_id, event_time);
CREATE INDEX IF NOT EXISTS ix_records_key ON records(feed_id, record_key, version);

CREATE TABLE IF NOT EXISTS run_events (
    event_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    feed_id TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('started', 'finished')),
    at TEXT NOT NULL,
    status TEXT,
    raw_count INTEGER,
    records_written INTEGER,
    duplicates INTEGER,
    errors TEXT,
    window_start TEXT,
    window_end TEXT,
    code_version TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_run_events_feed ON run_events(feed_id, at);

CREATE TABLE IF NOT EXISTS gaps (
    gap_id TEXT PRIMARY KEY,
    feed_id TEXT NOT NULL,
    window_start TEXT NOT NULL,
    window_end TEXT NOT NULL,
    reason TEXT NOT NULL,
    recorded_at TEXT NOT NULL,
    run_id TEXT
);

CREATE TABLE IF NOT EXISTS features (
    feature_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    entity_type TEXT NOT NULL,
    entity_id TEXT NOT NULL,
    window_start TEXT NOT NULL,
    window_end TEXT NOT NULL,
    value REAL,
    computed_at TEXT NOT NULL,
    code_version TEXT NOT NULL,
    inputs_sha256 TEXT NOT NULL,
    input_count INTEGER NOT NULL,
    quality_flags TEXT NOT NULL,
    params TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_features ON features(name, entity_type, entity_id, window_end);

CREATE TABLE IF NOT EXISTS entity_links (
    link_id TEXT PRIMARY KEY,
    from_type TEXT NOT NULL,
    from_id TEXT NOT NULL,
    to_type TEXT NOT NULL,
    to_id TEXT NOT NULL,
    relation TEXT NOT NULL,
    source TEXT NOT NULL,
    confidence REAL NOT NULL CHECK (confidence >= 0 AND confidence <= 1),
    valid_from TEXT NOT NULL,
    valid_to TEXT,
    recorded_at TEXT NOT NULL,
    public_basis TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS snapshots (
    snapshot_id TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    as_of TEXT NOT NULL,
    mode TEXT NOT NULL,
    query TEXT NOT NULL,
    record_ids TEXT NOT NULL,
    content_sha256 TEXT NOT NULL
);
"""


def _immutable_triggers() -> str:
    out = []
    for t in IMMUTABLE_TABLES:
        out.append(
            f"CREATE TRIGGER IF NOT EXISTS {t}_no_update BEFORE UPDATE ON {t} "
            f"BEGIN SELECT RAISE(ABORT, '{t} is append-only: write a new version instead'); END;"
        )
        out.append(
            f"CREATE TRIGGER IF NOT EXISTS {t}_no_delete BEFORE DELETE ON {t} "
            f"BEGIN SELECT RAISE(ABORT, '{t} is append-only: rows are never deleted'); END;"
        )
    return "\n".join(out)


@dataclass(frozen=True)
class RawRef:
    raw_id: str
    body_sha256: str
    ingestion_time: datetime


@dataclass
class NewRecord:
    """What a parser hands the store. Ingestion time is deliberately absent."""

    record_key: str
    event_time: datetime
    payload: dict[str, Any]
    entity_type: str | None = None
    entity_id: str | None = None
    lat: float | None = None
    lon: float | None = None
    region: str | None = None
    quality_flags: list[str] = field(default_factory=list)
    available_time_assumed: datetime | None = None


@dataclass(frozen=True)
class Record:
    record_id: str
    feed_id: str
    record_key: str
    version: int
    event_time: datetime
    ingestion_time: datetime
    available_time_assumed: datetime | None
    source: str
    entity_type: str | None
    entity_id: str | None
    lat: float | None
    lon: float | None
    region: str | None
    payload: dict[str, Any]
    quality_flags: tuple[str, ...]
    lineage: dict[str, Any]
    terms_ref: str
    supersedes: str | None
    fix_rule: str | None

    def citation(self) -> str:
        return f"{self.record_id} ({self.feed_id} v{self.version})"

    def to_dict(self) -> dict[str, Any]:
        return {
            "record_id": self.record_id,
            "feed_id": self.feed_id,
            "record_key": self.record_key,
            "version": self.version,
            "event_time": iso(self.event_time),
            "ingestion_time": iso(self.ingestion_time),
            "available_time_assumed": (
                iso(self.available_time_assumed) if self.available_time_assumed else None
            ),
            "source": self.source,
            "entity_type": self.entity_type,
            "entity_id": self.entity_id,
            "lat": self.lat,
            "lon": self.lon,
            "region": self.region,
            "payload": self.payload,
            "quality_flags": list(self.quality_flags),
            "lineage": self.lineage,
            "terms_ref": self.terms_ref,
            "supersedes": self.supersedes,
            "fix_rule": self.fix_rule,
        }


@dataclass(frozen=True)
class WriteResult:
    written: list[str]
    duplicates: int


@dataclass(frozen=True)
class Snapshot:
    snapshot_id: str
    as_of: datetime
    mode: ReadMode
    record_ids: tuple[str, ...]
    content_sha256: str


class StoreError(AttestError):
    pass


def _row_to_record(row: sqlite3.Row) -> Record:
    return Record(
        record_id=row["record_id"],
        feed_id=row["feed_id"],
        record_key=row["record_key"],
        version=row["version"],
        event_time=parse_iso(row["event_time"]),
        ingestion_time=parse_iso(row["ingestion_time"]),
        available_time_assumed=(
            parse_iso(row["available_time_assumed"]) if row["available_time_assumed"] else None
        ),
        source=row["source"],
        entity_type=row["entity_type"],
        entity_id=row["entity_id"],
        lat=row["lat"],
        lon=row["lon"],
        region=row["region"],
        payload=json.loads(row["payload"]),
        quality_flags=tuple(json.loads(row["quality_flags"])),
        lineage=json.loads(row["lineage"]),
        terms_ref=row["terms_ref"],
        supersedes=row["supersedes"],
        fix_rule=row["fix_rule"],
    )


class EvidenceStore:
    """Append-only, point-in-time evidence store backed by SQLite plus blob files."""

    def __init__(self, data_dir: Path | str, clock: Clock | None = None,
                 read_only: bool = False) -> None:
        self.data_dir = Path(data_dir)
        self.clock: Clock = clock or SystemClock()
        self.read_only = read_only
        self.db_path = self.data_dir / "evidence.sqlite"
        self.raw_dir = self.data_dir / "raw"
        if read_only:
            if not self.db_path.exists():
                raise StoreError(f"no evidence store at {self.db_path}")
            uri = f"{self.db_path.resolve().as_uri()}?mode=ro"
            self.conn = sqlite3.connect(uri, uri=True, check_same_thread=False)
        else:
            self.data_dir.mkdir(parents=True, exist_ok=True)
            self.conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")
        if not read_only:
            self.conn.execute("PRAGMA journal_mode = WAL")
            self.conn.executescript(SCHEMA + _immutable_triggers())
            self._init_meta()
        self.clock_kind = self._meta("clock_kind")

    # ------------------------------------------------------------------ meta
    def _meta(self, key: str) -> str | None:
        row = self.conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else None

    def _init_meta(self) -> None:
        kind = getattr(self.clock, "kind", "system")
        existing = self._meta("clock_kind")
        if existing is None:
            with self.conn:
                self.conn.execute("INSERT INTO meta VALUES ('schema_version', ?)",
                                  (str(SCHEMA_VERSION),))
                self.conn.execute("INSERT INTO meta VALUES ('clock_kind', ?)", (kind,))
                self.conn.execute("INSERT INTO meta VALUES ('created_at', ?)",
                                  (iso(self.clock.now()),))
        elif existing != kind:
            raise InvariantViolation(
                f"this store was created with a {existing} clock and cannot be written with a "
                f"{kind} clock: simulated and real ingestion times must never mix"
            )

    @property
    def simulated(self) -> bool:
        return self.clock_kind == "simulated"

    def close(self) -> None:
        self.conn.close()

    @contextmanager
    def _tx(self):
        if self.read_only:
            raise StoreError("store opened read-only")
        with self.conn:
            yield self.conn

    def _now(self) -> datetime:
        return utc(self.clock.now())

    # ------------------------------------------------------------------- raw
    def _blob_path(self, feed_id: str, sha: str, when: datetime) -> Path:
        return self.raw_dir / feed_id / when.strftime("%Y-%m-%d") / f"{sha}.gz"

    def put_raw(self, feed_id: str, endpoint: str, params: dict[str, Any], body: bytes,
                *, terms_ref: str, http_status: int | None = None,
                content_type: str | None = None, run_id: str | None = None) -> RawRef:
        """Store a response body exactly as received. Returns its reference."""
        if self.read_only:
            raise StoreError("store opened read-only")
        now = self._now()
        sha = sha256_hex(body)
        path = self._blob_path(feed_id, sha, now)
        if path.exists():
            self._verify_blob(path, sha)
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            with open(tmp, "wb") as fh, gzip.GzipFile(fileobj=fh, mode="wb", mtime=0) as gz:
                gz.write(body)
            tmp.replace(path)
            path.chmod(0o444)
        raw_id = new_id("raw")
        with self._tx() as c:
            c.execute(
                "INSERT INTO raw_responses VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (raw_id, feed_id, endpoint, canonical_json(params), http_status, content_type,
                 sha, len(body), str(path.relative_to(self.data_dir)), iso(now), run_id,
                 terms_ref),
            )
        return RawRef(raw_id=raw_id, body_sha256=sha, ingestion_time=now)

    def put_raw_file(self, feed_id: str, endpoint: str, params: dict[str, Any], src: Path,
                     *, terms_ref: str, http_status: int | None = None,
                     content_type: str | None = None, run_id: str | None = None) -> RawRef:
        """Store a large, already-compressed download (e.g. a zip) as-is, without gzip.

        ``src`` is moved into the store; its hash is computed while streaming.
        """
        if self.read_only:
            raise StoreError("store opened read-only")
        now = self._now()
        h = hashlib.sha256()
        size = 0
        with open(src, "rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                h.update(chunk)
                size += len(chunk)
        sha = h.hexdigest()
        path = self._blob_path(feed_id, sha, now).with_suffix(".bin")
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists():
            Path(src).unlink()
        else:
            shutil.move(str(src), path)
            path.chmod(0o444)
        raw_id = new_id("raw")
        with self._tx() as c:
            c.execute(
                "INSERT INTO raw_responses VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (raw_id, feed_id, endpoint, canonical_json(params), http_status, content_type,
                 sha, size, str(path.relative_to(self.data_dir)), iso(now), run_id,
                 terms_ref),
            )
        return RawRef(raw_id=raw_id, body_sha256=sha, ingestion_time=now)

    def raw_path(self, raw_id: str, verify: bool = True) -> Path:
        """Path of a stored blob (for streaming parsers of large files)."""
        row = self.conn.execute(
            "SELECT blob_path, body_sha256 FROM raw_responses WHERE raw_id = ?", (raw_id,)
        ).fetchone()
        if row is None:
            raise StoreError(f"no raw response {raw_id}")
        path = self.data_dir / row["blob_path"]
        if verify:
            self._verify_blob(path, row["body_sha256"], keep=False)
        return path

    @staticmethod
    def _verify_blob(path: Path, sha: str, keep: bool = True) -> bytes:
        h = hashlib.sha256()
        chunks: list[bytes] = []
        opener = gzip.open if path.suffix == ".gz" else open
        with opener(path, "rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                h.update(chunk)
                if keep:
                    chunks.append(chunk)
        if h.hexdigest() != sha:
            raise InvariantViolation(f"raw blob {path} does not match its recorded hash")
        return b"".join(chunks)

    def read_raw(self, raw_id: str) -> bytes:
        row = self.conn.execute(
            "SELECT blob_path, body_sha256 FROM raw_responses WHERE raw_id = ?", (raw_id,)
        ).fetchone()
        if row is None:
            raise StoreError(f"no raw response {raw_id}")
        return self._verify_blob(self.data_dir / row["blob_path"], row["body_sha256"])

    def verify_raw(self) -> list[str]:
        """Check every blob against its hash. Returns the raw ids that fail."""
        bad = []
        for row in self.conn.execute("SELECT raw_id, blob_path, body_sha256 FROM raw_responses"):
            try:
                self._verify_blob(self.data_dir / row["blob_path"], row["body_sha256"],
                                  keep=False)
            except (OSError, InvariantViolation):
                bad.append(row["raw_id"])
        return bad

    # --------------------------------------------------------------- records
    def _latest_version(self, c: sqlite3.Connection, feed_id: str, key: str) -> sqlite3.Row | None:
        return c.execute(
            "SELECT record_id, version, payload_sha256 FROM records WHERE feed_id = ? AND "
            "record_key = ? ORDER BY version DESC LIMIT 1", (feed_id, key),
        ).fetchone()

    def add_records(self, feed_id: str, source: str, records: Iterable[NewRecord], *,
                    raw_ids: Sequence[str], parser: str, terms_ref: str) -> WriteResult:
        """Write parsed records. Identical re-observations are counted, not re-written.

        A record whose key already exists with a different payload becomes a new
        version that supersedes the old one (the source revised it). Ingestion time is
        the store's clock, and must not precede the raw responses it came from.
        """
        now = self._now()
        if not raw_ids:
            raise InvariantViolation("clean records need lineage: at least one raw response id")
        with self._tx() as c:
            qmarks = ",".join("?" * len(raw_ids))
            rows = c.execute(
                f"SELECT raw_id, ingestion_time FROM raw_responses WHERE raw_id IN ({qmarks})",  # noqa: S608
                list(raw_ids),
            ).fetchall()
            if len(rows) != len(set(raw_ids)):
                raise InvariantViolation("lineage names a raw response the store does not hold")
            if any(parse_iso(r["ingestion_time"]) > now for r in rows):
                raise InvariantViolation("a clean record cannot be ingested before its raw source")
            lineage = canonical_json({"raw_ids": sorted(raw_ids), "parser": parser,
                                      "code_version": code_version()})
            written: list[str] = []
            dupes = 0
            for nr in records:
                payload_json = canonical_json(nr.payload)
                psha = sha256_hex(payload_json)
                prev = self._latest_version(c, feed_id, nr.record_key)
                if prev is not None and prev["payload_sha256"] == psha:
                    dupes += 1
                    continue
                version = 1 if prev is None else prev["version"] + 1
                flags = list(nr.quality_flags)
                if prev is not None and "revised_by_source" not in flags:
                    flags.append("revised_by_source")
                if nr.available_time_assumed is not None and "availability_assumed" not in flags:
                    flags.append("availability_assumed")
                rid = new_id("rec")
                c.execute(
                    "INSERT INTO records VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (rid, feed_id, nr.record_key, version, iso(nr.event_time), iso(now),
                     iso(nr.available_time_assumed) if nr.available_time_assumed else None,
                     source, nr.entity_type, nr.entity_id, nr.lat, nr.lon, nr.region,
                     payload_json, psha, canonical_json(sorted(set(flags))), lineage,
                     terms_ref, prev["record_id"] if prev else None, None),
                )
                written.append(rid)
        return WriteResult(written=written, duplicates=dupes)

    def add_fix(self, record_id: str, new_payload: dict[str, Any], *, fix_rule: str,
                extra_flags: Sequence[str] = ()) -> str:
        """Write a corrected version beside the original. The rule name is mandatory."""
        if not fix_rule or not fix_rule.strip():
            raise InvariantViolation("a fix must name the rule that made it")
        now = self._now()
        with self._tx() as c:
            old = c.execute("SELECT * FROM records WHERE record_id = ?", (record_id,)).fetchone()
            if old is None:
                raise StoreError(f"no record {record_id}")
            latest = self._latest_version(c, old["feed_id"], old["record_key"])
            if latest["record_id"] != record_id:
                raise InvariantViolation(
                    f"{record_id} is not the latest version; fix {latest['record_id']} instead")
            payload_json = canonical_json(new_payload)
            flags = sorted(set(json.loads(old["quality_flags"])) | {"fixed"} | set(extra_flags))
            lineage = json.loads(old["lineage"])
            lineage.update({"fix_rule": fix_rule, "fixed_from": record_id,
                            "code_version": code_version()})
            rid = new_id("rec")
            # A fix made today was not available in the past, even for backfilled data:
            # available_time_assumed stays NULL so assumed-mode reads fall back to now.
            c.execute(
                "INSERT INTO records VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (rid, old["feed_id"], old["record_key"], latest["version"] + 1, old["event_time"],
                 iso(now), None, old["source"], old["entity_type"], old["entity_id"], old["lat"],
                 old["lon"], old["region"], payload_json, sha256_hex(payload_json),
                 canonical_json(flags), canonical_json(lineage), old["terms_ref"], record_id,
                 fix_rule),
            )
        return rid

    def get_record(self, record_id: str) -> Record | None:
        row = self.conn.execute("SELECT * FROM records WHERE record_id = ?",
                                (record_id,)).fetchone()
        return _row_to_record(row) if row else None

    def history(self, feed_id: str, record_key: str) -> list[Record]:
        rows = self.conn.execute(
            "SELECT * FROM records WHERE feed_id = ? AND record_key = ? ORDER BY version",
            (feed_id, record_key)).fetchall()
        return [_row_to_record(r) for r in rows]

    @staticmethod
    def _visible_expr(alias: str, mode: ReadMode) -> str:
        if mode == "observed":
            return f"{alias}.ingestion_time < :as_of"
        if mode == "assumed":
            return f"COALESCE({alias}.available_time_assumed, {alias}.ingestion_time) < :as_of"
        raise ValueError(f"unknown read mode {mode!r}")

    def query(self, *, as_of: datetime, mode: ReadMode = "observed", feed_id: str | None = None,
              entity_type: str | None = None, entity_id: str | None = None,
              start: datetime | None = None, end: datetime | None = None,
              bbox: tuple[float, float, float, float] | None = None,
              region: str | None = None, exclude_flags: Sequence[str] = (),
              limit: int | None = None) -> list[Record]:
        """Records known strictly before ``as_of``, latest visible version of each.

        ``mode="observed"`` (the default, and the only mode the ledger accepts) uses
        the engine's own ingestion time. ``mode="assumed"`` lets backtests read
        backfilled history at an *assumed* availability time; every record read that
        way carries the ``availability_assumed`` flag and reports must say so.

        ``start``/``end`` bound event time as a half-open window [start, end).
        ``bbox`` is (west, south, east, north).
        """
        if as_of is None:
            raise InvariantViolation("as_of is required: every read is point-in-time")
        vis_r = self._visible_expr("r", mode)
        vis_r2 = self._visible_expr("r2", mode)
        where = [vis_r,
                 f"NOT EXISTS (SELECT 1 FROM records r2 WHERE r2.feed_id = r.feed_id AND "  # noqa: S608
                 f"r2.record_key = r.record_key AND r2.version > r.version AND {vis_r2})"]
        params: dict[str, Any] = {"as_of": iso(as_of)}
        if feed_id:
            where.append("r.feed_id = :feed_id")
            params["feed_id"] = feed_id
        if entity_type:
            where.append("r.entity_type = :entity_type")
            params["entity_type"] = entity_type
        if entity_id:
            where.append("r.entity_id = :entity_id")
            params["entity_id"] = entity_id
        if start:
            where.append("r.event_time >= :start")
            params["start"] = iso(start)
        if end:
            where.append("r.event_time < :end")
            params["end"] = iso(end)
        if region:
            where.append("r.region = :region")
            params["region"] = region
        if bbox:
            w, s, e, n = bbox
            where.append("r.lat BETWEEN :s AND :n AND r.lon BETWEEN :w AND :e")
            params.update({"w": w, "s": s, "e": e, "n": n})
        # Only fixed SQL fragments are joined here; every value is a bound parameter.
        sql = (f"SELECT r.* FROM records r WHERE {' AND '.join(where)} "  # noqa: S608
               "ORDER BY r.event_time, r.record_id")
        if limit:
            sql += " LIMIT :limit"
            params["limit"] = int(limit)
        out = [_row_to_record(row) for row in self.conn.execute(sql, params)]
        if exclude_flags:
            bad = set(exclude_flags)
            out = [r for r in out if not bad.intersection(r.quality_flags)]
        return out

    # ------------------------------------------------------------- snapshots
    def snapshot(self, records: Sequence[Record], *, as_of: datetime, mode: ReadMode,
                 query: dict[str, Any]) -> Snapshot:
        """Freeze exactly which record versions a check used, with a content hash."""
        ids = tuple(sorted(r.record_id for r in records))
        content = hash_obj([[r.record_id, r.version, r.to_dict()["payload"]] for r in
                            sorted(records, key=lambda r: r.record_id)])
        sid = new_id("snap")
        with self._tx() as c:
            c.execute("INSERT INTO snapshots VALUES (?,?,?,?,?,?,?)",
                      (sid, iso(self._now()), iso(as_of), mode, canonical_json(query),
                       canonical_json(list(ids)), content))
        return Snapshot(sid, utc(as_of), mode, ids, content)

    def get_snapshot(self, snapshot_id: str) -> Snapshot | None:
        row = self.conn.execute("SELECT * FROM snapshots WHERE snapshot_id = ?",
                                (snapshot_id,)).fetchone()
        if row is None:
            return None
        return Snapshot(row["snapshot_id"], parse_iso(row["as_of"]), row["mode"],
                        tuple(json.loads(row["record_ids"])), row["content_sha256"])

    def verify_snapshot(self, snapshot_id: str) -> bool:
        snap = self.get_snapshot(snapshot_id)
        if snap is None:
            return False
        recs = [self.get_record(i) for i in snap.record_ids]
        if any(r is None for r in recs):
            return False
        content = hash_obj([[r.record_id, r.version, r.payload] for r in
                            sorted(recs, key=lambda r: r.record_id)])
        return content == snap.content_sha256

    # ---------------------------------------------------------------- health
    def run_started(self, feed_id: str, *, window_start: datetime | None = None,
                    window_end: datetime | None = None) -> str:
        run_id = new_id("run")
        with self._tx() as c:
            c.execute(
                "INSERT INTO run_events (event_id, run_id, feed_id, kind, at, window_start, "
                "window_end, code_version) VALUES (?,?,?,?,?,?,?,?)",
                (new_id("evt"), run_id, feed_id, "started", iso(self._now()),
                 iso(window_start) if window_start else None,
                 iso(window_end) if window_end else None, code_version()),
            )
        return run_id

    def run_finished(self, run_id: str, feed_id: str, *, status: str, raw_count: int,
                     records_written: int, duplicates: int, errors: Sequence[str]) -> None:
        if status not in {"ok", "partial", "failed", "blocked"}:
            raise ValueError(f"unknown run status {status!r}")
        with self._tx() as c:
            c.execute(
                "INSERT INTO run_events (event_id, run_id, feed_id, kind, at, status, raw_count, "
                "records_written, duplicates, errors, code_version) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (new_id("evt"), run_id, feed_id, "finished", iso(self._now()), status, raw_count,
                 records_written, duplicates, canonical_json(list(errors)), code_version()),
            )

    def runs(self, feed_id: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        """Collector runs, newest first. A run with no 'finished' event crashed or is live."""
        sql = ("SELECT s.run_id, s.feed_id, s.at AS started, s.window_start, s.window_end, "
               "f.at AS finished, f.status, f.raw_count, f.records_written, f.duplicates, "
               "f.errors FROM run_events s LEFT JOIN run_events f ON f.run_id = s.run_id AND "
               "f.kind = 'finished' WHERE s.kind = 'started'")
        params: list[Any] = []
        if feed_id:
            sql += " AND s.feed_id = ?"
            params.append(feed_id)
        sql += " ORDER BY s.at DESC LIMIT ?"
        params.append(limit)
        out = []
        for r in self.conn.execute(sql, params):
            d = dict(r)
            d["errors"] = json.loads(d["errors"]) if d["errors"] else []
            out.append(d)
        return out

    def record_gap(self, feed_id: str, window_start: datetime, window_end: datetime,
                   reason: str, run_id: str | None = None) -> str:
        """A gap is data: 'we do not know' is stored, so silence is never read as 'nothing'."""
        gid = new_id("gap")
        with self._tx() as c:
            c.execute("INSERT INTO gaps VALUES (?,?,?,?,?,?,?)",
                      (gid, feed_id, iso(window_start), iso(window_end), reason,
                       iso(self._now()), run_id))
        return gid

    def gaps(self, feed_id: str | None = None, *, as_of: datetime | None = None,
             start: datetime | None = None, end: datetime | None = None) -> list[dict[str, Any]]:
        sql = "SELECT * FROM gaps WHERE 1=1"
        params: list[Any] = []
        if feed_id:
            sql += " AND feed_id = ?"
            params.append(feed_id)
        if as_of:
            sql += " AND recorded_at < ?"
            params.append(iso(as_of))
        if start:
            sql += " AND window_end > ?"
            params.append(iso(start))
        if end:
            sql += " AND window_start < ?"
            params.append(iso(end))
        return [dict(r) for r in self.conn.execute(sql + " ORDER BY window_start", params)]

    # -------------------------------------------------------------- features
    def add_feature(self, name: str, entity_type: str, entity_id: str, window_start: datetime,
                    window_end: datetime, value: float | None, inputs: Sequence[Record],
                    params: dict[str, Any], quality_flags: Sequence[str] = ()) -> str:
        fid = new_id("feat")
        with self._tx() as c:
            c.execute(
                "INSERT INTO features VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (fid, name, entity_type, entity_id, iso(window_start), iso(window_end), value,
                 iso(self._now()), code_version(),
                 hash_obj(sorted([r.record_id, r.version] for r in inputs)), len(inputs),
                 canonical_json(sorted(set(quality_flags))), canonical_json(params)),
            )
        return fid

    # ---------------------------------------------------------- entity links
    def add_entity_link(self, from_type: str, from_id: str, to_type: str, to_id: str, *,
                        relation: str, source: str, confidence: float, valid_from: datetime,
                        public_basis: str, valid_to: datetime | None = None) -> str:
        """Link e.g. an aircraft to its operator. Links need a public basis (VISION 13)."""
        if not public_basis.strip():
            raise InvariantViolation("an entity link needs a public basis")
        if from_type in {"person", "private_individual"} or to_type in {"person",
                                                                         "private_individual"}:
            raise InvariantViolation("links to private persons are not stored")
        lid = new_id("link")
        with self._tx() as c:
            c.execute("INSERT INTO entity_links VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                      (lid, from_type, from_id, to_type, to_id, relation, source,
                       float(confidence), iso(valid_from), iso(valid_to) if valid_to else None,
                       iso(self._now()), public_basis))
        return lid

    def links(self, *, as_of: datetime, from_type: str | None = None, from_id: str | None = None,
              to_type: str | None = None, to_id: str | None = None) -> list[dict[str, Any]]:
        """Links known before ``as_of`` and valid at ``as_of``."""
        sql = ("SELECT * FROM entity_links WHERE recorded_at < :as_of AND valid_from <= :as_of "
               "AND (valid_to IS NULL OR valid_to > :as_of)")
        params: dict[str, Any] = {"as_of": iso(as_of)}
        for col, val in (("from_type", from_type), ("from_id", from_id), ("to_type", to_type),
                         ("to_id", to_id)):
            if val:
                sql += f" AND {col} = :{col}"
                params[col] = val
        return [dict(r) for r in self.conn.execute(sql, params)]

    # ----------------------------------------------------------------- stats
    def last_ingested(self, feed_id: str, *, as_of: datetime) -> datetime | None:
        """When this feed last delivered any record, as seen at ``as_of``."""
        row = self.conn.execute(
            "SELECT MAX(ingestion_time) AS t FROM records WHERE feed_id = ? "
            "AND ingestion_time < ?", (feed_id, iso(as_of))).fetchone()
        return parse_iso(row["t"]) if row and row["t"] else None

    def terms_refs(self, feed_id: str) -> list[str]:
        """Every terms reference this feed's records were collected under."""
        return [r["terms_ref"] for r in self.conn.execute(
            "SELECT DISTINCT terms_ref FROM records WHERE feed_id = ? ORDER BY terms_ref",
            (feed_id,))]

    def stats(self) -> dict[str, Any]:
        c = self.conn
        feeds = [dict(r) for r in c.execute(
            "SELECT feed_id, COUNT(*) AS records, MIN(event_time) AS first_event, "
            "MAX(event_time) AS last_event, MAX(ingestion_time) AS last_ingested "
            "FROM records GROUP BY feed_id ORDER BY feed_id")]
        raw = c.execute("SELECT COUNT(*) AS n, COALESCE(SUM(body_bytes),0) AS bytes "
                        "FROM raw_responses").fetchone()
        return {"feeds": feeds, "raw_responses": raw["n"], "raw_bytes": raw["bytes"],
                "clock": self.clock_kind,
                "db_bytes": self.db_path.stat().st_size if self.db_path.exists() else 0}
