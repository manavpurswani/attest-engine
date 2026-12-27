"""Bring-your-own price CSVs: refused until a private feed names the source and its terms."""

from datetime import timedelta

import pytest

from attest.collectors.csvprices import import_prices_csv
from attest.core import AttestError
from attest.registry import load_registry

PRIVATE = """
feeds:
  my_prices:
    name: Prices I exported from my own broker statements (example)
    role: base
    measures: Daily close per ticker.
    operator: the owner
    endpoint: file
    terms:
      status: open
      summary: Owner's own records; personal use.
      checked: 2026-12-27
    history: recoverable
    latency: n/a
    rate_limit: n/a
    coverage: a few tickers
    biases: survivorship
    crowding: n/a
    linked_trade_types: [all]
    evaluation: {verdict: not_evaluated, reason: test}
"""

CSV = """date,ticker,close,volume
2026-12-22,SYN-A01,10.5,1000
2026-12-23,SYN-A01,10.7,
2026-12-23,SYN-A01,10.9,5
2026-13-01,SYN-A01,1,1
2026-12-23,SYN-B02,-3,1
"""


@pytest.fixture
def private_registry(tmp_path):
    p = tmp_path / "feeds.yaml"
    p.write_text(PRIVATE)
    return load_registry(p)


def test_public_template_is_refused(store, registry, tmp_path):
    f = tmp_path / "p.csv"
    f.write_text(CSV)
    rep = import_prices_csv(store, registry, "user_prices_csv", f, adjusted=True)
    assert rep.status == "blocked" and "unverified" in rep.rejected[0]
    assert store.query(as_of=store.clock.now() + timedelta(days=1)) == []


def test_private_feed_imports_and_reports_bad_rows(store, private_registry, tmp_path):
    f = tmp_path / "p.csv"
    f.write_text(CSV)
    rep = import_prices_csv(store, private_registry, "my_prices", f, adjusted=True)
    assert rep.status == "partial" and rep.rows == 5 and rep.written == 2
    assert len(rep.rejected) == 3 and any("duplicate" in r for r in rep.rejected)
    recs = store.query(as_of=store.clock.now() + timedelta(seconds=1), feed_id="my_prices")
    assert {r.payload["date"] for r in recs} == {"2026-12-22", "2026-12-23"}
    assert all("adjusted_prices" in r.quality_flags and "availability_assumed" in
               r.quality_flags for r in recs)
    assert store.read_raw(recs[0].lineage["raw_ids"][0]) == CSV.encode()


def test_missing_columns_fail(store, private_registry, tmp_path):
    f = tmp_path / "p.csv"
    f.write_text("day,symbol,px\n2026-12-22,X,1\n")
    rep = import_prices_csv(store, private_registry, "my_prices", f, adjusted=False)
    assert rep.status == "failed" and "missing columns" in rep.rejected[0]


def test_private_entry_cannot_override_a_public_feed(tmp_path):
    p = tmp_path / "feeds.yaml"
    p.write_text(PRIVATE.replace("my_prices", "massive_prices"))
    with pytest.raises(AttestError, match="may not override"):
        load_registry(p)
