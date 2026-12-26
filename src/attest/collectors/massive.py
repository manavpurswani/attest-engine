"""Daily bars, splits and dividends from Massive Stocks Basic (restricted; see registry).

Terms in force (read 2026-12-26): personal research use only, stored locally, never
shared; no fitting a machine-learning model on the data; no AI tool may use it for
its own purposes; delete within 30 days of the license ending. The registry marks
the feed ``restricted`` with those constraints, so this collector runs only after a
private book logs the owner's exception, and the research assistant never serves it.

Prices are stored **unadjusted**. Split-adjusted series change after every new
split, which would leak later knowledge into earlier dates. Returns are computed
from unadjusted closes plus the split and dividend events known at the time.

The key is sent in an Authorization header, never in a URL, so it cannot reach the
raw layer's endpoint field.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

from attest.collectors.base import Collector, Fetched
from attest.store import NewRecord

API = "https://api.massive.com"
NY = ZoneInfo("America/New_York")
#: Stocks Basic allows 5 requests a minute.
INTERVAL = 13.0


def served_at(d: date) -> datetime:
    """Massive serves a trading day's bars on Stocks Basic from 8:15 PM ET (documented)."""
    return datetime(d.year, d.month, d.day, 20, 15, tzinfo=NY).astimezone(UTC)


class _MassiveBase(Collector):
    needs_key = True
    min_interval = INTERVAL

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.key}"}


class MassiveDailyBars(_MassiveBase):
    feed_id = "massive_prices"
    parser = "massive_grouped_daily@1"
    source = API + "/v2/aggs/grouped/locale/us/market/stocks"

    def fetch(self, start: datetime | None, end: datetime | None) -> Iterator[Fetched]:
        today_ny = datetime.now(NY)
        # Basic serves a day from 8:15 PM ET; before that, the newest day is yesterday.
        served = today_ny.hour > 20 or (today_ny.hour == 20 and today_ny.minute >= 16)
        last = today_ny.date() if served else today_ny.date() - timedelta(days=1)
        end_d = min((end.date() if end else last + timedelta(days=1)), last + timedelta(days=1))
        d = start.date() if start else last
        while d < end_d:
            if d.weekday() < 5:  # weekends have no session; holidays return zero results
                url = f"{self.source}/{d.isoformat()}"
                params = {"adjusted": "false"}
                resp = self.get(url, params=params, headers=self._headers())
                ws = datetime(d.year, d.month, d.day, tzinfo=UTC)
                yield Fetched(endpoint=url, params=params, body=resp.content,
                              http_status=resp.status_code,
                              content_type=resp.headers.get("content-type"),
                              window_start=ws, window_end=ws + timedelta(days=1),
                              context={"day": d})
            d += timedelta(days=1)

    def parse(self, fetched: Fetched, *, backfill: bool) -> list[NewRecord]:
        doc = json.loads(fetched.body)
        d: date = fetched.context["day"]
        avail = served_at(d) if backfill else None
        out = []
        for r in doc.get("results") or []:
            if r.get("otc"):
                continue
            t = datetime.fromtimestamp(r["t"] / 1000, tz=UTC)
            flags = []
            if not r.get("v"):
                flags.append("zero_volume")
            out.append(NewRecord(
                record_key=f"{r['T']}:{d.isoformat()}", event_time=t,
                payload={"ticker": r["T"], "date": d.isoformat(), "o": r.get("o"),
                         "h": r.get("h"), "l": r.get("l"), "c": r.get("c"), "v": r.get("v"),
                         "vw": r.get("vw"), "n": r.get("n"), "adjusted": False},
                entity_type="ticker", entity_id=r["T"], quality_flags=flags,
                available_time_assumed=avail,
            ))
        return out


class MassiveCorporateActions(_MassiveBase):
    """Splits and dividends; same feed and terms as the bars."""

    feed_id = "massive_prices"
    parser = "massive_corporate_actions@1"
    source = API + "/stocks/v1"

    def fetch(self, start: datetime | None, end: datetime | None) -> Iterator[Fetched]:
        start_d = (start or datetime.now(UTC) - timedelta(days=30)).date()
        end_d = (end or datetime.now(UTC)).date()
        for kind, field in (("splits", "execution_date"), ("dividends", "ex_dividend_date")):
            url = f"{self.source}/{kind}"
            params: dict[str, str] | None = {f"{field}.gte": start_d.isoformat(),
                                             f"{field}.lt": end_d.isoformat(), "limit": "5000"}
            while url:
                resp = self.get(url, params=params, headers=self._headers())
                shown = url.split("?")[0]
                yield Fetched(endpoint=shown, params=params or {"page": "next"},
                              body=resp.content, http_status=resp.status_code,
                              content_type=resp.headers.get("content-type"),
                              context={"kind": kind})
                if resp.status_code != 200:
                    break
                nxt = json.loads(resp.content).get("next_url")
                url, params = (nxt, None) if nxt else ("", None)

    def parse(self, fetched: Fetched, *, backfill: bool) -> list[NewRecord]:
        doc = json.loads(fetched.body)
        kind = fetched.context["kind"]
        out = []
        for r in doc.get("results") or []:
            if kind == "splits":
                d = date.fromisoformat(r["execution_date"])
                known = datetime(d.year, d.month, d.day, 9, 30, tzinfo=NY).astimezone(UTC)
            else:
                decl = r.get("declaration_date") or r["ex_dividend_date"]
                d = date.fromisoformat(r["ex_dividend_date"])
                dd = date.fromisoformat(decl)
                known = datetime(dd.year, dd.month, dd.day, 20, 0, tzinfo=NY).astimezone(UTC)
            out.append(NewRecord(
                record_key=f"{kind}:{r['id']}",
                event_time=datetime(d.year, d.month, d.day, tzinfo=NY).astimezone(UTC),
                payload={"kind": kind} | {k: v for k, v in r.items() if k != "id"},
                entity_type="ticker", entity_id=r["ticker"],
                available_time_assumed=known if backfill else None,
            ))
        return out
