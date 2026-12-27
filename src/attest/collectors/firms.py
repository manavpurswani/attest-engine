"""NASA FIRMS fire detections via the area API (CC0 unless marked; see the registry entry).

The MAP_KEY sits in the URL path, so endpoints are stored with ``{MAP_KEY}`` in its
place and the key never reaches the store or the logs.
"""

from __future__ import annotations

import csv
import io
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta

from attest.collectors.base import Collector, CollectorError, Fetched
from attest.store import NewRecord

BASE = "https://firms.modaps.eosdis.nasa.gov/api"
MAX_DAYS = 5  # the area API accepts DAY_RANGE 1..5


class NasaFirms(Collector):
    feed_id = "nasa_firms"
    parser = "firms_area_csv@1"
    source = BASE + "/area/csv"
    needs_key = True
    min_interval = 1.0
    #: Assumption for backfills only: NRT detections are public within about 3 hours.
    assumed_lag = timedelta(hours=3)

    def _url(self, *parts: str) -> tuple[str, str]:
        real = "/".join([BASE, parts[0], "csv", self.key or "", *parts[1:]])
        shown = "/".join([BASE, parts[0], "csv", "{MAP_KEY}", *parts[1:]])
        return real, shown

    def availability(self) -> dict[str, tuple[date, date]]:
        real, _ = self._url("data_availability", "ALL")
        resp = self.get(real)
        if resp.status_code != 200:
            raise CollectorError(f"FIRMS data_availability returned HTTP {resp.status_code}")
        out = {}
        for row in csv.DictReader(io.StringIO(resp.text)):
            try:
                out[row["data_id"]] = (date.fromisoformat(row["min_date"]),
                                       date.fromisoformat(row["max_date"]))
            except (KeyError, ValueError):
                continue
        return out

    def fetch(self, start: datetime | None, end: datetime | None) -> Iterator[Fetched]:
        source = self.options.get("source", "VIIRS_SNPP_NRT")
        bbox = self.options.get("bbox", "world")
        end_d = (end or datetime.now(UTC)).date()
        start_d = (start.date() if start else end_d - timedelta(days=1))
        d = start_d
        while d < end_d or d == start_d:
            days = max(1, min(MAX_DAYS, (end_d - d).days or 1))
            real, shown = self._url("area", source, str(bbox), str(days), d.isoformat())
            resp = self.get(real)
            ws = datetime(d.year, d.month, d.day, tzinfo=UTC)
            yield Fetched(endpoint=shown, params={"source": source, "area": bbox, "days": days,
                                                  "date": d.isoformat()},
                          body=resp.content, http_status=resp.status_code,
                          content_type=resp.headers.get("content-type"),
                          window_start=ws, window_end=ws + timedelta(days=days),
                          context={"source": source})
            d = d + timedelta(days=days)
            if d >= end_d:
                break

    def parse(self, fetched: Fetched, *, backfill: bool) -> list[NewRecord]:
        text = fetched.body.decode("utf-8", errors="replace")
        if text.lstrip().lower().startswith(("invalid", "error")):
            raise CollectorError(f"FIRMS said: {text.strip()[:120]}")
        out = []
        src = fetched.context.get("source", "")
        for row in csv.DictReader(io.StringIO(text)):
            try:
                lat, lon = float(row["latitude"]), float(row["longitude"])
                hhmm = row["acq_time"].zfill(4)
                t = datetime.fromisoformat(row["acq_date"]).replace(
                    hour=int(hhmm[:2]), minute=int(hhmm[2:]), tzinfo=UTC)
            except (KeyError, ValueError):
                continue
            flags = []
            conf = row.get("confidence", "")
            if conf in ("l", "low") or (conf.isdigit() and int(conf) < 30):
                flags.append("low_confidence")
            key = f"{src}:{row.get('satellite', '')}:{lat:.4f}:{lon:.4f}:{row['acq_date']}:{hhmm}"
            out.append(NewRecord(
                record_key=key, event_time=t,
                payload={k: row.get(k) for k in ("bright_ti4", "bright_ti5", "brightness",
                                                 "frp", "confidence", "satellite", "instrument",
                                                 "daynight", "version", "scan", "track")
                         if row.get(k) not in (None, "")},
                entity_type="fire_detection", lat=lat, lon=lon, quality_flags=flags,
                available_time_assumed=self.assumed_available(t, backfill),
            ))
        if not out and text.lower().startswith("latitude"):
            # A valid answer with no detections. Keep it as evidence that the feed was
            # read and saw nothing, so a quiet day is never mistaken for a silent feed.
            day = str(fetched.params.get("date") or "")
            area = str(fetched.params.get("area") or "")
            start = fetched.window_start or (datetime.fromisoformat(day).replace(tzinfo=UTC)
                                             if day else datetime.now(UTC))
            out.append(NewRecord(
                record_key=f"{src}:{area}:{day}:empty", event_time=start,
                payload={"detections": 0, "area": area, "days": fetched.params.get("days")},
                entity_type="area_window", region=area, quality_flags=["empty_window"],
                available_time_assumed=self.assumed_available(start, backfill)))
        return out
