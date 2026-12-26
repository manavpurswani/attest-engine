"""Small primitives every other module depends on: UTC time, clocks, canonical hashing.

Two rules live here because everything else leans on them:

* Every stored time is timezone-aware UTC. A naive datetime is a bug, so it raises.
* Ingestion time comes from a Clock owned by the store or ledger, never from the
  caller. That is what makes "the engine learned of this at time T" a fact rather
  than a claim a collector can make up.
"""

from __future__ import annotations

import functools
import hashlib
import json
import os
import subprocess
import uuid
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol

DISCLAIMER = "Research output, not investment advice. Paper trading only."


class AttestError(Exception):
    """Base class for errors the engine raises on purpose."""


class InvariantViolation(AttestError):
    """An operation would break one of the engine's hard rules."""


def utc(dt: datetime | str) -> datetime:
    """Return ``dt`` as an aware UTC datetime. Naive datetimes are rejected."""
    if isinstance(dt, str):
        s = dt.strip().replace("Z", "+00:00")
        dt = datetime.fromisoformat(s)
    if dt.tzinfo is None or dt.tzinfo.utcoffset(dt) is None:
        raise ValueError(f"naive datetime {dt!r}: every time must carry a UTC offset")
    return dt.astimezone(UTC)


def iso(dt: datetime) -> str:
    """Canonical text form of a UTC time: microsecond precision, 'Z' suffix.

    Fixed width, so lexical order in SQLite equals time order.
    """
    return utc(dt).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def parse_iso(s: str) -> datetime:
    return utc(s)


class Clock(Protocol):
    def now(self) -> datetime: ...


class SystemClock:
    kind = "system"

    def now(self) -> datetime:
        return datetime.now(UTC)


@dataclass
class SimulatedClock:
    """A clock that only moves when told to. Used by tests and the synthetic demo.

    Anything produced under a simulated clock is marked as such in the store and
    ledger metadata, so it can never be passed off as a real-time record.
    """

    current: datetime
    kind: str = field(default="simulated", init=False)

    def __post_init__(self) -> None:
        self.current = utc(self.current)

    def now(self) -> datetime:
        return self.current

    def advance(self, delta: timedelta) -> datetime:
        if delta < timedelta(0):
            raise ValueError("a clock cannot run backwards")
        self.current = self.current + delta
        return self.current

    def set(self, when: datetime) -> datetime:
        when = utc(when)
        if when < self.current:
            raise ValueError("a clock cannot run backwards")
        self.current = when
        return self.current


def canonical_json(obj: Any) -> str:
    """Deterministic JSON: sorted keys, no whitespace, UTF-8, datetimes as ISO UTC."""

    def default(o: Any) -> Any:
        if isinstance(o, datetime):
            return iso(o)
        if isinstance(o, date):
            return o.isoformat()
        if isinstance(o, Path):
            return str(o)
        if hasattr(o, "item"):  # numpy scalars
            return o.item()
        raise TypeError(f"not JSON serialisable: {type(o).__name__}")

    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                      default=default, allow_nan=False)


def sha256_hex(data: bytes | str) -> str:
    if isinstance(data, str):
        data = data.encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def hash_obj(obj: Any) -> str:
    return sha256_hex(canonical_json(obj))


def new_id(prefix: str) -> str:
    """Readable unique id, e.g. ``rec_3f2a...``. Random, so it leaks nothing."""
    return f"{prefix}_{uuid.uuid4().hex[:20]}"


@functools.cache
def code_version() -> str:
    """The code version recorded in lineage: git commit if available, else package version.

    Computed once per process.
    """
    env = os.environ.get("ATTEST_CODE_VERSION")
    if env:
        return env
    here = Path(__file__).resolve().parent
    try:
        out = subprocess.run(
            ["git", "rev-parse", "--short=12", "HEAD"],  # noqa: S607
            cwd=here, capture_output=True, text=True, timeout=5, check=False,
        )
        if out.returncode == 0 and out.stdout.strip():
            dirty = subprocess.run(
                ["git", "status", "--porcelain", "--untracked-files=no"],  # noqa: S607
                cwd=here, capture_output=True, text=True, timeout=5, check=False,
            )
            suffix = "-dirty" if dirty.stdout.strip() else ""
            return f"git:{out.stdout.strip()}{suffix}"
    except (OSError, subprocess.SubprocessError):
        pass
    from importlib.metadata import PackageNotFoundError, version

    try:
        return f"pkg:{version('attest-engine')}"
    except PackageNotFoundError:
        return "unknown"
