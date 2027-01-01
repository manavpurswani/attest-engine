"""SEC EDGAR company submissions (SIC codes) and XBRL company facts (public; see registry).

SEC fair access asks every program to declare a User-Agent with contact details.
That value comes from SEC_USER_AGENT in .env and is sent as a header only; it is
never stored, because it contains the owner's contact email.

Every XBRL fact carries the date it was filed. A backfill uses that date (plus an
assumed lag, see FILING_LAG) as its assumed availability,
so a backtest never sees a figure before the market could have.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta

from attest.collectors.base import Collector, CollectorError, Fetched
from attest.store import NewRecord

TICKERS = "https://www.sec.gov/files/company_tickers.json"
SUBMISSIONS = "https://data.sec.gov/submissions/CIK{cik:010d}.json"
FACTS = "https://data.sec.gov/api/xbrl/companyfacts/CIK{cik:010d}.json"

#: The facts the base layer uses. Each is (taxonomy, concept, unit).
CONCEPTS = (
    ("us-gaap", "NetIncomeLoss", "USD"),
    ("us-gaap", "Revenues", "USD"),
    ("us-gaap", "RevenueFromContractWithCustomerExcludingAssessedTax", "USD"),
    ("us-gaap", "StockholdersEquity", "USD"),
    ("us-gaap", "Assets", "USD"),
    ("us-gaap", "EarningsPerShareDiluted", "USD/shares"),
    ("dei", "EntityCommonStockSharesOutstanding", "shares"),
)
#: Assumption, not verified: a filing is public by noon UTC the day after its filed
#: date (EDGAR accepts filings into the evening, US Eastern time).
FILING_LAG = timedelta(hours=36)


def _filed_available(filed: str) -> datetime:
    d = date.fromisoformat(filed)
    return datetime(d.year, d.month, d.day, tzinfo=UTC) + FILING_LAG


class _SECBase(Collector):
    needs_key = True  # the "key" is the User-Agent declaration
    min_interval = 0.15

    def _headers(self) -> dict[str, str]:
        return {"User-Agent": self.key or ""}

    def ciks(self) -> dict[str, int]:
        tickers = [t.upper() for t in self.options.get("tickers") or []]
        if not tickers:
            raise CollectorError("give --ticker at least once")
        resp = self.get(TICKERS, headers=self._headers())
        if resp.status_code != 200:
            raise CollectorError(f"SEC ticker map returned HTTP {resp.status_code}")
        table = {v["ticker"].upper(): int(v["cik_str"]) for v in json.loads(resp.content).values()}
        missing = [t for t in tickers if t not in table]
        if missing:
            raise CollectorError(f"SEC has no CIK for {', '.join(missing)}")
        return {t: table[t] for t in tickers}


class SECSubmissions(_SECBase):
    feed_id = "sec_submissions"
    parser = "sec_submissions@1"
    source = "https://data.sec.gov/submissions"

    def fetch(self, start: datetime | None, end: datetime | None) -> Iterator[Fetched]:
        for ticker, cik in self.ciks().items():
            url = SUBMISSIONS.format(cik=cik)
            resp = self.get(url, headers=self._headers())
            yield Fetched(endpoint=url, params={"ticker": ticker}, body=resp.content,
                          http_status=resp.status_code,
                          content_type=resp.headers.get("content-type"),
                          context={"ticker": ticker, "cik": cik})

    def parse(self, fetched: Fetched, *, backfill: bool) -> list[NewRecord]:
        d = json.loads(fetched.body)
        ticker, cik = fetched.context["ticker"], fetched.context["cik"]
        return [NewRecord(
            record_key=f"{cik}:profile", event_time=datetime.now(UTC),
            payload={"cik": cik, "ticker": ticker, "name": d.get("name"), "sic": d.get("sic"),
                     "sic_description": d.get("sicDescription"),
                     "tickers": d.get("tickers"), "exchanges": d.get("exchanges"),
                     "fiscal_year_end": d.get("fiscalYearEnd")},
            entity_type="company", entity_id=ticker,
            quality_flags=["current_value_not_history"],
        )]


class SECCompanyTickers(_SECBase):
    """The SEC's current ticker, CIK and company-name map, stored so names show offline.

    One request fetches the whole file (about 10,000 companies). Each ticker becomes a
    record keyed by the ticker; a later run writes a new version only when the name or
    CIK changed, so the store keeps a dated history of the map from the first run on.
    The SEC updates the file periodically and does not guarantee its accuracy or scope.
    """

    feed_id = "sec_company_tickers"
    parser = "sec_company_tickers@1"
    source = TICKERS

    def fetch(self, start: datetime | None, end: datetime | None) -> Iterator[Fetched]:
        resp = self.get(TICKERS, headers=self._headers())
        yield Fetched(endpoint=TICKERS, params={}, body=resp.content,
                      http_status=resp.status_code,
                      content_type=resp.headers.get("content-type"))

    def parse(self, fetched: Fetched, *, backfill: bool) -> list[NewRecord]:
        now = datetime.now(UTC)
        out: dict[str, NewRecord] = {}
        for v in json.loads(fetched.body).values():
            ticker = str(v.get("ticker") or "").upper().strip()
            name = str(v.get("title") or "").strip()
            if not ticker or not name or ticker in out:  # the file lists a company's main
                continue                                 # ticker first; keep that one
            out[ticker] = NewRecord(
                record_key=ticker, event_time=now, entity_type="ticker", entity_id=ticker,
                payload={"ticker": ticker, "cik": int(v["cik_str"]), "name": name},
                quality_flags=["current_value_not_history"])
        return list(out.values())


class SECCompanyFacts(_SECBase):
    feed_id = "sec_companyfacts"
    parser = "sec_companyfacts@1"
    source = "https://data.sec.gov/api/xbrl/companyfacts"

    def fetch(self, start: datetime | None, end: datetime | None) -> Iterator[Fetched]:
        for ticker, cik in self.ciks().items():
            url = FACTS.format(cik=cik)
            resp = self.get(url, headers=self._headers())
            yield Fetched(endpoint=url, params={"ticker": ticker}, body=resp.content,
                          http_status=resp.status_code,
                          content_type=resp.headers.get("content-type"),
                          context={"ticker": ticker, "cik": cik})

    def parse(self, fetched: Fetched, *, backfill: bool) -> list[NewRecord]:
        d = json.loads(fetched.body)
        ticker, cik = fetched.context["ticker"], fetched.context["cik"]
        out = []
        facts = d.get("facts", {})
        for tax, concept, unit in CONCEPTS:
            for f in facts.get(tax, {}).get(concept, {}).get("units", {}).get(unit, []):
                end = f.get("end")
                filed = f.get("filed")
                if not end or not filed:
                    continue
                e = date.fromisoformat(end)
                out.append(NewRecord(
                    record_key=f"{cik}:{concept}:{unit}:{f.get('start', '')}:{end}:{f.get('accn')}",
                    event_time=datetime(e.year, e.month, e.day, tzinfo=UTC),
                    payload={"concept": concept, "unit": unit, "value": f.get("val"),
                             "start": f.get("start"), "end": end, "filed": filed,
                             "form": f.get("form"), "fy": f.get("fy"), "fp": f.get("fp"),
                             "accn": f.get("accn"), "frame": f.get("frame")},
                    entity_type="company", entity_id=ticker,
                    available_time_assumed=_filed_available(filed) if backfill else None,
                ))
        return out
