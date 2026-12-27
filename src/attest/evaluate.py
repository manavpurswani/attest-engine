"""Evaluation: does the overlay add value beyond the base layer, after costs?

Everything here is computed from the ledger alone (or its exported JSONL file), so
anyone with the file and this code can recompute every number.

The incremental-value test compares, on the same base ideas, the excess return after
costs of ideas labelled confirmed, neutral and contradicted. The overlay is useful
only if confirmed beats neutral and contradicted lags, by more than chance, with the
number of rules tried counted against it.

Ideas decided on the same date share a market and overlapping holding periods, so
they are not independent. Intervals therefore come from a **cluster bootstrap**
(resampling whole decision dates), and p-values from a **stratified permutation
test** (labels shuffled only among ideas decided on the same date).

The primary test pools all rules: an idea counts as confirmed if at least one rule
confirmed it and none contradicted it, contradicted in the mirror case, neutral if
every evaluated rule said neutral, and is left out if its rules disagree. Each rule
is then tested on its own. All of these share one Holm correction, with every rule
ever registered in the book counted as a test (plus the pooled test).

Conclusions, decided by rules fixed in advance (``EvalPlan``):

* **positive**: confirmed minus neutral has a 95% interval above zero, the adjusted
  p-value is below alpha, contradicted does not beat neutral, and the sign holds in
  both halves of the sample and in calm and volatile markets.
* **negative**: the interval for confirmed minus neutral lies wholly below the
  smallest effect worth having, so a useful effect is ruled out.
* **inconclusive**: anything else, including too few labels, and effects that do not
  hold across subperiods (called fragile).
"""

from __future__ import annotations

import itertools
import math
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any

import numpy as np

from attest.core import parse_iso

POOLED = "overlay (all rules pooled)"


@dataclass(frozen=True)
class EvalPlan:
    """Fixed before the test period; a book stores it in its mandate."""

    min_per_group: int = 30
    min_effect: float = 0.005
    alpha: float = 0.05
    n_boot: int = 2000
    n_perm: int = 2000
    seed: int = 7
    #: paper trades after the judgment that form the untouched holdout
    holdout_trades: int = 100

    @classmethod
    def from_mandate(cls, mandate: dict[str, Any] | None) -> EvalPlan:
        p = (mandate or {}).get("evaluation_plan") or {}
        return cls(**{k: p[k] for k in ("min_per_group", "min_effect", "alpha", "n_boot",
                                         "n_perm", "seed", "holdout_trades") if k in p})


@dataclass
class Item:
    label: str
    x: float  # excess return after costs
    cluster: str  # decision time
    bench: float


@dataclass
class GroupStats:
    n: int
    mean: float | None
    sd: float | None
    ci: tuple[float, float] | None


@dataclass
class TestResult:
    name: str
    epoch: int | None
    groups: dict[str, GroupStats]
    diff_confirmed: dict[str, Any]
    diff_contradicted: dict[str, Any]
    p_value: float | None
    p_adjusted: float | None
    subperiods: list[dict[str, Any]]
    regimes: list[dict[str, Any]]
    conclusion: str = "inconclusive"
    reasons: list[str] = field(default_factory=list)


# ------------------------------------------------------------------ statistics
def _clusters(items: list[Item]) -> dict[str, list[Item]]:
    out: dict[str, list[Item]] = defaultdict(list)
    for it in items:
        out[it.cluster].append(it)
    return out


def cluster_mean_ci(items: list[Item], rng: np.random.Generator,
                    n_boot: int) -> tuple[float, float] | None:
    cl = list(_clusters(items).values())
    if len(items) < 2 or len(cl) < 2:
        return None
    sums = np.array([sum(i.x for i in c) for c in cl])
    counts = np.array([len(c) for c in cl])
    idx = rng.integers(0, len(cl), size=(n_boot, len(cl)))
    means = sums[idx].sum(axis=1) / counts[idx].sum(axis=1)
    return float(np.quantile(means, 0.025)), float(np.quantile(means, 0.975))


def group_stats(items: list[Item], rng: np.random.Generator, n_boot: int) -> GroupStats:
    if not items:
        return GroupStats(0, None, None, None)
    x = np.array([i.x for i in items])
    return GroupStats(len(x), float(x.mean()), float(x.std(ddof=1)) if len(x) > 1 else None,
                      cluster_mean_ci(items, rng, n_boot))


def cluster_diff(items: list[Item], a: str, b: str, rng: np.random.Generator,
                 n_boot: int) -> dict[str, Any]:
    """mean(a) - mean(b), with a cluster-bootstrap 95% interval."""
    xa = [i.x for i in items if i.label == a]
    xb = [i.x for i in items if i.label == b]
    if len(xa) < 2 or len(xb) < 2:
        return {"mean": None, "ci": None, "n": (len(xa), len(xb))}
    cl = [c for c in _clusters([i for i in items if i.label in (a, b)]).values()]
    sa = np.array([sum(i.x for i in c if i.label == a) for c in cl])
    na = np.array([sum(1 for i in c if i.label == a) for c in cl])
    sb = np.array([sum(i.x for i in c if i.label == b) for c in cl])
    nb = np.array([sum(1 for i in c if i.label == b) for c in cl])
    idx = rng.integers(0, len(cl), size=(n_boot, len(cl)))
    ca, cb = na[idx].sum(axis=1), nb[idx].sum(axis=1)
    ok = (ca > 0) & (cb > 0)
    d = sa[idx].sum(axis=1)[ok] / ca[ok] - sb[idx].sum(axis=1)[ok] / cb[ok]
    return {"mean": float(np.mean(xa) - np.mean(xb)),
            "ci": (float(np.quantile(d, 0.025)), float(np.quantile(d, 0.975))),
            "n": (len(xa), len(xb))}


def stratified_perm_p(items: list[Item], a: str, b: str, rng: np.random.Generator,
                      n_perm: int) -> float | None:
    """One-sided p for mean(a) > mean(b), shuffling labels only within decision dates."""
    rel = [i for i in items if i.label in (a, b)]
    na = sum(1 for i in rel if i.label == a)
    if na < 2 or len(rel) - na < 2:
        return None
    groups = [np.array([[i.x, i.label == a] for i in c], dtype=float)
              for c in _clusters(rel).values()]
    xs = np.concatenate([g[:, 0] for g in groups])
    lab = np.concatenate([g[:, 1] for g in groups]).astype(bool)

    def stat(mask: np.ndarray) -> float:
        return xs[mask].mean() - xs[~mask].mean()

    obs = stat(lab)
    bounds = np.cumsum([0] + [len(g) for g in groups])
    hits = 0
    for _ in range(n_perm):
        perm = lab.copy()
        for s, e in itertools.pairwise(bounds):
            if e - s > 1:
                perm[s:e] = rng.permutation(perm[s:e])
        if perm.all() or not perm.any():
            continue
        if stat(perm) >= obs:
            hits += 1
    return (hits + 1) / (n_perm + 1)


def holm(pvals: list[float | None], m_total: int) -> list[float | None]:
    """Holm step-down adjustment with ``m_total`` tests counted (never fewer than given)."""
    m = max(m_total, sum(p is not None for p in pvals))
    order = sorted((p, i) for i, p in enumerate(pvals) if p is not None)
    out: list[float | None] = [None] * len(pvals)
    running = 0.0
    for k, (p, i) in enumerate(order):
        running = max(running, min(1.0, (m - k) * p))
        out[i] = running
    return out


# --------------------------------------------------------------------- items
def rule_items(rows: list[dict[str, Any]], key: str) -> tuple[list[Item], int | None]:
    labs = [r["labels"][key] for r in rows if key in r["labels"]]
    epoch = max((lab.get("epoch") or 1 for lab in labs), default=None)
    items = []
    for r in rows:
        lab = r["labels"].get(key)
        if lab is None or r["outcome"] is None:
            continue
        if epoch is not None and (lab.get("epoch") or 1) != epoch:
            continue  # a new epoch resets the evidence
        o = r["outcome"]
        items.append(Item(lab["label"], float(o["excess_return"]), r["decision_time"],
                          float(o["benchmark_return"])))
    return items, epoch


def pooled_label(labels: list[str]) -> str | None:
    ev = [x for x in labels if x != "not_evaluated"]
    if not ev:
        return "not_evaluated"
    c, x = "confirmed" in ev, "contradicted" in ev
    if c and x:
        return None  # rules disagree: left out of the pooled test
    if c:
        return "confirmed"
    if x:
        return "contradicted"
    return "neutral"


def pooled_items(rows: list[dict[str, Any]]) -> list[Item]:
    items = []
    for r in rows:
        if r["outcome"] is None:
            continue
        keys = [k for k in r["labels"] if k != "none"]
        lab = pooled_label([r["labels"][k]["label"] for k in keys]) if keys else "not_evaluated"
        if lab is None:
            continue
        o = r["outcome"]
        items.append(Item(lab, float(o["excess_return"]), r["decision_time"],
                          float(o["benchmark_return"])))
    return items


def _split(name: str, part: list[Item]) -> dict[str, Any]:
    c = [i.x for i in part if i.label == "confirmed"]
    n = [i.x for i in part if i.label == "neutral"]
    diff = (float(np.mean(c)) - float(np.mean(n))) if c and n else None
    return {"name": name, "n_confirmed": len(c), "n_neutral": len(n), "diff": diff}


def test_items(name: str, items: list[Item], epoch: int | None, plan: EvalPlan,
               rng: np.random.Generator) -> TestResult:
    groups = {lab: group_stats([i for i in items if i.label == lab], rng, plan.n_boot)
              for lab in ("confirmed", "neutral", "contradicted", "not_evaluated")}
    dc = cluster_diff(items, "confirmed", "neutral", rng, plan.n_boot)
    dx = cluster_diff(items, "contradicted", "neutral", rng, plan.n_boot)
    p = stratified_perm_p(items, "confirmed", "neutral", rng, plan.n_perm)
    ev = sorted([i for i in items if i.label in ("confirmed", "neutral")],
                key=lambda i: parse_iso(i.cluster))
    half = len(ev) // 2
    subs = [_split("first half", ev[:half]), _split("second half", ev[half:])]
    regimes = []
    if ev:
        med = float(np.median([abs(i.bench) for i in ev]))
        regimes = [_split("calm markets", [i for i in ev if abs(i.bench) <= med]),
                   _split("volatile markets", [i for i in ev if abs(i.bench) > med])]
    return TestResult(name, epoch, groups, dc, dx, p, None, subs, regimes)


def conclude(t: TestResult, plan: EvalPlan) -> None:
    reasons = t.reasons
    nc, nn = t.groups["confirmed"].n, t.groups["neutral"].n
    if nc < plan.min_per_group or nn < plan.min_per_group or t.diff_confirmed["ci"] is None:
        reasons.append(f"too few labels: {nc} confirmed and {nn} neutral; the plan needs "
                       f"{plan.min_per_group} of each")
        t.conclusion = "inconclusive"
        return
    lo, hi = t.diff_confirmed["ci"]
    if hi < plan.min_effect:
        reasons.append(f"confirmed minus neutral is at most {hi:+.2%} per idea (95% interval "
                       f"[{lo:+.2%}, {hi:+.2%}]), below the smallest useful effect, "
                       f"{plan.min_effect:+.2%}")
        t.conclusion = "negative"
        return
    dxm = t.diff_contradicted["mean"]
    contradicted_ok = dxm is None or dxm <= 0
    padj = t.p_adjusted
    signif = padj is not None and padj < plan.alpha
    stable = all(s["diff"] is not None and s["diff"] > 0 for s in t.subperiods + t.regimes)
    if lo > 0 and signif and contradicted_ok and stable:
        reasons.append(f"confirmed beat neutral by {t.diff_confirmed['mean']:+.2%} per idea, "
                       f"interval [{lo:+.2%}, {hi:+.2%}], adjusted p = {padj:.4f}, in both "
                       "halves of the sample and in calm and volatile markets")
        t.conclusion = "positive"
        return
    if lo > 0 and signif and not stable:
        reasons.append("an effect shows overall but not in every subperiod or regime: fragile")
    if not signif:
        shown = f"{padj:.3f}" if padj is not None else "n/a"
        reasons.append(f"not significant once every rule tried is counted (adjusted p = "
                       f"{shown})")
    if not contradicted_ok:
        reasons.append("contradicted ideas did better than neutral ones")
    if lo <= 0:
        reasons.append(f"the 95% interval for confirmed minus neutral includes zero "
                       f"[{lo:+.2%}, {hi:+.2%}]")
    t.conclusion = "inconclusive"


def evaluate_overlay(rows: list[dict[str, Any]], *, rules_tried: int,
                     plan: EvalPlan = EvalPlan()) -> list[TestResult]:
    """The pooled test first, then one test per rule, under one Holm correction."""
    rng = np.random.default_rng(plan.seed)
    keys = sorted({k for r in rows for k in r["labels"] if k != "none"})
    tests = [test_items(POOLED, pooled_items(rows), None, plan, rng)]
    for key in keys:
        items, epoch = rule_items(rows, key)
        tests.append(test_items(key, items, epoch, plan, rng))
    adj = holm([t.p_value for t in tests], rules_tried + 1)
    for t, a in zip(tests, adj, strict=True):
        t.p_adjusted = a
        conclude(t, plan)
    return tests


# ---------------------------------------------------------------- base layer
@dataclass
class BaseRecord:
    n_ideas: int
    n_traded: int
    mean_excess: float | None
    ci: tuple[float, float] | None
    hit_rate: float | None
    verdict: str
    max_drawdown: float | None
    has_edge: bool


def base_track_record(rows: list[dict[str, Any]], plan: EvalPlan = EvalPlan(),
                      book_fraction: float = 0.1) -> BaseRecord:
    done = [r for r in rows if r["outcome"] is not None]
    items = [Item("all", float(r["outcome"]["excess_return"]), r["decision_time"],
                  float(r["outcome"]["benchmark_return"])) for r in done]
    rng = np.random.default_rng(plan.seed)
    st = group_stats(items, rng, plan.n_boot)
    edge = False
    if st.n < plan.min_per_group or st.ci is None:
        verdict = "too few outcomes to judge the base layer yet"
    elif st.ci[0] > 0:
        verdict = "beats the benchmark after costs"
        edge = True
    elif st.ci[1] < 0:
        verdict = "trails the benchmark after costs"
    else:
        verdict = "shows no edge over the benchmark after costs (the interval includes zero)"
    traded = [r for r in done if r["outcome"].get("traded")]
    x = np.array([i.x for i in items])
    return BaseRecord(st.n, len(traded), st.mean, st.ci,
                      float((x > 0).mean()) if len(x) else None, verdict,
                      max_drawdown(traded, book_fraction), edge)


def max_drawdown(traded_rows: list[dict[str, Any]], book_fraction: float = 0.1) -> float | None:
    """Peak-to-trough fall of the paper book, applying each traded outcome at its exit.

    Each position is ``book_fraction`` of the book (one over the most open positions
    the mandate allows), so a trade's return moves the book by return times fraction.
    """
    if not traded_rows:
        return None
    seq = sorted(traded_rows, key=lambda r: r["outcome"]["price_times"][-1])
    eq, peak, mdd = 1.0, 1.0, 0.0
    for r in seq:
        eq *= 1 + float(r["outcome"]["return"]) * book_fraction
        peak = max(peak, eq)
        mdd = max(mdd, 1 - eq / peak)
    return mdd


def summarise_labels(rows: list[dict[str, Any]]) -> dict[str, int]:
    out: dict[str, int] = {}
    for r in rows:
        for lab in r["labels"].values():
            out[lab["label"]] = out.get(lab["label"], 0) + 1
    return out


def holdout_split(rows: list[dict[str, Any]], fraction: float = 0.3):
    """Split by decision time: the last ``fraction`` is the holdout, opened once."""
    rows = sorted(rows, key=lambda r: parse_iso(r["decision_time"]))
    k = math.floor(len(rows) * (1 - fraction))
    return rows[:k], rows[k:]
