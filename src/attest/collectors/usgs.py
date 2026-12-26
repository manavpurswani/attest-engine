"""USGS earthquakes via the FDSN event service (public domain; see the registry entry)."""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

from attest.collectors.base import Collector, Fetched
from attest.core import iso
from attest.store import NewRecord

URL = "https://earthquake.usgs.gov/fdsnws/event/1/query"
#: The service caps a query at 20,000 events; we stay well under it by splitting windows.
WINDOW = timedelta(days=7)


class USGSEarthquakes(Collector):
    feed_id = "usgs_earthquakes"
    parser = "usgs_geojson@1"
    source = URL
    min_interval = 1.0
    #: Assumption for backfills only (not a verified figure): most events are public
    #: within an hour. Revisions after that are invisible to a backfill.
    assumed_lag = timedelta(hours=1)

    def fetch(self, start: datetime | None, end: datetime | None) -> Iterator[Fetched]:
        end = end or datetime.now(UTC)
        start = start or end - timedelta(days=1)
        min_mag = float(self.options.get("min_magnitude", 4.5))
        t = start
        while t < end:
            t2 = min(t + WINDOW, end)
            params = {"format": "geojson", "starttime": iso(t), "endtime": iso(t2),
                      "minmagnitude": min_mag, "orderby": "time-asc", "limit": 20000}
            resp = self.get(URL, params=params)
            yield Fetched(endpoint=URL, params=params, body=resp.content,
                          http_status=resp.status_code,
                          content_type=resp.headers.get("content-type"),
                          window_start=t, window_end=t2)
            t = t2

    def parse(self, fetched: Fetched, *, backfill: bool) -> list[NewRecord]:
        doc = json.loads(fetched.body)
        out = []
        for f in doc.get("features", []):
            p = f.get("properties", {})
            coords = (f.get("geometry") or {}).get("coordinates") or [None, None, None]
            event_time = datetime.fromtimestamp(p["time"] / 1000, tz=UTC)
            flags = []
            if p.get("status") != "reviewed":
                flags.append("unreviewed")
            if p.get("mag") is None:
                flags.append("missing_magnitude")
            out.append(NewRecord(
                record_key=f["id"],
                event_time=event_time,
                payload={
                    "mag": p.get("mag"), "mag_type": p.get("magType"), "place": p.get("place"),
                    "depth_km": coords[2], "status": p.get("status"), "type": p.get("type"),
                    "tsunami": p.get("tsunami"), "sig": p.get("sig"),
                    "updated": iso(datetime.fromtimestamp(p["updated"] / 1000, tz=UTC))
                    if p.get("updated") else None,
                    "net": p.get("net"),
                },
                entity_type="seismic_event", entity_id=f["id"],
                lon=coords[0], lat=coords[1], region=p.get("place"),
                quality_flags=flags,
                available_time_assumed=self.assumed_available(event_time, backfill),
            ))
        return out
