# attest-engine

[![ci](https://github.com/manavpurswani/attest-engine/actions/workflows/ci.yml/badge.svg)](https://github.com/manavpurswani/attest-engine/actions/workflows/ci.yml)

A research engine that asks one narrow question: **does alternative data (aircraft,
vessels, fires, earthquakes, camera counts) tell you anything about a trade idea that
plain, well-known methods did not already tell you?**

It answers that question the slow, honest way. Ordinary methods produce the trade
ideas. Alternative data is only allowed to label an idea that already exists as
*confirmed*, *neutral* or *contradicted*, using a rule written down and hashed before
any outcome is known. Every idea, label, paper trade and outcome goes into an
append-only, hash-chained ledger. Then the engine compares confirmed ideas with
neutral ones and reports positive, negative or inconclusive. "The overlay added
nothing" is a valid, finished result.

> Research output, not investment advice. Paper trading only. There is no brokerage
> code, no order routing and no live-trading integration in this repository.

## What it refuses to do

- **Originate a trade from alternative data.** An idea needs base-layer inputs
  (prices, filings); the ledger rejects an idea built on alternative data alone.
- **Look ahead.** Every record has an `event_time` and an `ingestion_time` (UTC).
  Labels may only read records ingested before the decision time.
- **Rewrite history.** Raw responses are stored before parsing and never changed.
  Fixes are new versions that name the rule that made them. The ledger rejects
  updates and deletes, and each entry's hash covers the one before it.
- **Label after the fact.** A label written at or after the first price it would be
  judged on is rejected. At most two checks per trade type; a third needs a new
  registration epoch that resets the evidence.
- **Collect what it may not.** Every feed has a registry entry with its terms, the
  date they were read and the pages they came from. Unknown, conflicting or blocked
  terms mean the collector refuses before sending a single request, and terms not
  re-read within 90 days stop collection too.
- **Call silence "no activity".** A feed that went quiet, or a recorded gap, gives
  *not evaluated*, never *neutral*.

## Try it in five minutes

Needs Python 3.11 or 3.12 and [uv](https://docs.astral.sh/uv/).

```sh
uv sync
uv run attest demo --dir data/demo            # invented data, no planted effect
uv run attest demo --dir data/demo-effect --effect 0.004
open data/demo/reports/demo/*-evaluation.html
```

The demo builds a synthetic world (40 invented tickers, `SYN-A01` to `SYN-D10`) on a
simulated clock and runs the whole method: base ideas from momentum, low volatility
and earnings yield; four pre-registered overlay rules; labels; paper trades with
costs; kill rules; and the evaluation. It exists to check that the method gives the
right answer when the answer is known. With no planted effect the overlay comes out
inconclusive and the pre-registered judgment, written after 200 paper trades, calls it
not useful. With a planted effect of 0.004 it comes out positive (adjusted p about
0.003). In both runs the next 100 paper trades stay sealed as a holdout until the last
one closes, and then they are opened once. In the demo the holdout has the same sign
as the judged sample but is too small for a verdict on its own, and the report says
so. Each run takes about two minutes.

![The demo's evaluation report: the trust checks come first](docs/img/evaluation-report.png)

## How a real book works

A book is a private paper portfolio with its own mandate, rules, go-live criteria and
ledger chain. Its files live in the gitignored data directory:

```
data/private/books/<book_id>/mandate.yaml   limits, allowed feeds, evaluation plan, kill rules, universe
data/private/books/<book_id>/golive.yaml    go-live criteria, written once before trading
data/private/books/<book_id>/rules/*.yaml   overlay rules (feed, entity link, window, baseline, threshold)
```

A commented example of all three, checked by the test suite, is in
[docs/examples/book](docs/examples/book).

```sh
uv run attest init
uv run attest book create mybook          # hashes the mandate into the ledger
uv run attest book golive mybook          # write-once; dates are refused as criteria
uv run attest book rule mybook data/private/books/mybook/rules/air.yaml --private
uv run attest collect usgs_earthquakes    # by hand; nothing in this repo schedules collection
uv run attest decide mybook               # kill rules, then ideas, labels, decisions
uv run attest settle mybook               # outcomes once prices exist
uv run attest report mybook --kind weekly
uv run attest ledger verify
```

`--private` puts only the rule's hash in the ledger, so pre-registration can be proved
later by publishing the hash and its date without publishing the rule.

## The parts

| Module | What it does |
| --- | --- |
| `store.py` | Evidence store: immutable raw blobs addressed by hash, versioned records with both timestamps, gaps, collector runs, frozen snapshots. SQLite with triggers that reject updates and deletes. |
| `ledger.py` | One hash chain per book. Enforces the rules above at write time, not in review. |
| `registry/feeds.yaml` | Every feed: terms, sources, history, latency, coverage, biases, evaluation verdict. |
| `collectors/` | USGS earthquakes, NASA FIRMS fires, adsb.lol aircraft, Danish Maritime Authority AIS, SEC filings, and one personal-use price source. |
| `base.py` | Point-in-time factor scores and ranking. No machine learning on feeds whose licence forbids it. |
| `overlay.py` | Own-history z-score checks over 7-day-multiple windows. |
| `paper.py` | Decisions, simulated fills, costs (commission, spread, slippage, impact, borrow), outcomes for every idea, traded or not. |
| `evaluate.py` | Cluster bootstrap by decision date, permutation within dates, Holm correction for every rule tried, stability by half and by market regime. |
| `monitor.py` | Kill rules: silent collector, rule below its floor, terms change, drawdown, data-quality incidents, overlay not useful. |
| `report.py` | Evaluation and weekly reports. The trust verdict comes before any return. |
| `mcp_server.py` | Read-only research assistant tools over MCP, with citations. |

## Data and licences

Collected data, ledgers, live rules and keys stay in `data/` and `.env`, both
gitignored. This repository holds the engine, the method and the tests. The feed
registry records what each source's terms allow, checked on 2026-12-26; where terms
were unclear the feed is marked and not collected. See
[`src/attest/registry/feeds.yaml`](src/attest/registry/feeds.yaml) and
[`docs/LICENSES.md`](docs/LICENSES.md).

The engine is licensed under Apache-2.0. Data you collect with it is governed by each
source's own terms, not by this licence.

## Status

Built: everything in the table above, with tests for each invariant (point-in-time
reads, chain integrity, labels after outcomes, alternative-data-only ideas, the terms
gate, every kill rule against a simulated failure). Not yet shown: any result on real
data. That needs months of forward collection and paper trading, and the honest
expectation for a small system on free data is a documented method, not an edge.

See [`docs/VISION.md`](docs/VISION.md) for the full specification and
[`docs/METHOD.md`](docs/METHOD.md) for the statistics,
[`docs/COLLECTING.md`](docs/COLLECTING.md) for running collectors and loading your own
prices, and [`CONTRIBUTING.md`](CONTRIBUTING.md) to work on it.
