"""Aircraft near a point from adsb.lol (ODbL 1.0; see the registry entry).

Each poll is one snapshot of aircraft within a radius of a place, usually an
airport. Aircraft flagged by their owners for privacy (FAA LADD, or a Privacy ICAO
Address) are dropped before anything is stored: the engine has no use for them and
VISION section 13 forbids publishing identifiable private movements.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

from attest.collectors.base import Collector, Fetched
from attest.store import NewRecord

API = "https://api.adsb.lol/v2/point/{lat}/{lon}/{radius}"
# readsb database flags: 1 military, 2 interesting, 4 PIA, 8 LADD.
PRIVACY_FLAGS = 4 | 8


class AdsbLolAircraft(Collector):
    feed_id = "adsblol_aircraft"
    parser = "adsblol_v2_point@1"
    source = "https://api.adsb.lol/v2/point"
    min_interval = 2.0

    def places(self) -> list[dict]:
        return list(self.options.get("places") or [])

    def fetch(self, start: datetime | None, end: datetime | None) -> Iterator[Fetched]:
        for place in self.places():
            radius = int(min(250, place.get("radius_nm", 25)))
            url = API.format(lat=place["lat"], lon=place["lon"], radius=radius)
            resp = self.get(url)
            yield Fetched(endpoint=url, params={"place": place["id"]}, body=resp.content,
                          http_status=resp.status_code,
                          content_type=resp.headers.get("content-type"),
                          context={"place": place})

    def parse(self, fetched: Fetched, *, backfill: bool) -> list[NewRecord]:
        doc = json.loads(fetched.body)
        now_ms = doc.get("now")
        snap = datetime.fromtimestamp(now_ms / 1000, tz=UTC) if now_ms else None
        place = fetched.context["place"]
        out = []
        for ac in doc.get("ac", []):
            if int(ac.get("dbFlags", 0) or 0) & PRIVACY_FLAGS:
                continue
            hexid = (ac.get("hex") or "").lower()
            if not hexid or hexid.startswith("~") or snap is None:
                continue  # "~" marks non-ICAO (TIS-B) addresses: no stable identity
            seen = float(ac.get("seen_pos", ac.get("seen", 0)) or 0)
            t = snap - timedelta(seconds=seen)
            flags = []
            if seen > 60:
                flags.append("stale_position")
            if ac.get("lat") is None:
                flags.append("no_position")
            out.append(NewRecord(
                record_key=f"{hexid}:{now_ms}", event_time=t,
                payload={k: ac.get(k) for k in ("flight", "r", "t", "alt_baro", "gs", "track",
                                                "category", "squawk", "type")
                         if ac.get(k) is not None} | {"place": place["id"]},
                entity_type="aircraft", entity_id=hexid, lat=ac.get("lat"), lon=ac.get("lon"),
                region=place["id"], quality_flags=flags,
            ))
        if not out:
            # An empty snapshot is still evidence ("nothing seen"), so keep a marker record.
            out.append(NewRecord(record_key=f"empty:{place['id']}:{now_ms}",
                                 event_time=snap or datetime.now(UTC),
                                 payload={"place": place["id"], "aircraft": 0},
                                 entity_type="place", entity_id=place["id"],
                                 region=place["id"], quality_flags=["empty_snapshot"]))
        return out
