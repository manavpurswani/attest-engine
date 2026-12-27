"""Collector framework: terms gate first, raw response stored before parsing, health always.

A collector run goes:

1. Terms gate. If the feed's registry entry does not allow collection, the run is
   logged as ``blocked`` and no request is sent.
2. Key check. A feed that needs a key and has none is logged as ``blocked`` with a
   plain reason. Keys come from the environment (``.env`` via python-dotenv) and are
   never logged, stored or put in an endpoint string.
3. For each request: store the raw body exactly as received, then parse it into
   clean records with lineage pointing at that raw response.
4. Health: a ``started`` event before the first request and a ``finished`` event
   with counts and errors, so a silent feed can be told apart from a quiet world.
   A window that could not be fetched is written as a gap.

Collectors are run by hand (``attest collect``). This project installs no
schedulers; see docs/COLLECTING.md for how an owner can schedule them privately.
"""

from __future__ import annotations

import os
import re
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, ClassVar

import httpx

from attest.core import AttestError, utc
from attest.registry import Feed, Registry, TermsBlocked
from attest.store import EvidenceStore, NewRecord

USER_AGENT = "attest-engine/0.1 (paper-only research; +https://github.com/manavpurswani/attest-engine)"
_SECRET_RE = re.compile(r"(?i)(key|token|secret|password|apikey|api_key)=([^&\s]+)")


class CollectorError(AttestError):
    pass


#: A feed whose terms were not re-read within this many days is not collected.
TERMS_MAX_AGE_DAYS = 90
#: tries again after a network error (not after an HTTP error status)
TRANSIENT_RETRIES = 3
RETRY_WAIT_S = 30.0


class RateLimited(CollectorError):
    """The source said stop (HTTP 429). The run ends; nothing is retried in a loop."""


@dataclass
class Fetched:
    endpoint: str  # never contains a secret
    params: dict[str, Any]  # never contains a secret
    body: bytes
    http_status: int | None
    content_type: str | None
    window_start: datetime | None = None
    window_end: datetime | None = None
    context: dict[str, Any] = field(default_factory=dict)
    #: For large downloads: the body was streamed to this file instead of memory.
    body_path: Path | None = None


@dataclass
class RunReport:
    feed_id: str
    run_id: str | None
    status: str
    raw_count: int = 0
    records_written: int = 0
    duplicates: int = 0
    errors: list[str] = field(default_factory=list)
    gaps: list[str] = field(default_factory=list)


def redact(text: str, secrets: list[str]) -> str:
    for s in secrets:
        if s:
            text = text.replace(s, "[redacted]")
    return _SECRET_RE.sub(r"\1=[redacted]", text)


def env_key(name: str | None) -> str | None:
    if not name:
        return None
    try:
        from dotenv import load_dotenv

        load_dotenv(override=False)
    except ImportError:  # pragma: no cover
        pass
    val = os.environ.get(name, "").strip()
    return val or None


class Collector:
    """Subclasses set ``feed_id`` and ``parser`` and implement ``fetch`` and ``parse``."""

    feed_id: ClassVar[str]
    parser: ClassVar[str]
    source: ClassVar[str]
    needs_key: ClassVar[bool] = False
    #: Minimum seconds between requests, from the feed's published limits.
    min_interval: ClassVar[float] = 1.0
    #: For backfills only: an *assumed* delay between an event and the moment the
    #: public could have read it. Records written with it are flagged
    #: availability_assumed, and ledger labels may never use them.
    assumed_lag: ClassVar[timedelta | None] = None

    def __init__(self, http: httpx.Client | None = None, *, key: str | None = None,
                 sleep: Callable[[float], None] = time.sleep, **options: Any) -> None:
        self.http = http or httpx.Client(timeout=httpx.Timeout(60.0, connect=15.0),
                                         headers={"User-Agent": USER_AGENT},
                                         follow_redirects=True)
        self.key = key
        self.sleep = sleep
        self.options = options
        self._last_request = 0.0

    # -- subclass API -------------------------------------------------------
    def fetch(self, start: datetime | None, end: datetime | None) -> Iterator[Fetched]:
        raise NotImplementedError

    def parse(self, fetched: Fetched, *, backfill: bool) -> list[NewRecord]:
        raise NotImplementedError

    # -- helpers --------------------------------------------------------------
    def get(self, url: str, *, params: dict[str, Any] | None = None,
            headers: dict[str, str] | None = None) -> httpx.Response:
        wait = self.min_interval - (time.monotonic() - self._last_request)
        if wait > 0:
            self.sleep(wait)
        for attempt in range(TRANSIENT_RETRIES + 1):
            try:
                resp = self.http.get(url, params=params, headers=headers)
                break
            except (httpx.ConnectError, httpx.ReadError, httpx.RemoteProtocolError,
                    httpx.ConnectTimeout, httpx.ReadTimeout):
                # A dropped connection or a DNS blip: wait and try the same request
                # again, a few times, before the run stops and records a gap.
                if attempt == TRANSIENT_RETRIES:
                    raise
                self.sleep(RETRY_WAIT_S * (attempt + 1))
            finally:
                self._last_request = time.monotonic()
        if resp.status_code == 429:
            raise RateLimited(f"{self.feed_id}: source returned 429 (rate limit); stopping")
        return resp

    def assumed_available(self, event_time: datetime, backfill: bool) -> datetime | None:
        if not backfill or self.assumed_lag is None:
            return None
        return event_time + self.assumed_lag


def run_collector(collector: Collector, store: EvidenceStore, registry: Registry, *,
                  start: datetime | None = None, end: datetime | None = None,
                  backfill: bool = False) -> RunReport:
    """Run one collection pass with the terms gate, raw-first storage and health events."""
    feed_id = collector.feed_id
    start = utc(start) if start else None
    end = utc(end) if end else None
    run_id = store.run_started(feed_id, window_start=start, window_end=end)
    report = RunReport(feed_id=feed_id, run_id=run_id, status="ok")
    secrets = [collector.key] if collector.key else []

    def finish(status: str) -> RunReport:
        report.status = status
        store.run_finished(run_id, feed_id, status=status, raw_count=report.raw_count,
                           records_written=report.records_written,
                           duplicates=report.duplicates, errors=report.errors)
        return report

    try:
        feed: Feed = registry.gate(feed_id)
    except TermsBlocked as exc:
        report.errors.append(str(exc))
        return finish("blocked")
    today = store.clock.now().date()
    if feed in registry.stale(today, TERMS_MAX_AGE_DAYS):
        report.errors.append(
            f"{feed_id}: terms last checked {feed.checked}, more than {TERMS_MAX_AGE_DAYS} days "
            "ago. Re-read the terms page, then update `checked` in the registry; nothing was "
            "fetched.")
        return finish("blocked")
    if collector.needs_key and not collector.key:
        report.errors.append(
            f"{feed_id}: no key. Set {feed.key_env} in .env (see .env.example); nothing was "
            "fetched.")
        return finish("blocked")

    try:
        for fetched in collector.fetch(start, end):
            endpoint = redact(fetched.endpoint, secrets)
            params = {k: redact(str(v), secrets) for k, v in fetched.params.items()}
            if fetched.http_status is not None and fetched.http_status >= 400:
                msg = f"HTTP {fetched.http_status} from {endpoint}"
                report.errors.append(msg)
                if fetched.window_start and fetched.window_end:
                    report.gaps.append(store.record_gap(
                        feed_id, fetched.window_start, fetched.window_end, msg, run_id))
                continue
            if fetched.body_path is not None:
                raw = store.put_raw_file(feed_id, endpoint, params, fetched.body_path,
                                         terms_ref=feed.terms_ref,
                                         http_status=fetched.http_status,
                                         content_type=fetched.content_type, run_id=run_id)
                fetched.context["raw_path"] = store.raw_path(raw.raw_id, verify=False)
            else:
                raw = store.put_raw(feed_id, endpoint, params, fetched.body,
                                    terms_ref=feed.terms_ref, http_status=fetched.http_status,
                                    content_type=fetched.content_type, run_id=run_id)
            fetched.context["raw_id"] = raw.raw_id
            report.raw_count += 1
            try:
                records = collector.parse(fetched, backfill=backfill)
            except Exception as exc:  # parsing failure: raw is kept, error is recorded
                report.errors.append(f"parse error in {raw.raw_id}: "
                                     f"{redact(str(exc), secrets)[:300]}")
                continue
            if records:
                res = store.add_records(feed_id, collector.source, records,
                                        raw_ids=[raw.raw_id], parser=collector.parser,
                                        terms_ref=feed.terms_ref)
                report.records_written += len(res.written)
                report.duplicates += res.duplicates
    except RateLimited as exc:
        report.errors.append(str(exc))
        if start and end:
            report.gaps.append(store.record_gap(feed_id, start, end,
                                                "rate limited (429); window not complete",
                                                run_id))
        return finish("partial" if report.raw_count else "failed")
    except (httpx.HTTPError, OSError, CollectorError) as exc:
        report.errors.append(redact(f"{type(exc).__name__}: {exc}", secrets)[:500])
        if start and end:
            report.gaps.append(store.record_gap(feed_id, start, end,
                                                "collector error; window not complete",
                                                run_id))
        return finish("partial" if report.raw_count else "failed")
    return finish("partial" if report.errors else "ok")


def download_to(path: Path, resp_stream: httpx.Response) -> int:
    """Stream a large body to ``path``; returns bytes written."""
    n = 0
    with open(path, "wb") as fh:
        for chunk in resp_stream.iter_bytes(1 << 20):
            fh.write(chunk)
            n += len(chunk)
    return n
