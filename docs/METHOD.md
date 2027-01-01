# Method

How the engine turns records into labels, labels into outcomes and outcomes into a
conclusion. Every number in a report can be rebuilt from the exported ledger, the
evidence store and this code.

## 1. Time

Every record carries two UTC timestamps: `event_time` (when the thing happened) and
`ingestion_time` (when this engine stored it). A query must name an `as_of` time and
sees only records ingested strictly before it, in their latest version as of then.

Backfilled history is a special case. Its ingestion time is the day it was
downloaded, so it is invisible to past decisions in the normal ("observed") mode. A
collector may attach an *assumed* availability time (for example, SEC filings 36
hours after the filing date, DMA AIS files at the time the archive says they were
published). Records read that way carry the `availability_assumed` flag and can only
be used in a backtest that says so. Ledger labels must use observed mode; the
ledger rejects anything else.

## 2. Base ideas

On each decision date the base layer loads prices visible at that moment and scores
the universe on three plain factors: 12-1 month momentum, low 63-day volatility and
earnings yield from filed fundamentals. Scores are cross-sectional z-scores; the
composite is their mean. The top N become ideas, each written to the ledger with its
score, factors, input feeds and a judgment start (the next close). A feed whose
licence forbids machine-learning training cannot feed a fitted model; the
composite is a fixed formula, not a fit.

## 3. Labels

A rule names one alternative feed, how it links to the company (a public basis is
required), a window that is a multiple of 7 days, a baseline of at least four prior
windows of the same entity, and a z threshold. On the decision date:

1. If the feed delivered nothing in the current window, for any entity, the label is
   **not evaluated** ("feed silent"). Silence is not absence.
2. If a recorded gap overlaps the current window, **not evaluated**. Baseline windows
   touching a gap are dropped, if enough clean ones remain.
3. Otherwise z = (current − mean(baseline)) / sd(baseline). With the rule's direction
   and the idea's side, z at or past +threshold is **confirmed**, at or past
   −threshold **contradicted**, in between **neutral**.

Each evaluated label stores a frozen snapshot of the exact record versions it read,
with a content hash, and the numbers behind it.

## 4. Outcomes and costs

Every idea gets an outcome, traded or not, so labels are compared on the same base
ideas rather than on whatever happened to be traded. The outcome is the return from
the first close on or after the judgment start over the mandate's holding period,
minus round-trip costs, minus an equal-weight benchmark over the same dates. The
judgment start is the first weekday close after both the last price the idea used and
the moment it was written, so no idea is judged on a price that already existed.

Paper positions are equal, each `1 / max_open_positions` of the book; a mandate whose
equal positions would exceed `max_position_pct` is refused. An idea whose trade type
already holds `max_sector_pct` of the book is skipped, with that reason, and still
gets its outcome like any skipped idea.

Costs per side: commission, half spread, slippage, and impact of
`coef × 10,000 × sqrt(notional / average daily dollar volume)` basis points; shorts
also pay borrow. Prices are stored unadjusted with splits and dividends beside them;
returns apply both.

## 5. Evaluation

The question is whether confirmed ideas beat neutral ones (and contradicted ideas
trail them) after costs.

- **Clustering.** Ideas decided on the same date share a market. Intervals come from
  a bootstrap that resamples whole decision dates.
- **Significance.** A permutation test shuffles labels *within* each decision date,
  so a good or bad day cannot pass for a label effect.
- **Multiple testing.** The pooled test plus one test per rule, Holm-corrected with
  m = rules tried + 1. Retired rules still count as tried.
- **Epochs.** A third rule for a trade type needs a new epoch, and the evidence for
  that trade type starts again from zero.
- **Conclusion.** *Positive* needs both groups at the planned size, a corrected
  p-value under alpha, an interval wholly above zero and a difference of at least the
  smallest effect worth having. *Negative* means the interval rules out that effect.
  Anything else is *inconclusive*. Stability is shown by half of the sample and by
  calm versus volatile markets.
- **The base layer first.** The report states whether the base ideas beat their
  benchmark before it says anything about labels.

## 6. The judgment point

The mandate fixes, before trading, how many paper trades it takes to judge the
overlay. When that count is reached and both groups have the planned sample, the
engine writes its verdict to the ledger once: useful or not useful. Later results are
still reported, but they are exploration; they do not overturn the registered
judgment.

**The untouched holdout.** The next `evaluation_plan.holdout_trades` paper trades
(default 100) decided after the judgment are the holdout. Their outcomes are sealed:
reports, the terminal interface and the research assistant hide every outcome
recorded after the judgment, and rule retirement pauses so the rules stay fixed.
When the last holdout trade closes, the monitor opens the holdout by itself, runs the
same evaluation once, and writes a `holdout_opened` entry saying whether the result
has the same sign as the judged sample. The ledger accepts that entry once per book.
Sealing hides summaries, not the ledger: the owner can still export raw entries, and
the timestamps show whether anything was published before the holdout opened.
Drawdown and data-quality protection always read every outcome.

## 7. Kill rules

| Trigger | Action | Lifted by |
| --- | --- | --- |
| Feed silent past its limit | labels from it become *not evaluated* | the feed delivering again |
| A rule's recent record below its floor | rule retired, with the numbers | a new registration |
| Feed terms changed, blocked or not re-read in 90 days | feed quarantined | a written review |
| Paper drawdown past the mandate limit | new paper trades paused | a written review |
| Too many data-quality incidents in a week | overlay frozen | a written review |
| Judgment point reached | verdict written once | never |

A book's state is read back from its ledger alone.

## 8. Known-answer check

`attest demo` runs all of the above on invented data with a chosen planted effect.
With no effect the overlay must not come out positive; with a large one it must. The
slow tests (`ATTEST_SLOW=1`) check both on every CI run.
