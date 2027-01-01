# Research engine: what the finished product does

Describes the finished product, not build steps. Facts about third-party projects were checked against their repository pages in December 2026; items marked (unverified) were not.

## 1. Vision
Three parts: a **base-idea layer** (Jansen's ML4T methods, SEC filings, OpenBB fundamentals), an **evidence store** (collectors for flights, ships, fires, news and camera counts, with timestamps and lineage) and a **confirmation overlay** (labels each idea confirmed, neutral or contradicted using pre-registered checks). Alternative data never creates a trade; it raises or lowers confidence in one that already stands. The engine proves the overlay is worth having by comparing outcomes across the three labels on the same base ideas. All trading is paper and logged.

## 2. Principles and refusals
- Alt data confirms, never originates. Pre-register rules. Point-in-time always. Raw data immutable. Negative results are results. Paper only until written criteria are met. Provenance for everything including models and parameters.
- Refuse: signals from a single dataset that "prove" a hypothesis; backtest numbers without costs; scraping that breaks a site's terms; data that may be material non-public information; publishing trade ideas as advice.

## 3. Base-idea layer
Output: ranked ideas, each with score, top contributing factors, as-of date for every input, model version. The layer also publishes its own paper track record next to a simple benchmark so the overlay is judged against it.
- Inputs: prices, volumes, corporate actions (adjusted, point-in-time); fundamentals stored with the date each figure became public; SEC EDGAR filings and text including insider transactions; analyst estimate revisions where available; OpenBB Open Data Platform as the access layer.
- Methods (from the book's families): factor signals (value, quality, momentum, low volatility); linear and regularised regression as baseline; gradient-boosted trees and other ML rankers; text features from filings; walk-forward training only.
- If base ideas do not beat a simple benchmark after costs, say so first; do not evaluate the overlay on top of a base layer with no edge.

## 4. Evidence store
Three layers: **raw** (every response exactly as received, immutable, with arrival time), **clean** (parsed into a standard shape; fixes are new versions naming the rule), **feature** (computed signals, each tied to the code version, e.g. aircraft movements per airport per day, tankers waiting off a port).

Every record carries:
| Field | Meaning |
| --- | --- |
| event_time | When it happened in the world (UTC) |
| ingestion_time | When the engine learned of it (UTC) |
| source | Feed and exact endpoint |
| entity | Aircraft, vessel, place, company or region |
| quality_flags | Gaps, duplicates, suspect values, partial coverage |
| lineage | Raw records and code version it came from |
| terms | Usage rules of the source |

Entity resolution over time: aircraft to operating company, vessel to owner and cargo type, airport to airlines, port to commodities. Each link has a source and confidence, and the history of changes is kept. Queries by entity, place, feed and time window return records with their quality flags.

## 5. Feed registry and evaluation
A feed enters only after a registry entry and an evaluation. Entry fields: what it measures; source and operator (primary or resold); terms (storage, derived products, commercial use); history (recoverable or forward-only); latency; coverage and blind spots; known biases (receiver gaps, spoofing, weather, seasonality); crowding; linked trade types. Checklist follows timeliness and latency, lineage, originality, completeness.

Evaluation before use as a check: (1) does it measure something real (compare to official statistics where they exist); (2) is it stable over time; (3) does it relate to the claimed outcome (information coefficient, event studies, incremental value over base layer, with point-in-time handling); (4) does it survive real latency and costs; (5) is the sample large enough. A failing feed stays in the registry as "not useful" with the reason. A feed with no recoverable history is "forward-only": collect and study it, but it cannot support a claim until enough forward data exists. Feeds are re-evaluated on a schedule because signals decay.

## 6. Collectors
Small programs that fetch a feed on a schedule, store the raw response first, then parse, and report their own health (start, end, record count, errors) so silence can be told from absence of events. They respect rate limits and terms and stop themselves if a terms check fails. A gap is written into the store as a gap.

| Collector | Source | Stores | Likely trade links |
| --- | --- | --- | --- |
| Aircraft | Public ADS-B (OpenSky, adsb.lol) | position, altitude, identity, time | airlines, travel, corporate jets for M&A |
| Vessels | AIS via AISStream and similar | position, speed, identity and type, destination | oil and gas, shipping, commodities |
| Fires | NASA FIRMS, WFIGS | detections with time and place | agriculture, forestry, utilities, insurance |
| Earthquakes | USGS | events with magnitude | insurance, semiconductor supply chains |
| Weather, air quality | public weather services, OpenAQ | observations, forecasts | energy demand, agriculture, retail |
| News events | GDELT and similar | event records with place and theme | event risk, sector sentiment |
| Satellites | CelesTrak | orbital data | curiosity only |
| Camera counts | perception lab | counts per zone with error estimates | local retail and traffic proxies |

Limits: most of these feeds are forward-only; parking-lot analysis from satellite imagery needs paid commercial imagery and is out of scope. The `bilawalsidhu/gods-eye-view` project (MIT, aggregates many of these feeds, has an MCP server) can be an optional visual explorer; whether its feeds have usable history is unverified, and this engine's collectors remain the source of record.

## 7. Confirmation overlay
1. **Trade type** classifies each idea (energy producer, airline, agricultural exporter, M&A situation, etc.).
2. **Rule lookup**: the registry holds one or two pre-registered checks per trade type (feed, entity link, window, baseline, threshold), timestamped before any outcome.
3. **Measurement**: reads only records with ingestion time before decision time; compares to the entity's own history, adjusted for season and day of week.
4. **Label**: confirmed (supports the direction beyond the threshold), contradicted (opposes beyond the threshold), neutral, or not evaluated (data missing or flagged; never a guess).
5. **Record**: label, numbers and rule version written to the ledger, immutable.

Example rules to test, not assume: energy producer with positive score and tanker arrivals at the export port over 30 days versus prior years; airline idea and flight frequency on main routes versus its recent history; M&A situation and corporate-aircraft movements between the parties (rare, noisy); agricultural idea and fire/weather anomalies in the growing region.

Guards: at most two checks per trade type (more requires a new registration and resets the evidence); count every rule tried and report corrected significance; labels are never recomputed (a changed rule starts a new record); contradicted ideas are tracked as carefully as confirmed ones.

## 8. Evaluation methodology
Question: does the overlay add value beyond the base layer, after costs, out of sample?
- Measures: information coefficient and its stability; event studies against a matched control; horizon decay (choose horizon before testing); **incremental value** (on the same base ideas compare confirmed, neutral and contradicted groups; the overlay is useful only if confirmed beats neutral and contradicted lags, by more than chance).
- Design: walk-forward only; rules, horizons and thresholds fixed before the test period; an untouched holdout opened once and logged; report uncertainty (intervals, bootstrap, sample sizes); log number of rules tried and correct for multiple testing; results must hold across subperiods and at least two regimes or be reported as fragile.
- All outcomes are finished outcomes: works for some trade types, adds nothing, vanishes out of sample, helps mainly by avoiding bad trades. Report which happened. Monitor rolling decay per rule and retire rules below a preset level.

## 9. Backtesting honesty and costs
| Trap | Defence |
| --- | --- |
| Look-ahead bias | event_time and ingestion_time on every record; tests read only records ingested before the decision |
| Survivorship bias | universe includes delisted and merged companies, point-in-time membership |
| Overfitting | walk-forward, untouched holdout, limited rule count |
| Multiple testing | tries are logged, significance corrected |
| Ignoring costs | model commission, spread, impact growing with size over volume, borrow cost for shorts, delay |
| Peeking at the holdout | opens once, logged |
| Regime dependence | split results by period and volatility regime |
| Unrealistic fills | next available price plus slippage model |

Frictions in the owner's country (currency controls, taxes, brokerage access) are not modelled until researched; reports say so. Every backtest report opens with its trustworthiness verdict (what was tested, alternatives tried, sample size, remaining biases) before any performance number.

## 10. Paper-trading ledger
Append-only, hash-chained, multiple **books**. Each entry: idea ID and base score; evidence snapshot ID (frozen copy of records the checks used); rule IDs and versions; label (written before outcome); decision (entered, skipped or deferred, with reason; skipped ideas are logged too); entry details (simulated fill, size, costs, model); exit details; outcome (return, benchmark return, holding period); later review notes as new linked entries. The ledger rejects a label timestamped after the price it would be judged on. Exports to a plain file so anyone with the file and code can recompute every statistic.

**Books and mandates.** Each book has a mandate file (limits on position size, sector exposure, drawdown, holding period; allowed feeds and rules; who may change them). Changes are logged with date and cannot be backdated. Go-live criteria are set per book, written and dated before its paper trading starts. A firm-level view combines exposure across books. A rule that fails in one book is not carried into another without being registered and tested again. Pre-registration can be proved by publishing only a hash of each rule with its date.

## 11. Research assistant over the evidence
A language-model assistant answers only from stored records and cites record IDs for every claim; it says when the store has no answer, separates records from inference, declines trade instructions and price predictions, cannot change the store, registry, rules or ledger (it may draft a journal entry for approval), and ends answers with the sample size and quality flags used. An MCP interface exposes the store's read functions so Claude Code or another agent can query evidence with the same citations (separate component, own access rules).

## 12. Monitoring, reporting and kill rules
Daily: collector health, data drift (e.g. receiver outage that looks like a traffic drop), label counts and why, storage use. Weekly report (dated record): new ideas, labels and paper trades including skipped; performance by label with sample sizes, uncertainty and benchmark; silent or degraded feeds; rules near retirement; "what would change my mind". Monthly: re-run incremental-value test, re-evaluate feeds, check decay, cost line.

| Trigger | Action |
| --- | --- |
| Collector silent beyond a set time | Pause dependent labels; mark ideas "not evaluated" |
| Rule's rolling performance below retirement threshold | Retire rule and log why |
| Feed terms change or terms check fails | Stop collecting and quarantine its data |
| Paper drawdown past the limit | Pause new paper trades until a written review |
| Data-quality incidents above a set count | Freeze the overlay and report |
| After a stated number of paper trades, confirmed ideas do not beat neutral after costs | Report the overlay as not useful |

"It did not work" must be a normal, documented, final answer.

## 13. Governance and legal posture
Research, not advice; no publishing of ideas as recommendations; no managing others' money without legal advice first. Material non-public information is the main legal risk of alternative data (the SEC has brought an enforcement action over it: a $10 million settlement with App Annie); keep to public broadcasts and openly licensed feeds, which is a lower-risk position and not a guarantee. Terms register per feed with date last checked. Aircraft and vessel records can identify owners: link to companies only where the link is public; never publish identifiable movements of private persons. Whether someone in the owner's country can use a foreign brokerage, move money abroad and handle taxes is not researched and nothing should assume it.

## 14. Storage, scale and cost
Single machine. Jansen free datasets about 4 GB (about 75 MB without the largest dataset), about 16 GB disk suggested overall. Raw feed archives (continuous positions) are the biggest and grow daily: compress, partition by day, retention rule that reduces raw data to features plus a hash of what was removed. Ledger, registry and evidence snapshots referenced by ledger entries are kept permanently. Personal scale: dozens of ideas, a handful of feeds. Free tier by default; paid additions (better market data, historical archives of aircraft/vessels, commercial imagery) only if evidence justifies them.

## 15. Perception-lab intake
Exports from Scenemeter (formerly `parallax-lab`) carry: time series (counts, occupancy, flow or speed per time bucket for one zone or line of one camera), event time per bucket and ingestion time of the export, uncertainty per value (measured count error on the labelled sample, plus a flag when footage differs from labelled conditions), provenance (video hash or stream ID, model and tracker names and versions, all settings, calibration, run ID), source terms and date checked. Accepted only if: terms allow derived counts; the capability has measured error on similar footage; the stream has no unexplained gaps (or gaps are written as gaps); the calibration check passed. The registry judges camera counts like any feed, including "not useful".

## 16. Non-goals
No signals from alt data alone; no intraday or high-frequency trading; no order placement or brokerage connection; no competing with professional vendors on satellite imagery, shipping or aircraft databases; no publishing trade ideas as advice; no claim of an edge before the ledger supports it; no treasury, banking or accounting features.

## 17. Open questions
- Which base-idea sources first (default: Jansen models, SEC filings, OpenBB fundamentals)?
- Which collected feeds have recoverable history?
- Actual terms of each free feed, including commercial use.
- How many paper trades and how much time judge the overlay? Fix the numbers before the first trade.
- Brokerage, cross-border money and tax rules in the owner's country.
- Purpose: resume and learning, or attempt to earn? Honest expectation for a small personal system on free data is learning and a documented method, not a strategy that earns.

## 18. Definition of done
1. Base layer produces ranked ideas with point-in-time inputs and a published paper record next to a simple benchmark.
2. At least two collectors run on a schedule, write raw records with both timestamps and report their own health.
3. Feed registry holds every feed with terms, history, latency, coverage and an evaluation verdict.
4. Pre-registered rules exist for at least two trade types and every ledger label was written before its outcome.
5. The incremental-value report compares confirmed, neutral and contradicted ideas with sample sizes and uncertainty and states a plain conclusion: positive, negative or inconclusive.
6. A backtest report states its biases before its performance.
7. The research assistant answers from stored records with citations and says when it has none.
8. Kill rules are written, tested against simulated failures and visible in the weekly report.
9. Go-live criteria are written and dated; engine is paper only.
10. The repo contains no keys, no restricted data and no personal details.

## Sources
- https://github.com/stefan-jansen/machine-learning-for-trading (code MIT; book paid; some data needs separate licenses)
- https://github.com/OpenBB-finance/OpenBB (official repo; do not use `openbq-org/OpenBB`, an unofficial copy)
- https://github.com/bilawalsidhu/gods-eye-view (MIT)
- Background on alternative data (Neudata, BlackRock, Kpler, RS Metrics, academic studies of parking-lot and corporate-jet data) came from public reporting; figures were not re-verified and none are relied on above.
