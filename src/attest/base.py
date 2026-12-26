"""The base-idea layer: ranked ideas from ordinary, well-understood factor methods.

Inputs are read from the evidence store point-in-time, like everything else:

* prices (daily closes, unadjusted, plus split and dividend events when the feed has them)
* fundamentals (earnings yield from figures dated by when they were filed)

Factors, each a cross-sectional z-score at the decision time:

* ``momentum_12_1``  return from 12 months to 1 month before the decision
* ``low_vol_63``     minus the standard deviation of the last 63 daily returns
* ``value_ey``       earnings yield, if fundamentals are available

Two models:

* ``composite``: the plain average of the factor z-scores. Nothing is fitted, so it
  may run on data whose license forbids training a model (``no_ml_training``).
* ``ridge``: a walk-forward ridge regression of forward returns on the factors,
  refit at each decision on past data only. Refused for any price feed that carries
  the ``no_ml_training`` constraint.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any

import numpy as np
import pandas as pd

from attest.core import InvariantViolation
from attest.registry import Registry
from attest.store import EvidenceStore, ReadMode

FACTORS = ("momentum_12_1", "low_vol_63", "value_ey")


@dataclass
class Panel:
    """Prices known at one decision time. ``returns`` already include splits and dividends."""

    close: pd.DataFrame  # index: trading date, columns: ticker
    returns: pd.DataFrame
    volume: pd.DataFrame
    as_of: datetime
    feeds: list[str]
    record_count: int
    flags: dict[str, int] = field(default_factory=dict)


def load_panel(store: EvidenceStore, feed_id: str, *, as_of: datetime,
               mode: ReadMode = "observed", tickers: list[str] | None = None,
               lookback_days: int = 420) -> Panel:
    recs = store.query(as_of=as_of, mode=mode, feed_id=feed_id, entity_type="ticker",
                       start=as_of - timedelta(days=lookback_days))
    bars: dict[tuple[date, str], tuple[float, float]] = {}
    splits: dict[tuple[date, str], float] = {}
    divs: dict[tuple[date, str], float] = defaultdict(float)
    flags: dict[str, int] = defaultdict(int)
    for r in recs:
        for f in r.quality_flags:
            flags[f] += 1
        p = r.payload
        if tickers and r.entity_id not in tickers:
            continue
        kind = p.get("kind")
        if kind == "splits":
            if p.get("split_from") and p.get("split_to"):
                d = date.fromisoformat(p["execution_date"])
                splits[(d, r.entity_id)] = float(p["split_to"]) / float(p["split_from"])
        elif kind == "dividends":
            if (p.get("currency") or "USD") == "USD" and p.get("cash_amount"):
                d = date.fromisoformat(p["ex_dividend_date"])
                divs[(d, r.entity_id)] += float(p["cash_amount"])
        elif p.get("c") is not None:
            bars[(date.fromisoformat(p["date"]), r.entity_id)] = (float(p["c"]),
                                                                 float(p.get("v") or 0))
    if not bars:
        empty = pd.DataFrame()
        return Panel(empty, empty, empty, as_of, [feed_id], len(recs), dict(flags))
    idx = pd.MultiIndex.from_tuples(list(bars), names=["date", "ticker"])
    vals = np.array(list(bars.values()))
    df = pd.DataFrame(vals, index=idx, columns=["c", "v"])
    close = df["c"].unstack("ticker").sort_index()
    volume = df["v"].unstack("ticker").sort_index()
    ratio = pd.DataFrame(1.0, index=close.index, columns=close.columns)
    cash = pd.DataFrame(0.0, index=close.index, columns=close.columns)
    for (d, t), x in splits.items():
        if d in ratio.index and t in ratio.columns:
            ratio.loc[d, t] = x
    for (d, t), x in divs.items():
        if d in cash.index and t in cash.columns:
            cash.loc[d, t] = x
    returns = (close * ratio + cash) / close.shift(1) - 1
    return Panel(close, returns.iloc[1:], volume, as_of, [feed_id], len(recs), dict(flags))


def load_earnings_yield(store: EvidenceStore, feed_id: str, panel: Panel, *,
                        mode: ReadMode = "observed") -> pd.Series:
    """Latest known earnings yield per ticker at the decision time.

    Synthetic feeds carry ``earnings_yield`` directly. SEC company facts give the
    latest annual net income and shares outstanding, valued at the last close.
    """
    recs = store.query(as_of=panel.as_of, mode=mode, feed_id=feed_id, entity_type="company",
                       start=panel.as_of - timedelta(days=800))
    latest: dict[str, dict[str, Any]] = defaultdict(dict)
    for r in sorted(recs, key=lambda r: (r.payload.get("filed") or "", r.event_time)):
        p = r.payload
        if "earnings_yield" in p:
            latest[r.entity_id]["ey"] = float(p["earnings_yield"])
        elif p.get("concept") == "NetIncomeLoss" and p.get("fp") == "FY" and \
                str(p.get("form", "")).startswith("10-K"):
            latest[r.entity_id]["ni"] = float(p["value"])
        elif p.get("concept") == "EntityCommonStockSharesOutstanding":
            latest[r.entity_id]["shares"] = float(p["value"])
    out = {}
    last_close = panel.close.ffill().iloc[-1] if not panel.close.empty else pd.Series(dtype=float)
    for t, d in latest.items():
        if "ey" in d:
            out[t] = d["ey"]
        elif "ni" in d and d.get("shares") and t in last_close and last_close[t] > 0:
            out[t] = d["ni"] / (d["shares"] * last_close[t])
    return pd.Series(out, dtype=float)


def _z(s: pd.Series) -> pd.Series:
    s = s.replace([np.inf, -np.inf], np.nan).dropna()
    if len(s) < 3 or s.std(ddof=0) == 0:
        return pd.Series(dtype=float)
    z = (s - s.mean()) / s.std(ddof=0)
    return z.clip(-3, 3)


def factor_scores(panel: Panel, ey: pd.Series | None = None) -> pd.DataFrame:
    r = panel.returns
    if len(r) < 252:
        raise InvariantViolation(
            f"need 252 trading days of returns for 12-1 momentum, have {len(r)}")
    growth = (1 + r.fillna(0))
    mom = growth.iloc[-252:-21].prod() - 1
    vol = -r.iloc[-63:].std()
    cols = {"momentum_12_1": _z(mom), "low_vol_63": _z(vol)}
    if ey is not None and len(ey):
        cols["value_ey"] = _z(ey)
    df = pd.DataFrame(cols)
    # Require a full return history for momentum: no score from a partial window.
    complete = r.iloc[-252:].notna().sum() >= 240
    return df[df.index.isin(complete[complete].index)]


def composite(scores: pd.DataFrame) -> pd.Series:
    return scores.mean(axis=1, skipna=True).dropna()


def ridge_scores(history: list[tuple[pd.DataFrame, pd.Series]], now: pd.DataFrame,
                 alpha: float = 1.0) -> pd.Series:
    """Fit forward returns on past factor rows only, then score today's rows."""
    xs, ys = [], []
    for f, fwd in history:
        j = f.join(fwd.rename("y"), how="inner").dropna()
        if len(j):
            xs.append(j[list(f.columns)].to_numpy())
            ys.append(j["y"].to_numpy())
    if not xs:
        return composite(now)
    X, y = np.vstack(xs), np.concatenate(ys)
    X1 = np.hstack([np.ones((len(X), 1)), X])
    reg = alpha * np.eye(X1.shape[1])
    reg[0, 0] = 0
    beta = np.linalg.solve(X1.T @ X1 + reg, X1.T @ y)
    now = now.fillna(0)
    return pd.Series(np.hstack([np.ones((len(now), 1)), now.to_numpy()]) @ beta, index=now.index)


def check_model_allowed(model: str, registry: Registry, feeds: list[str]) -> None:
    if model == "composite":
        return
    for f in feeds:
        if "no_ml_training" in registry.get(f).constraints:
            raise InvariantViolation(
                f"model {model!r} fits on data, and {f}'s license forbids training a model "
                "on it. Use the composite model.")


@dataclass
class RankedIdea:
    ticker: str
    direction: str
    score: float
    rank: int
    factors: dict[str, float]


def rank(scores: pd.DataFrame, combined: pd.Series, *, top_n: int,
         allow_short: bool = False) -> list[RankedIdea]:
    ordered = combined.sort_values(ascending=False)
    out = []
    for i, (t, s) in enumerate(ordered.head(top_n).items(), start=1):
        out.append(RankedIdea(t, "long", float(s), i, {k: float(v) for k, v in
                                                        scores.loc[t].dropna().items()}))
    if allow_short:
        for i, (t, s) in enumerate(ordered.tail(top_n)[::-1].items(), start=1):
            out.append(RankedIdea(t, "short", float(s), i, {k: float(v) for k, v in
                                                             scores.loc[t].dropna().items()}))
    return out
