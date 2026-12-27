"""Bring-your-own daily prices from a CSV file.

The engine cannot know the terms of a file someone brings, so the public registry's
``user_prices_csv`` entry is a template marked ``unverified`` and is refused. To load
a file, add a private feed entry (``data/private/feeds.yaml``) that names the real
source, its terms and the date they were read, with ``role: base`` and
``endpoint: file``. The import then runs through the same terms gate, raw-first
storage and run log as any collector.

Expected columns (header row required, extra columns ignored)::

    date,ticker,close[,volume]

Dates are ISO (``2026-12-23``). Each row becomes a bar dated at that day's 16:00
New York close. Rows that do not parse are counted and reported, never guessed.
"""

from __future__ import annotations

import csv
import io
import math
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path

from attest.core import AttestError
from attest.paper import close_time
from attest.registry import Registry
from attest.store import EvidenceStore, NewRecord

REQUIRED_COLUMNS = ("date", "ticker", "close")
PARSER = "prices_csv@1"


@dataclass
class ImportReport:
    feed_id: str
    rows: int = 0
    written: int = 0
    unchanged: int = 0
    rejected: list[str] = field(default_factory=list)
    status: str = "ok"


def import_prices_csv(store: EvidenceStore, registry: Registry, feed_id: str, path: Path, *,
                      adjusted: bool, backfill: bool = True,
                      lag: timedelta = timedelta(hours=1)) -> ImportReport:
    """Load a prices CSV into ``feed_id``. ``adjusted`` says whether the file's closes
    are split-adjusted (most free downloads are), which is recorded on every bar."""
    rep = ImportReport(feed_id)
    run_id = store.run_started(feed_id)

    def finish(status: str) -> ImportReport:
        rep.status = status
        store.run_finished(run_id, feed_id, status=status, raw_count=1 if rep.rows else 0,
                           records_written=rep.written, duplicates=rep.unchanged,
                           errors=rep.rejected[:50])
        return rep

    try:
        feed = registry.gate(feed_id)
    except (AttestError, KeyError) as exc:  # blocked terms and unknown feeds alike
        rep.rejected.append(str(exc))
        return finish("blocked")
    if feed.role != "base" or feed.raw.get("endpoint") != "file":
        rep.rejected.append(f"{feed_id} must be a base feed with endpoint: file")
        return finish("blocked")

    body = Path(path).read_bytes()
    text = body.decode("utf-8-sig")
    reader = csv.DictReader(io.StringIO(text))
    cols = [c.strip().lower() for c in (reader.fieldnames or [])]
    missing = [c for c in REQUIRED_COLUMNS if c not in cols]
    if missing:
        rep.rejected.append(f"missing columns: {', '.join(missing)}")
        return finish("failed")
    raw = store.put_raw(feed_id, f"file:{Path(path).name}", {"adjusted": adjusted}, body,
                        terms_ref=feed.terms_ref, content_type="text/csv", run_id=run_id)
    records: list[NewRecord] = []
    seen: set[str] = set()
    for i, row in enumerate(reader, start=2):
        row = {(k or "").strip().lower(): (v or "").strip() for k, v in row.items()}
        rep.rows += 1
        try:
            d = date.fromisoformat(row["date"])
            ticker = row["ticker"].upper()
            c = float(row["close"])
            v = float(row["volume"]) if row.get("volume") else None
            if not ticker or not math.isfinite(c) or c <= 0:
                raise ValueError("close must be a positive number")
        except (KeyError, ValueError) as exc:
            rep.rejected.append(f"line {i}: {exc}")
            continue
        key = f"{ticker}:{d.isoformat()}"
        if key in seen:
            rep.rejected.append(f"line {i}: duplicate {key}")
            continue
        seen.add(key)
        t = close_time(d)
        flags = ["adjusted_prices"] if adjusted else []
        records.append(NewRecord(
            record_key=key, event_time=t, entity_type="ticker", entity_id=ticker,
            payload={"ticker": ticker, "date": d.isoformat(), "c": c, "v": v,
                     "adjusted": adjusted},
            quality_flags=flags, available_time_assumed=t + lag if backfill else None))
    if records:
        res = store.add_records(feed_id, f"file:{Path(path).name}", records,
                                raw_ids=[raw.raw_id], parser=PARSER, terms_ref=feed.terms_ref)
        rep.written, rep.unchanged = len(res.written), res.duplicates
    return finish("partial" if rep.rejected else "ok")
