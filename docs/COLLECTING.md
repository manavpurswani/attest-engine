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
   could not complete. A dropped connection is retried three times, with a growing
   wait; a 429 or any other HTTP error ends the run at once.

| Collector | Key in `.env` | Notes |
| --- | --- | --- |
| `usgs_earthquakes` | none | 7-day windows, magnitude 4.5 and up by default |
| `nasa_firms` | `FIRMS_MAP_KEY` | at most 5 days a request; a quiet day is stored as an empty-window marker |
| `adsblol_aircraft` | none | snapshots around configured airports; aircraft flagged private (PIA, LADD) and TIS-B tracks are dropped |
| `dma_ais` | none | one daily file (about 600 MB) per day; tankers in three Danish zones by default |
| `sec_companyfacts`, `sec_submissions` | `SEC_USER_AGENT` | the SEC asks for a declared name and email in the User-Agent |
| `sec_company_tickers` | `SEC_USER_AGENT` | the SEC's ticker and company-name map, one request; reports and `decide` show the names |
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

## Camera counts from the perception lab

Scenemeter (the lab was called `parallax-lab` before) writes evidence exports
(`parallax.evidence-export` 2.x; 1.x files are still read, each with its own
version's rules). Load one with

```sh
uv run attest import-scenemeter path/to/export.json
```

The old command name, `attest import-parallax`, still works and says it was renamed.

The importer refuses the file, listing every reason, unless the format and major
version are right, all four lab gates passed, the clip's own terms say yes to analysis
and to storing derived counts (with an origin, an owner and a check date at most 90
days old), every series is validated, buckets are contiguous with
`low <= value <= high`, and the file holds no image data. Bucket times must be real
times: an export with only clip offsets is refused, so enter the recording time in
the lab first. A synthetic export is checked end to end and reported as a pipeline
test; nothing from it is stored.

Version 2 adds zone occupancy (the time-weighted mean number of objects in a zone per
bucket, with its measured error) and says where the recording's start came from. A
start typed by a person or confirmed from the file's metadata is accepted as is. A
start taken from the file's modified time is the weakest source, because copying a
file changes it: it is accepted, shown as a warning and flagged
`start_from_file_modified_time` on every record. Any field named like `dwell` is
refused; dwell stays in the lab.

Occupancy is a mean, so it is stored as a mean, and a `sum_payload` rule adds its
object-seconds (value times bucket length) instead.

Accepted counts keep their `low` and `high`. Gap buckets are stored and recorded as
gaps, and `condition_mismatch` becomes a quality flag. The feed is quarantined on
intake: rules that read it label `not_evaluated` in a book until a written review
releases it:

```sh
uv run attest book lift <book_id> release_feed --feed scenemeter_camera_counts \
  --review "Read the clip terms and checked the counts against the video."
```

The engine never sends anything back to the lab.
