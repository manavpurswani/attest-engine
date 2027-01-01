"""Company names for tickers, read from the store as of a given time.

Names come from the SEC's ticker map (``sec_company_tickers``, collected with
``attest collect sec_company_tickers``) and, failing that, from a company's EDGAR
submissions profile (``sec_submissions``). They are labels for people reading reports;
nothing scores or ranks on them. A ticker the store has no name for gets none: names
are never guessed.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime

from attest.store import EvidenceStore

SOURCES = ("sec_company_tickers", "sec_submissions")


def company_names(store: EvidenceStore, tickers: Iterable[str], *,
                  as_of: datetime) -> dict[str, str]:
    """Ticker to company name, for the tickers the store can name as of ``as_of``."""
    wanted = {t.upper() for t in tickers}
    out: dict[str, str] = {}
    for feed in SOURCES:
        missing = wanted - set(out)
        if not missing:
            break
        for t in sorted(missing):
            recs = store.query(as_of=as_of, feed_id=feed, entity_id=t)
            names = [r for r in recs if r.payload.get("name")]
            if names:
                out[t] = str(max(names, key=lambda r: r.ingestion_time).payload["name"])
    return out


def label(ticker: str, names: dict[str, str]) -> str:
    """``TICKER (Company name)``, or just the ticker when no name is known."""
    name = names.get(ticker.upper())
    return f"{ticker} ({name})" if name else ticker
