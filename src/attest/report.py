"""Reports: the evaluation report and the weekly report, as Markdown and as HTML.

Every report is built from the ledger, the store and the registry as they are at
``now``, and from nothing else, so anyone with the exported ledger and the code can
rebuild it. Every report opens with what it is (research, not advice), and the
evaluation report states how far it can be trusted before it shows a single return.

A report is a list of blocks (paragraphs, tables, a callout, an interval chart).
``to_markdown`` and ``to_html`` render the same blocks; the HTML is one file with
no scripts, web fonts or other outside requests, so it opens offline and leaks
nothing when viewed.
"""

from __future__ import annotations

import html
import math
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from attest import switches
from attest.core import DISCLAIMER, code_version, hash_obj, iso, parse_iso
from attest.evaluate import (
    POOLED,
    EvalPlan,
    TestResult,
    base_track_record,
    evaluate_overlay,
    summarise_labels,
)
from attest.ledger import Ledger
from attest.monitor import Finding, KillPolicy, monitored_feeds, quality_incidents
from attest.names import company_names
from attest.paper import book_record
from attest.registry import Registry
from attest.store import EvidenceStore

LABEL_ORDER = ("confirmed", "neutral", "contradicted", "not_evaluated")
LABEL_TEXT = {"confirmed": "Confirmed", "neutral": "Neutral", "contradicted": "Contradicted",
              "not_evaluated": "Not evaluated"}


# ------------------------------------------------------------------- blocks
@dataclass
class Para:
    text: str


@dataclass
class Bullets:
    items: list[str]


@dataclass
class Callout:
    tone: str  # "verdict", "warning", "synthetic"
    title: str
    text: str


@dataclass
class Table:
    columns: list[str]
    rows: list[list[Any]]
    numeric: set[int] = field(default_factory=set)
    caption: str | None = None
    label_col: int | None = None  # render this column as a label chip


@dataclass
class Intervals:
    """Dot-and-whisker chart: one row per group, mean and 95% interval, zero line."""
    caption: str
    rows: list[tuple[str, int, float | None, tuple[float, float] | None]]


@dataclass
class Section:
    heading: str
    blocks: list[Any]


@dataclass
class Report:
    kind: str
    title: str
    book_id: str
    generated_at: datetime
    synthetic: bool
    meta: dict[str, str]
    sections: list[Section]

    def body_hash(self) -> str:
        return hash_obj(to_markdown(self))


# ------------------------------------------------------------------ helpers
def pct(x: float | None, signed: bool = True) -> str:
    if x is None:
        return "n/a"
    return f"{x:+.2%}" if signed else f"{x:.2%}"


def ci_text(ci: tuple[float, float] | list[float] | None) -> str:
    return "n/a" if not ci else f"{ci[0]:+.2%} to {ci[1]:+.2%}"


def p_text(p: float | None) -> str:
    if p is None:
        return "n/a"
    return "< 0.001" if p < 0.001 else f"{p:.3f}"


def _labels_before_outcomes(ledger: Ledger, book_id: str) -> tuple[int, int]:
    """(labels with an outcome, of which written before the first judged price)."""
    first_price = {e.body["idea_id"]: min(parse_iso(t) for t in e.body["price_times"])
                   for e in ledger.entries(book_id, kinds=("outcome",))}
    n = ok = 0
    for e in ledger.entries(book_id, kinds=("label",)):
        t = first_price.get(e.body["idea_id"])
        if t is None:
            continue
        n += 1
        ok += e.recorded_at < t
    return n, ok


def _reasons(t: TestResult) -> str:
    if not t.reasons:
        return ""
    text = "; ".join(t.reasons)
    return text[0].upper() + text[1:] + "."


def _head(ledger: Ledger, book_id: str) -> str:
    h = ledger.head(book_id)
    return h[:16] if h else "empty"


def _meta(ledger: Ledger, book_id: str, now: datetime) -> dict[str, str]:
    created = ledger.entries(book_id, kinds=("book_created",))[0]
    return {"Book": f"{book_id} ({created.body.get('name', '')})",
            "Benchmark": str(created.body.get("benchmark", "")),
            "Generated": f"{now:%Y-%m-%d %H:%M} UTC",
            "Ledger head": _head(ledger, book_id),
            "Code": code_version()}


def _group_table(t: TestResult) -> Table:
    rows = []
    for lab in LABEL_ORDER:
        g = t.groups.get(lab)
        if g is None:
            continue
        rows.append([lab, g.n, pct(g.mean), ci_text(g.ci)])
    return Table(["Label", "Ideas with outcomes", "Mean excess return", "95% interval"],
                 rows, numeric={1, 2, 3}, label_col=0)


def _intervals(t: TestResult, caption: str) -> Intervals:
    return Intervals(caption, [(lab, t.groups[lab].n, t.groups[lab].mean, t.groups[lab].ci)
                               for lab in LABEL_ORDER if lab in t.groups])


def _change_my_mind(pooled: TestResult, plan: EvalPlan) -> list[str]:
    c, n = pooled.groups["confirmed"].n, pooled.groups["neutral"].n
    out = []
    if pooled.conclusion == "inconclusive":
        need = [f"{lab} needs {plan.min_per_group - k} more"
                for lab, k in (("confirmed", c), ("neutral", n)) if k < plan.min_per_group]
        if need:
            out.append(f"More outcomes: the plan needs {plan.min_per_group} in each group "
                       f"({'; '.join(need)}).")
        out.append(f"A confirmed-minus-neutral interval wholly above {pct(plan.min_effect)} "
                   "that survives the correction for rules tried would make this positive.")
        out.append(f"An interval wholly below {pct(plan.min_effect)} would make it negative: "
                   "the overlay adds nothing worth its cost.")
    elif pooled.conclusion == "positive":
        out.append("Either half of the period, or either market regime, showing confirmed at "
                   "or below neutral.")
        out.append("The untouched holdout, opened once, failing to show the same sign.")
        out.append("Costs higher than modelled by more than the measured difference.")
    else:
        out.append("Only a new, separately registered rule with its own fresh evidence. This "
                   "result stands for the rules tested here; it is a finished answer.")
    return out


def _biases(store: EvidenceStore, synthetic: bool, feeds: list[str]) -> list[str]:
    out = []
    if synthetic:
        out.append("Everything here is invented by the demo generator on a simulated clock. "
                   "It shows the method works; it says nothing about any real market.")
    else:
        out.append("Survivorship: the universe is the ticker list in the book's settings. "
                   "Companies that delisted or merged earlier are missing unless that list "
                   "was built point-in-time.")
    out.append("Costs are modelled (commission, half spread, slippage, impact growing with "
               "size over volume, borrow for shorts). Real costs may be higher.")
    out.append("Fills are simulated at the first close on or after the judgment start, plus "
               "slippage. No partial fills, no halts.")
    out.append("Taxes, currency controls and brokerage access for the owner are not modelled "
               "and have not been researched.")
    assumed = 0
    for f in feeds:
        assumed += store.conn.execute(
            "SELECT COUNT(*) FROM records WHERE feed_id = ? AND quality_flags LIKE ?",
            (f, '%"availability_assumed"%')).fetchone()[0]
    if assumed:
        out.append(f"{assumed} stored records in the feeds this book reads were backfilled; "
                   "when they were really available is an assumption. Ledger labels never "
                   "read them as observed.")
    return out


# ----------------------------------------------------------- evaluation report
def evaluation_report(store: EvidenceStore, registry: Registry, ledger: Ledger, book_id: str,
                      *, now: datetime, plan: EvalPlan | None = None,
                      findings: list[Finding] | None = None) -> Report:
    plan = plan or EvalPlan()
    created = ledger.entries(book_id, kinds=("book_created",))[0]
    synthetic = bool(created.body.get("synthetic"))
    rows = book_record(ledger, book_id)
    done = [r for r in rows if r["outcome"] is not None]
    traded = [r for r in done if r["outcome"].get("traded")]
    tried = ledger.rules_tried(book_id)
    tests = evaluate_overlay(rows, rules_tried=tried, plan=plan)
    pooled = next(t for t in tests if t.name == POOLED)
    base = base_track_record(rows, plan)
    chain = ledger.verify(book_id)
    n_lab, n_ok = _labels_before_outcomes(ledger, book_id)
    regs = ledger.entries(book_id, kinds=("rule_registered",))
    retired = {(e.body["rule_id"], int(e.body["version"]))
               for e in ledger.entries(book_id, kinds=("rule_retired",))}
    feeds = sorted({e.body["feed"] for e in regs})
    golive = ledger.entries(book_id, kinds=("golive_criteria",))

    verdict = _reasons(pooled)
    st = switches.state(ledger, book_id)
    if st.overlay_verdict is not None:
        later = ("outcomes after it are reported as exploration"
                 if ledger.entries(book_id, kinds=("holdout_opened",))
                 else "outcomes after it are sealed in the holdout")
        verdict += (f" The pre-registered judgment ({_verdict_text(st)}) is the test result; "
                    f"{later}.")
    trust = Section("Can this be trusted?", [
        Callout("verdict", f"Overlay: {pooled.conclusion}. Base layer: {base.verdict}.",
                verdict),
        Table(["Check", "Result"], [
            ["What was tested", f"{len(regs)} pre-registered rule versions on "
             f"{len({e.body['trade_type'] for e in regs})} trade types"],
            ["Alternatives tried", f"{tried} rules counted; p-values corrected for "
             f"{tried + 1} tests (Holm)"],
            ["Sample", f"{len(rows)} ideas, {len(done)} with outcomes, {len(traded)} paper "
             "trades"],
            ["Labels written before their outcome", f"{n_ok} of {n_lab}"],
            ["Ledger hash chain", "intact" if not chain else f"BROKEN: {chain[0]}"],
            ["Pre-registered overlay judgment", _verdict_text(st)],
            ["Untouched holdout", _holdout_text(ledger, book_id, st, rows, plan)],
            ["Go-live criteria", f"written {golive[0].recorded_at:%Y-%m-%d}" if golive
             else "not written yet"],
            ["Evaluation plan", f"at least {plan.min_per_group} per group, smallest effect "
             f"worth having {pct(plan.min_effect)}, alpha {plan.alpha}"],
        ]),
        Para("Biases that remain:"),
        Bullets(_biases(store, synthetic, feeds)),
    ])

    base_sec = Section("Base layer against its benchmark", [
        Para("The base ideas come first: if they lose to the benchmark, no label can rescue "
             "them. Excess return is after modelled costs, over the holding period, against "
             "an equal-weight benchmark on the same dates."),
        Table(["Measure", "Value"], [
            ["Ideas with outcomes", base.n_ideas], ["Paper trades", base.n_traded],
            ["Mean excess return", pct(base.mean_excess)], ["95% interval", ci_text(base.ci)],
            ["Share beating the benchmark", pct(base.hit_rate, signed=False)],
            ["Largest paper drawdown", pct(base.max_drawdown, signed=False)],
        ], numeric={1}),
        Para(f"Verdict: the base layer {base.verdict}."),
    ])

    ov = [Para("Each base idea gets a label from the rules registered for its trade type. "
               "If the overlay is useful, confirmed ideas should do better than neutral ones "
               "and contradicted ideas worse. Intervals are cluster bootstrap by decision "
               "date; the p-value is a permutation test within decision dates."),
          _intervals(pooled, "All rules pooled: mean excess return after costs, 95% interval"),
          _group_table(pooled),
          Table(["Comparison", "Difference", "95% interval", "p", "p corrected"], [
              ["Confirmed minus neutral", pct(pooled.diff_confirmed.get("mean")),
               ci_text(pooled.diff_confirmed.get("ci")), p_text(pooled.p_value),
               p_text(pooled.p_adjusted)],
              ["Contradicted minus neutral", pct(pooled.diff_contradicted.get("mean")),
               ci_text(pooled.diff_contradicted.get("ci")), "", ""],
          ], numeric={1, 2, 3, 4})]
    ov_sec = Section("Does the overlay add anything?", ov)

    per_rule = []
    for t in tests:
        if t.name == POOLED:
            continue
        rid, _, ver = t.name.partition("@v")
        state = "retired" if (rid, int(ver or 0)) in retired else "active"
        per_rule.append([t.name, state, t.epoch, t.groups["confirmed"].n,
                         t.groups["neutral"].n, pct(t.diff_confirmed.get("mean")),
                         ci_text(t.diff_confirmed.get("ci")), p_text(t.p_adjusted),
                         t.conclusion])
    cols = ["Rule", "State", "Epoch", "Confirmed", "Neutral", "Difference", "95% interval",
            "p corrected", "Result"]
    if per_rule and all(r[2] in (1, None) for r in per_rule):  # one epoch: drop the column
        per_rule = [r[:2] + r[3:] for r in per_rule]
        cols = cols[:2] + cols[3:]
    num = {i for i, c in enumerate(cols) if c in ("Epoch", "Confirmed", "Neutral", "Difference",
                                                  "95% interval", "p corrected")}
    rules_sec = Section("Rule by rule", [
        Para("Difference is confirmed minus neutral, mean excess return after costs."),
        Table(cols, per_rule, numeric=num) if per_rule
        else Para("No rule has labelled an idea yet.")])

    stab = [[s["name"].capitalize(), s["n_confirmed"], s["n_neutral"], pct(s["diff"])]
            for s in pooled.subperiods + pooled.regimes]
    stab_sec = Section("Does it hold across time and markets?", [
        Para("A real effect should not live in one half of the sample or one kind of market. "
             "Calm and volatile split the decision dates at the median size of the "
             "benchmark's move."),
        Table(["Slice", "Confirmed", "Neutral", "Confirmed minus neutral"], stab,
              numeric={1, 2, 3})])

    ks = [Para("Kill rules are part of the mandate and act through the ledger.")]
    ks.append(_switch_table(st))
    if findings:
        ks.append(Bullets([f.detail for f in findings]))
    ks_sec = Section("Kill rules", ks)

    mind = Section("What would change this conclusion", [Bullets(_change_my_mind(pooled,
                                                                                 plan))])
    method = Section("How the numbers were made", [Bullets([
        "Labels read only records ingested before the decision time (observed mode).",
        "Each label stores a frozen snapshot of the records it used, with a content hash.",
        "A feed that went quiet, or a recorded gap in the current window, gives 'not "
        "evaluated', never 'neutral'.",
        "Every idea gets an outcome, traded or not, so labels are compared on the same base "
        "ideas.",
        f"Bootstrap and permutation draws: {plan.n_boot} and {plan.n_perm}, seed {plan.seed}.",
        "Rebuild every figure here with `attest ledger export` and `attest report`.",
    ])])
    return Report("evaluation", "Evaluation report", book_id, now, synthetic,
                  _meta(ledger, book_id, now),
                  [trust, base_sec, ov_sec, rules_sec, stab_sec, ks_sec, mind, method])


def _verdict_text(st: switches.SwitchState) -> str:
    v = st.overlay_verdict
    if v is None:
        return "not reached yet"
    word = "not useful" if v["action"] == "overlay_not_useful" else "useful"
    n = (v.get("numbers") or {}).get("traded")
    return f"{word}, judged {v['recorded_at'][:10]}" + (f" after {n} paper trades" if n else "")


def _holdout_text(ledger: Ledger, book_id: str, st: switches.SwitchState,
                  rows: list[dict[str, Any]], plan: EvalPlan) -> str:
    if plan.holdout_trades <= 0:
        return "none planned"
    opened = ledger.entries(book_id, kinds=("holdout_opened",))
    if opened:
        n = opened[0].body.get("numbers") or {}
        sign = {True: "same sign as", False: "opposite sign to"}.get(n.get("same_sign"),
                                                                     "no comparison with")
        return (f"opened once on {opened[0].recorded_at:%Y-%m-%d} after "
                f"{opened[0].body.get('trades')} paper trades: {n.get('conclusion')}, "
                f"confirmed minus neutral {pct(n.get('diff'))} "
                f"(95% interval {ci_text(n.get('ci'))}), "
                f"{sign} the judged sample")
    if st.overlay_verdict is None:
        return (f"the {plan.holdout_trades} paper trades after the judgment; they open "
                "once, by themselves, when the last one closes")
    n = sum(1 for r in rows if r.get("sealed"))
    return (f"sealed: {n} outcomes recorded after the judgment are hidden from this report "
            f"until all {plan.holdout_trades} holdout trades have closed")


def _switch_table(st: switches.SwitchState) -> Table:
    return Table(["Switch", "State"], [
        ["New paper trades", f"paused: {st.trades_paused}" if st.trades_paused else "running"],
        ["Overlay", f"frozen: {st.overlay_frozen}" if st.overlay_frozen else "running"],
        ["Labels paused for feeds", ", ".join(st.labels_paused) or "none"],
        ["Quarantined feeds", ", ".join(st.quarantined) or "none"],
        ["Pre-registered overlay judgment", _verdict_text(st)],
    ])


# -------------------------------------------------------------- weekly report
def weekly_report(store: EvidenceStore, registry: Registry, ledger: Ledger, book_id: str, *,
                  now: datetime, plan: EvalPlan | None = None,
                  policy: KillPolicy | None = None,
                  findings: list[Finding] | None = None) -> Report:
    plan = plan or EvalPlan()
    policy = policy or KillPolicy()
    since = now - timedelta(days=7)
    created = ledger.entries(book_id, kinds=("book_created",))[0]
    entries = [e for e in ledger.entries(book_id) if since <= e.recorded_at < now]
    kinds = Counter(e.kind for e in entries)
    labels = [e for e in entries if e.kind == "label"]
    decisions = [e for e in entries if e.kind == "decision"]

    week = [Table(["What", "Count"], [
        ["New ideas", kinds["idea"]], ["Labels written", kinds["label"]],
        ["Entered", sum(1 for d in decisions if d.body["action"] == "entered")],
        ["Skipped", sum(1 for d in decisions if d.body["action"] == "skipped")],
        ["Outcomes settled", kinds["outcome"]],
    ], numeric={1})]
    ideas = [e for e in entries if e.kind == "idea"]
    if ideas:
        synthetic = bool(created.body.get("synthetic"))
        names = company_names(store, {e.body["ticker"] for e in ideas}, as_of=now)
        by_idea: dict[str, list[str]] = {}
        for e in labels:
            by_idea.setdefault(e.body["idea_id"], []).append(e.body["label"])
        act = {d.body["idea_id"]: d.body["action"] for d in decisions}
        week.append(Para("This week's ideas" + (
            " (company names from the SEC's ticker map, where it has one):" if not synthetic
            else " (invented tickers):")))
        week.append(Table(["Ticker", "Company", "Direction", "Trade type", "Label", "Decision"], [
            [e.body["ticker"], names.get(e.body["ticker"].upper(), ""), e.body["direction"],
             e.body["trade_type"], ", ".join(sorted(set(by_idea.get(e.body["idea_id"], [])))),
             act.get(e.body["idea_id"], "")]
            for e in ideas[:60]]))
        if len(ideas) > 60:
            week.append(Para(f"{len(ideas) - 60} more ideas this week are in the ledger."))
    lab_count = Counter(e.body["label"] for e in labels)
    if labels:
        week.append(Table(["Label", "This week"], [[lab, lab_count[lab]] for lab in LABEL_ORDER
                                                   if lab_count[lab]], numeric={1},
                          label_col=0))
    why = Counter(e.body["reason"] for e in labels if e.body["label"] == "not_evaluated")
    if why:
        week.append(Para("Why ideas were not evaluated:"))
        week.append(Table(["Reason", "Ideas"], why.most_common(), numeric={1}))
    skips = Counter(d.body["reason"] for d in decisions if d.body["action"] == "skipped")
    if skips:
        week.append(Para("Why ideas were skipped (skipped ideas stay in the record and still "
                         "get outcomes):"))
        week.append(Table(["Reason", "Ideas"], skips.most_common(), numeric={1}))

    rows = book_record(ledger, book_id)
    tests = evaluate_overlay(rows, rules_tried=ledger.rules_tried(book_id), plan=plan)
    pooled = next(t for t in tests if t.name == POOLED)
    perf = Section("Performance by label, all to date", [
        _intervals(pooled, "Mean excess return after costs, 95% interval"),
        _group_table(pooled),
        Para(f"Current reading: {pooled.conclusion}. {_reasons(pooled)}")])

    feeds = monitored_feeds(ledger, book_id, now)
    health = []
    for f in sorted(feeds):
        last = store.last_ingested(f, as_of=now)
        runs = [r for r in store.runs(f, limit=200) if parse_iso(r["started"]) >= since]
        bad = sum(1 for r in runs if r["status"] in ("partial", "failed", "blocked"))
        gaps = [g for g in store.gaps(f, as_of=now) if parse_iso(g["recorded_at"]) >= since]
        silent = last is None or now - last > policy.silence_limit(f)
        health.append([f, f"{last:%Y-%m-%d %H:%M}" if last else "never",
                       len(runs), bad, len(gaps), "silent" if silent else "delivering"])
    inc = quality_incidents(store, sorted(feeds), now, policy.quality_window_days)
    health_sec = Section("Feeds", [
        Table(["Feed", "Last record (UTC)", "Runs this week", "Runs not ok", "Gaps", "State"],
              health, numeric={2, 3, 4}) if health else Para("No rule reads any feed yet."),
        Para(f"Data-quality incidents in the last {policy.quality_window_days} days: "
             f"{len(inc)} (the overlay freezes above {policy.max_quality_incidents}).")])

    near = []
    for t in tests:
        if t.name == POOLED:
            continue
        nc, nn = t.groups["confirmed"].n, t.groups["neutral"].n
        d = t.diff_confirmed.get("mean")
        if d is not None and d < 0:
            near.append([t.name, nc, nn, pct(d), ci_text(t.diff_confirmed.get("ci"))])
    rules_sec = Section("Rules near retirement", [
        Para(f"A rule is retired when, over its last {policy.retire_window} labelled outcomes "
             f"and with at least {policy.retire_min_per_group} confirmed and neutral each, the "
             f"whole interval for confirmed minus neutral sits below "
             f"{pct(policy.retire_below)}. Listed here: rules running below zero."),
        Table(["Rule", "Confirmed", "Neutral", "Confirmed minus neutral", "95% interval"],
              near, numeric={1, 2, 3, 4}) if near else Para("None.")])

    ks = [_switch_table(switches.state(ledger, book_id))]
    if findings:
        ks.append(Bullets([f.detail for f in findings]))
    return Report("weekly", f"Weekly report, {since:%Y-%m-%d} to {now:%Y-%m-%d}", book_id,
                  now, bool(created.body.get("synthetic")), _meta(ledger, book_id, now), [
                      Section("This week", week), perf, health_sec, rules_sec,
                      Section("Kill rules", ks),
                      Section("What would change my mind",
                              [Bullets(_change_my_mind(pooled, plan))])])


# ------------------------------------------------------------------ Markdown
def _md_cell(v: Any) -> str:
    return str(v).replace("|", "\\|").replace("\n", " ")


def to_markdown(r: Report) -> str:
    out = [f"# {r.title}", "", f"> {DISCLAIMER}", ""]
    if r.synthetic:
        out += ["> **Synthetic data.** Every ticker, price and count in this report is "
                "invented by the demo generator.", ""]
    out += [" · ".join(f"{k}: {v}" for k, v in r.meta.items()), ""]
    for s in r.sections:
        out += [f"## {s.heading}", ""]
        for b in s.blocks:
            if isinstance(b, Para):
                out += [b.text, ""]
            elif isinstance(b, Bullets):
                out += [f"- {i}" for i in b.items] + [""]
            elif isinstance(b, Callout):
                out += [f"> **{b.title}** {b.text}", ""]
            elif isinstance(b, Table):
                out.append("| " + " | ".join(b.columns) + " |")
                out.append("|" + "|".join("---:" if i in b.numeric else "---"
                                          for i in range(len(b.columns))) + "|")
                for row in b.rows:
                    cells = [LABEL_TEXT.get(c, c) if i == b.label_col else c
                             for i, c in enumerate(row)]
                    out.append("| " + " | ".join(_md_cell(c) for c in cells) + " |")
                out.append("")
            elif isinstance(b, Intervals):
                continue  # the table that follows carries the same numbers
    out += ["---", f"{DISCLAIMER}", ""]
    return "\n".join(out)


# ---------------------------------------------------------------------- HTML
CSS = """
:root{--bg:#f7f6f2;--surface:#ffffff;--ink:#1d1f21;--muted:#5d6166;--line:#dedbd2;
--accent:#0b5d6b;--good:#2f7d4f;--bad:#b3452e;--warn:#a86a12;--none:#6b6f76;
--serif:"Iowan Old Style","Charter","Georgia",serif;
--sans:"IBM Plex Sans",-apple-system,"Segoe UI",system-ui,sans-serif;
--mono:"IBM Plex Mono",ui-monospace,"SF Mono",Menlo,Consolas,monospace}
@media (prefers-color-scheme:dark){:root{--bg:#141618;--surface:#1c1f22;--ink:#e8e6e1;
--muted:#a3a7ad;--line:#33373b;--accent:#5fb3c1;--good:#6cc08f;--bad:#e3826b;--warn:#d8a453;
--none:#9aa0a7}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);font:16px/1.55 var(--sans);
-webkit-font-smoothing:antialiased}
main{max-width:1080px;margin:0 auto;padding:40px 24px 72px}
.disclaimer{max-width:none;font-size:13px;color:var(--muted);border-bottom:1px solid var(--line);
padding-bottom:12px;margin:0 0 28px}
h1{font:600 34px/1.15 var(--serif);margin:0 0 12px;letter-spacing:-.01em;text-wrap:balance}
h2{font:600 22px/1.25 var(--serif);margin:44px 0 12px;text-wrap:balance}
p{margin:0 0 14px;max-width:68ch}
ul{margin:0 0 16px;padding-left:20px;max-width:72ch}li{margin:0 0 6px}
.meta{display:flex;flex-wrap:wrap;gap:6px 20px;font-size:13px;color:var(--muted);margin:0 0 8px}
.meta b{font-weight:600;color:var(--ink)}
.mono,.meta code{font-family:var(--mono);font-variant-numeric:tabular-nums}
.callout{background:color-mix(in srgb,var(--accent) 8%,var(--surface));border:1px solid
color-mix(in srgb,var(--accent) 35%,var(--line));border-radius:6px;padding:16px 18px;
margin:0 0 18px}
.callout strong{display:block;font:600 18px/1.3 var(--serif);margin-bottom:6px}
.callout.synthetic{background:color-mix(in srgb,var(--warn) 10%,var(--surface));
border-color:color-mix(in srgb,var(--warn) 40%,var(--line))}
.callout p{margin:0}
.tablewrap{overflow-x:auto;margin:0 0 18px;border:1px solid var(--line);border-radius:6px;
background:var(--surface)}
table{border-collapse:collapse;width:100%;font-size:14px}
caption{text-align:left;padding:10px 12px 0;color:var(--muted);font-size:13px}
th,td{padding:9px 12px;text-align:left;vertical-align:top;border-bottom:1px solid var(--line)}
tr:last-child td{border-bottom:0}
th{font-weight:600;font-size:13px;color:var(--muted);white-space:nowrap}
th.num{text-align:right}
td.num{text-align:right;font-family:var(--mono);font-variant-numeric:tabular-nums;
white-space:nowrap}
.chip{display:inline-block;padding:1px 9px;border-radius:999px;font-size:13px;font-weight:600;
white-space:nowrap}
.chip.confirmed{background:color-mix(in srgb,var(--good) 14%,var(--surface));
color:color-mix(in srgb,var(--good) 80%,var(--ink))}
.chip.contradicted{background:color-mix(in srgb,var(--bad) 14%,var(--surface));
color:color-mix(in srgb,var(--bad) 80%,var(--ink))}
.chip.neutral{background:color-mix(in srgb,var(--none) 14%,var(--surface));
color:color-mix(in srgb,var(--none) 70%,var(--ink))}
.chip.not_evaluated{background:color-mix(in srgb,var(--warn) 14%,var(--surface));
color:color-mix(in srgb,var(--warn) 80%,var(--ink))}
figure{margin:0 0 14px;background:var(--surface);border:1px solid var(--line);
border-radius:6px;padding:12px 12px 6px;overflow-x:auto}
figure svg{min-width:540px;max-width:760px;display:block}
figcaption{font-size:13px;color:var(--muted);margin:0 0 6px}
svg text{font:12px var(--sans);fill:var(--muted)}
svg .lab{fill:var(--ink);font-weight:600}
svg .v{font-family:var(--mono);fill:var(--ink)}
svg .axis{stroke:var(--line)}svg .zero{stroke:var(--muted);stroke-dasharray:3 3}
svg .whisker{stroke:var(--ink);stroke-width:2;stroke-linecap:round}
svg .dot{fill:var(--accent);stroke:var(--surface);stroke-width:2}
footer{margin-top:56px;padding-top:14px;border-top:1px solid var(--line);font-size:13px;
color:var(--muted)}
@media (max-width:560px){main{padding:24px 16px 56px}h1{font-size:28px}
th,td{padding:8px 9px}}
@media print{body{background:#fff}main{max-width:none}.tablewrap,figure{break-inside:avoid}}
"""


def _esc(v: Any) -> str:
    return html.escape(str(v), quote=True)


def _inline(text: str) -> str:
    """Escape, then allow **bold** and `code` only."""
    out, s = [], _esc(text)
    parts = s.split("**")
    for i, p in enumerate(parts):
        out.append(f"<strong>{p}</strong>" if i % 2 else p)
    s = "".join(out)
    parts = s.split("`")
    return "".join(f"<code class=mono>{p}</code>" if i % 2 else p for i, p in enumerate(parts))


def _looks_numeric(v: Any) -> bool:
    if isinstance(v, int | float):
        return True
    t = str(v)
    return (any(ch.isdigit() for ch in t) and len(t) <= 24) or t in ("n/a", "")


def _nice_ticks(lo: float, hi: float) -> list[float]:
    span = hi - lo
    step = next(s for s in (0.0025, 0.005, 0.01, 0.02, 0.025, 0.05, 0.1, 0.2, 0.5, 1.0, 1e9)
                if span / s <= 6)
    first = math.ceil(lo / step) * step
    out, t = [], first
    while t <= hi + 1e-12:
        out.append(round(t, 10))
        t += step
    return out


def _svg_intervals(b: Intervals) -> str:
    vals = [v for _, _, m, ci in b.rows for v in ([m] if m is not None else []) +
            (list(ci) if ci else [])]
    if not vals:
        return ""
    lo, hi = min([*vals, 0.0]), max([*vals, 0.0])
    pad = (hi - lo) * 0.08 or 0.01
    lo, hi = lo - pad, hi + pad
    w, left, right, rowh, top = 640, 150, 24, 34, 10
    h = top + rowh * len(b.rows) + 28

    def x(v: float) -> float:
        return left + (v - lo) / (hi - lo) * (w - left - right)

    parts = [f'<svg viewBox="0 0 {w} {h}" width="100%" role="img" '
             f'aria-label="{_esc(b.caption)}">']
    base_y = top + rowh * len(b.rows)
    parts.append(f'<line class="axis" x1="{left}" x2="{w - right}" y1="{base_y}" '
                 f'y2="{base_y}"/>')
    parts.append(f'<line class="zero" x1="{x(0):.1f}" x2="{x(0):.1f}" y1="{top}" '
                 f'y2="{base_y}"/>')
    for tick in _nice_ticks(lo, hi):
        label = "0%" if abs(tick) < 1e-12 else f"{tick:+.1%}"
        parts.append(f'<text x="{x(tick):.1f}" y="{base_y + 18}" text-anchor="middle">'
                     f'{label}</text>')
    for i, (lab, n, m, ci) in enumerate(b.rows):
        y = top + rowh * i + rowh / 2
        parts.append(f'<text class="lab" x="0" y="{y + 4:.1f}">{LABEL_TEXT.get(lab, lab)}'
                     f'</text><text x="{left - 10}" y="{y + 4:.1f}" text-anchor="end">'
                     f'n {n}</text>')
        if m is None:
            continue
        tip = f"{LABEL_TEXT.get(lab, lab)}: mean {pct(m)}, 95% interval {ci_text(ci)}, n {n}"
        parts.append(f"<g><title>{_esc(tip)}</title>")
        if ci:
            parts.append(f'<line class="whisker" x1="{x(ci[0]):.1f}" x2="{x(ci[1]):.1f}" '
                         f'y1="{y:.1f}" y2="{y:.1f}"/>')
        parts.append(f'<circle class="dot" cx="{x(m):.1f}" cy="{y:.1f}" r="6"/></g>')
    parts.append("</svg>")
    return (f"<figure><figcaption>{_esc(b.caption)}</figcaption>{''.join(parts)}"
            "</figure>")


def to_html(r: Report) -> str:
    def meta_value(k: str, v: str) -> str:
        return f"<code>{_esc(v)}</code>" if k in ("Ledger head", "Code") else _esc(v)

    meta = "".join(f"<span><b>{_esc(k)}</b> {meta_value(k, v)}</span>"
                   for k, v in r.meta.items())
    body = [f'<p class="disclaimer">{_esc(DISCLAIMER)}</p>', f"<h1>{_esc(r.title)}</h1>",
            f'<div class="meta">{meta}</div>']
    if r.synthetic:
        body.append('<div class="callout synthetic"><strong>Synthetic data</strong><p>Every '
                    "ticker, price and count in this report is invented by the demo "
                    "generator.</p></div>")
    for s in r.sections:
        body.append(f"<section><h2>{_esc(s.heading)}</h2>")
        for b in s.blocks:
            if isinstance(b, Para):
                body.append(f"<p>{_inline(b.text)}</p>")
            elif isinstance(b, Bullets):
                body.append("<ul>" + "".join(f"<li>{_inline(i)}</li>" for i in b.items) +
                            "</ul>")
            elif isinstance(b, Callout):
                body.append(f'<div class="callout {b.tone}"><strong>{_esc(b.title)}</strong>'
                            f"<p>{_inline(b.text)}</p></div>")
            elif isinstance(b, Intervals):
                body.append(_svg_intervals(b))
            elif isinstance(b, Table):
                head = "".join(f'<th scope="col"{" class=num" if i in b.numeric else ""}>'
                               f"{_esc(c)}</th>" for i, c in enumerate(b.columns))
                trs = []
                for row in b.rows:
                    tds = []
                    for i, c in enumerate(row):
                        if i == b.label_col:
                            cell = f'<span class="chip {_esc(c)}">{_esc(LABEL_TEXT.get(c, c))}' \
                                   "</span>"
                        else:
                            cell = _esc(c)
                        num = i in b.numeric and _looks_numeric(c)
                        tds.append(f'<td{" class=num" if num else ""}>{cell}</td>')
                    trs.append("<tr>" + "".join(tds) + "</tr>")
                cap = f"<caption>{_esc(b.caption)}</caption>" if b.caption else ""
                body.append(f'<div class="tablewrap"><table>{cap}<thead><tr>{head}</tr>'
                            f'</thead><tbody>{"".join(trs)}</tbody></table></div>')
        body.append("</section>")
    body.append(f"<footer>{_esc(DISCLAIMER)} Built from the ledger and evidence store at "
                f"{_esc(iso(r.generated_at))}. Report hash <code class=mono>"
                f"{_esc(r.body_hash()[:16])}</code>.</footer>")
    return ("<!DOCTYPE html><html lang=en><head><meta charset=utf-8>"
            '<meta name=viewport content="width=device-width,initial-scale=1">'
            '<meta name="color-scheme" content="light dark">'
            f"<title>{_esc(r.title)} · {_esc(r.book_id)}</title><style>{CSS}</style></head>"
            f"<body><main>{''.join(body)}</main></body></html>")


def summary_counts(ledger: Ledger, book_id: str) -> dict[str, Any]:
    rows = book_record(ledger, book_id)
    return {"ideas": len(rows), "labels": summarise_labels(rows),
            "outcomes": sum(1 for r in rows if r["outcome"])}
