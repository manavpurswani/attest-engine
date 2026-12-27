# Collecting

Collectors run by hand: `uv run attest collect <name>`. Nothing in this repository
schedules collection, and CI never collects. If you schedule runs in a private
deployment, do it there, with your own scheduler, and keep the data directory out of
git.

Every run, in order:

1. passes the feed registry's terms gate, or stops before any request;
2. stops if the feed's terms were not re-read within 90 days;
3. stops with a plain message if the feed needs a key and `.env` does not have it;
4. stores each response exactly as received before parsing it;
5. writes a run record (ok, partial, failed or blocked) and a gap for any window it
   could not complete. A 429 ends the run; nothing retries in a loop.

| Collector | Key in `.env` | Notes |
| --- | --- | --- |
| `usgs_earthquakes` | none | 7-day windows, magnitude 4.5 and up by default |
| `nasa_firms` | `FIRMS_MAP_KEY` | at most 5 days a request; a quiet day is stored as an empty-window marker |
| `adsblol_aircraft` | none | snapshots around configured airports; aircraft flagged private (PIA, LADD) and TIS-B tracks are dropped |
| `dma_ais` | none | one daily file (about 600 MB) per day; tankers in three Danish zones by default |
| `sec_companyfacts`, `sec_submissions` | `SEC_USER_AGENT` | the SEC asks for a declared name and email in the User-Agent |
| `massive_prices`, `massive_corporate_actions` | `MASSIVE_API_KEY` | restricted: only after the owner logs a feed exception for a private book; 5 requests a minute |

Collector options (airports, zones, tickers, bounding boxes) default to
`src/attest/defaults/collectors.yaml`. Copy it to `data/private/collectors.yaml` to
change them.

## Backfills

`--backfill` loads history. Those records are stamped with the time you downloaded
them and also carry an assumed availability time and the `availability_assumed`
flag. Ledger labels never read them; a backtest that does must say so.

## Your own prices

The registry's `user_prices_csv` entry is a template and is refused, because the
engine cannot know a file's terms. Add a private entry to `data/private/feeds.yaml`
naming the real source:

```yaml
feeds:
  my_prices:
    name: Daily closes I exported from <source>
    role: base
    measures: Daily close per ticker.
    operator: <who publishes it>
    endpoint: file
    terms:
      status: open            # or restricted, with an exception, if that is what the terms say
      summary: <what the terms allow, in a sentence>
      checked: 2026-12-27
    history: recoverable
    latency: n/a
    rate_limit: n/a
    coverage: <which tickers and dates>
    biases: <for example, survivorship if delisted companies are missing>
    crowding: n/a
    linked_trade_types: [all]
    evaluation: {verdict: not_evaluated, reason: not used yet}
```

Then `uv run attest import-prices prices.csv --feed my_prices --adjusted` (or
`--unadjusted`). Columns: `date,ticker,close[,volume]`. Bad rows are reported,
never guessed. Split-adjusted files are flagged `adjusted_prices`: adjusted history
changes after every split, which is a quiet form of look-ahead.
