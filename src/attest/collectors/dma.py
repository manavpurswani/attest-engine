"""Danish historical AIS (PSI-act open data; see the registry entry for its conditions).

One file per day, about 0.6 GB zipped (checked 2026-12-26). The zip is stored as
received in the raw layer; the clean layer keeps only what a rule could use:
commercial vessels (tankers and cargo ships by default) inside named zones, at most
one position per vessel, zone and hour.

Leisure craft are dropped before parsing finishes. Most small class B craft are
private boats whose movements can identify people, and the DMA conditions forbid
combining this data so that persons become identifiable.

Timestamps: the DMA readme gives the format (``31/12/2015 23:59:59``) but not the
time zone. They are read as UTC, and every record carries the ``tz_assumed_utc``
flag until that is verified.
"""

from __future__ import annotations

import csv
import io
import re
import zipfile
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from attest.collectors.base import Collector, CollectorError, Fetched
from attest.store import NewRecord

BUCKET = "http://aisdata.ais.dk.s3.eu-central-1.amazonaws.com"
SITE = "http://aisdata.ais.dk"

#: Approximate boxes (west, south, east, north) drawn for this engine; they are not
#: official port or strait boundaries.
DEFAULT_ZONES = {
    "skagen_anchorage": (10.40, 57.55, 11.20, 57.95),
    "great_belt": (10.75, 55.15, 11.25, 55.65),
    "the_sound": (12.45, 55.55, 12.85, 56.15),
}
DEFAULT_SHIP_TYPES = ("Tanker", "Cargo")
EXCLUDED_TYPES = ("Pleasure", "Sailing")


def file_key(d: date, today: date) -> list[str]:
    """Candidate object keys for a day: current-year files sit at the root, older ones
    in a year folder (layout observed 2026-12-26)."""
    name = f"aisdk-{d.isoformat()}.zip"
    return [name, f"{d.year}/{name}"] if d.year >= today.year else [f"{d.year}/{name}", name]


def parse_listing(xml: str) -> dict[str, tuple[datetime, int]]:
    out = {}
    for key, mod, size in re.findall(
            r"<Key>([^<]+)</Key><LastModified>([^<]+)</LastModified>.*?<Size>(\d+)</Size>", xml,
            flags=re.S):
        out[key] = (datetime.fromisoformat(mod.replace("Z", "+00:00")).astimezone(UTC),
                    int(size))
    return out


class DanishAIS(Collector):
    feed_id = "dma_ais"
    parser = "dma_aisdk_csv@1"
    source = SITE
    min_interval = 2.0
    #: Observed 2026-12-26: recent daily files were published about 2 to 3 days after
    #: the day they cover. Backfills use the file's own publication time when it is
    #: within 7 days of the day; older files were re-uploaded later, so for those a
    #: 3-day lag is assumed.
    assumed_lag = timedelta(days=3)

    def _publication(self, d: date) -> tuple[str, datetime | None, int | None]:
        today = datetime.now(UTC).date()
        for key in file_key(d, today):
            resp = self.get(f"{BUCKET}/", params={"list-type": "2", "prefix": key})
            listing = parse_listing(resp.text)
            if key in listing:
                mod, size = listing[key]
                return key, mod, size
        raise CollectorError(f"no DMA file for {d.isoformat()}")

    def fetch(self, start: datetime | None, end: datetime | None) -> Iterator[Fetched]:
        if start is None:
            raise CollectorError("dma_ais needs --since (it downloads whole days)")
        end = end or start + timedelta(days=1)
        tmp_dir = Path(self.options.get("tmp_dir", "data/tmp"))
        tmp_dir.mkdir(parents=True, exist_ok=True)
        d = start.date()
        while d < end.date() or d == start.date():
            key, published, size = self._publication(d)
            url = f"{SITE}/{key}"
            tmp = tmp_dir / f"dma-{d.isoformat()}.zip.part"
            wait = self.min_interval
            self.sleep(wait)
            with self.http.stream("GET", url) as resp:
                status = resp.status_code
                if status == 200:
                    with open(tmp, "wb") as fh:
                        for chunk in resp.iter_bytes(1 << 20):
                            fh.write(chunk)
            ws = datetime(d.year, d.month, d.day, tzinfo=UTC)
            yield Fetched(endpoint=url, params={"day": d.isoformat(), "bytes": size},
                          body=b"", body_path=tmp if status == 200 else None,
                          http_status=status, content_type="application/zip",
                          window_start=ws, window_end=ws + timedelta(days=1),
                          context={"day": d, "published": published})
            d += timedelta(days=1)
            if d >= end.date():
                break

    def _available(self, ctx: dict, event_day: date, backfill: bool) -> datetime | None:
        if not backfill:
            return None
        published = ctx.get("published")
        if published and (published.date() - event_day).days <= 7:
            return published
        return datetime(event_day.year, event_day.month, event_day.day, tzinfo=UTC) + \
            timedelta(days=1) + self.assumed_lag

    def parse(self, fetched: Fetched, *, backfill: bool) -> list[NewRecord]:
        path: Path = fetched.context["raw_path"]
        zones = self.options.get("zones") or DEFAULT_ZONES
        types = tuple(self.options.get("ship_types") or DEFAULT_SHIP_TYPES)
        day: date = fetched.context["day"]
        avail = self._available(fetched.context, day, backfill)
        seen: set[tuple[str, str, int]] = set()
        out: list[NewRecord] = []
        with zipfile.ZipFile(path) as zf:
            names = [n for n in zf.namelist() if n.lower().endswith(".csv")]
            if not names:
                raise CollectorError("zip holds no CSV")
            with zf.open(names[0]) as fh:
                reader = csv.reader(io.TextIOWrapper(fh, encoding="utf-8", errors="replace"))
                header = next(reader)
                col = {h.strip().lstrip("#").strip(): i for i, h in enumerate(header)}
                need = ("Timestamp", "MMSI", "Latitude", "Longitude", "Ship type")
                if any(n not in col for n in need):
                    raise CollectorError(f"unexpected DMA header: {header[:6]}")
                for row in reader:
                    st = row[col["Ship type"]]
                    if st not in types or st in EXCLUDED_TYPES:
                        continue
                    try:
                        lat = float(row[col["Latitude"]].replace(",", "."))
                        lon = float(row[col["Longitude"]].replace(",", "."))
                    except ValueError:
                        continue
                    zone = next((z for z, (w, s, e, n) in zones.items()
                                 if s <= lat <= n and w <= lon <= e), None)
                    if zone is None:
                        continue
                    try:
                        t = datetime.strptime(row[col["Timestamp"]], "%d/%m/%Y %H:%M:%S") \
                            .replace(tzinfo=UTC)
                    except ValueError:
                        continue
                    mmsi = row[col["MMSI"]]
                    k = (mmsi, zone, t.hour)
                    if k in seen:
                        continue
                    seen.add(k)

                    def g(name: str, row=row) -> str | None:
                        i = col.get(name)
                        v = row[i].strip() if i is not None and i < len(row) else ""
                        return v or None

                    flags = ["tz_assumed_utc"]
                    if mmsi.startswith(("0", "1", "9")) or len(mmsi) != 9:
                        flags.append("suspect_mmsi")
                    out.append(NewRecord(
                        record_key=f"{mmsi}:{zone}:{t:%Y-%m-%dT%H}", event_time=t,
                        payload={"mmsi": mmsi, "imo": g("IMO"), "name": g("Name"),
                                 "ship_type": st, "cargo_type": g("Cargo type"),
                                 "draught_m": g("Draught"), "sog_kn": g("SOG"),
                                 "nav_status": g("Navigational status"),
                                 "destination": g("Destination"), "zone": zone},
                        entity_type="vessel", entity_id=mmsi, lat=lat, lon=lon, region=zone,
                        quality_flags=flags, available_time_assumed=avail,
                    ))
        return out
