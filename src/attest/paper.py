"""Paper trading: ideas, labels, decisions, simulated fills, outcomes. No orders, ever.

``decide`` runs at a decision time: rank base ideas, write each to the ledger, label
it with the overlay, then enter or skip it (skips are logged with a reason).
``settle`` runs later: once the needed closes are known, it writes the simulated
fill, the exit and the outcome, with costs, next to the benchmark.

Fills are simulated at the first close on or after the judgment start (the next
trading day after the decision), plus slippage. Costs: commission, half the spread,
market impact that grows with size over average daily volume, and borrow for shorts.
"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd

from attest import base as base_layer
from attest import switches
from attest.core import InvariantViolation, iso, new_id, parse_iso
from attest.ledger import Entry, Ledger
from attest.overlay import label_idea
from attest.registry import Registry
from attest.store import EvidenceStore

NY = ZoneInfo("America/New_York")


@dataclass(frozen=True)
class CostModel:
    commission_bps: float = 1.0
    half_spread_bps: float = 5.0
    slippage_bps: float = 2.0
    #: impact in bps = impact_coef * 10,000 * sqrt(notional / average daily dollar volume)
    impact_coef: float = 0.01
    borrow_bps_per_year: float = 50.0

    def round_trip(self, *, notional: float, adv_notional: float, side: str,
                   holding_days: int) -> dict[str, float]:
        part = notional / adv_notional if adv_notional > 0 else 1.0
        impact = self.impact_coef * 1e4 * math.sqrt(max(part, 0.0))
        one_way = self.commission_bps + self.half_spread_bps + self.slippage_bps + impact
        borrow = self.borrow_bps_per_year * holding_days / 252 if side == "short" else 0.0
        return {"one_way_bps": one_way, "impact_bps": impact, "borrow_bps": borrow,
                "total_bps": 2 * one_way + borrow, "participation": part}


def close_time(d: date) -> datetime:
    return datetime.combine(d, time(16, 0), tzinfo=NY).astimezone(UTC)


def judgment_start(last_day: date, decision_time: datetime) -> datetime:
    """The first weekday close after both the last price used and the decision.

    The next close after the last bar is usually right, but not when the newest bar is
    not in the store yet (Massive serves a day from 8:15 PM ET) or the decision runs
    late: that close has already passed, and an idea may never be judged on a price
    that existed when it was written.
    """
    d = next_weekday(last_day)
    while close_time(d) <= decision_time:
        d = next_weekday(d)
    return close_time(d)


def next_weekday(d: date) -> date:
    d = d + timedelta(days=1)
    while d.weekday() >= 5:
        d += timedelta(days=1)
    return d


@dataclass
class BookConfig:
    book_id: str
    price_feed: str
    fundamentals_feed: str | None
    trade_types: dict[str, str]
    top_n: int = 5
    allow_short: bool = False
    holding_days: int = 21
    max_open_positions: int = 10
    position_notional: float = 10_000.0
    #: each open position is an equal 1/max_open_positions share of the paper book
    max_position_pct: float = 100.0
    #: share of the book one trade type may hold (the engine's sectors are trade types)
    max_sector_pct: float = 100.0
    model: str = "composite"
    costs: CostModel = CostModel()

    @property
    def universe(self) -> list[str]:
        return sorted(self.trade_types)

    @property
    def position_pct(self) -> float:
        return 100.0 / self.max_open_positions

    def __post_init__(self) -> None:
        if self.position_pct > self.max_position_pct + 1e-9:
            raise InvariantViolation(
                f"{self.max_open_positions} equal positions are {self.position_pct:.1f}% each, "
                f"above the mandate's max_position_pct {self.max_position_pct}")

    def max_per_trade_type(self) -> int:
        return int(self.max_sector_pct / self.position_pct + 1e-9)


def _input_feeds(cfg: BookConfig) -> list[str]:
    return [cfg.price_feed] + ([cfg.fundamentals_feed] if cfg.fundamentals_feed else [])


def open_positions(ledger: Ledger, book_id: str) -> set[str]:
    entered = {e.body["idea_id"] for e in ledger.entries(book_id, kinds=("decision",))
               if e.body["action"] == "entered"}
    done = {e.body["idea_id"] for e in ledger.entries(book_id, kinds=("outcome",))}
    return entered - done


def paused(ledger: Ledger, book_id: str) -> str | None:
    """Why new paper trades are paused, or None."""
    return switches.state(ledger, book_id).trades_paused


def overlay_frozen(ledger: Ledger, book_id: str) -> bool:
    return switches.state(ledger, book_id).overlay_frozen is not None


def decide(store: EvidenceStore, registry: Registry, ledger: Ledger, cfg: BookConfig, *,
           decision_time: datetime, mode: str = "observed",
           max_silence: dict[str, timedelta] | None = None) -> list[Entry]:
    """Rank, write ideas, label them, then enter or skip each one."""
    base_layer.check_model_allowed(cfg.model, registry, _input_feeds(cfg))
    panel = base_layer.load_panel(store, cfg.price_feed, as_of=decision_time,
                                  tickers=cfg.universe)
    ey = None
    if cfg.fundamentals_feed:
        ey = base_layer.load_earnings_yield(store, cfg.fundamentals_feed, panel)
    scores = base_layer.factor_scores(panel, ey)
    combined = base_layer.composite(scores)
    ideas = base_layer.rank(scores, combined, top_n=cfg.top_n, allow_short=cfg.allow_short)
    last_day = panel.close.index[-1]
    judgment = judgment_start(last_day, decision_time)
    model_version = f"{cfg.model}@1:{'+'.join(scores.columns)}"
    st = switches.state(ledger, cfg.book_id)
    stop = st.trades_paused
    frozen = st.overlay_frozen is not None
    blocked = st.blocked_feeds()
    held = open_positions(ledger, cfg.book_id)
    held_types = {e.body["idea_id"]: e.body["trade_type"]
                  for e in ledger.entries(cfg.book_id, kinds=("idea",))}
    written = []
    for it in ideas:
        idea = ledger.append(cfg.book_id, "idea", {
            "idea_id": new_id("idea"), "ticker": it.ticker, "direction": it.direction,
            "base_score": it.score, "rank": it.rank, "model_version": model_version,
            "factors": it.factors, "decision_time": iso(decision_time),
            "inputs_as_of": iso(decision_time), "last_price_date": last_day.isoformat(),
            "judgment_start": iso(judgment),
            "trade_type": cfg.trade_types.get(it.ticker, "unclassified"),
            "input_feeds": _input_feeds(cfg), "universe_size": len(combined),
        })
        written.append(idea)
        label_idea(store, registry, ledger, cfg.book_id, idea, frozen=frozen,
                   max_silence=max_silence, blocked_feeds=blocked)
        if stop:
            action, reason = "skipped", f"new paper trades paused: {stop}"
        elif len(held) >= cfg.max_open_positions:
            action, reason = "skipped", "max open positions reached"
        elif sum(1 for i in held if held_types.get(i) == idea.body["trade_type"]) \
                >= cfg.max_per_trade_type():
            action, reason = "skipped", (
                f"sector limit: {idea.body['trade_type']} already holds "
                f"{cfg.max_per_trade_type()} positions ({cfg.max_sector_pct:g}% of the book)")
        else:
            action, reason = "entered", f"base rank {it.rank}"
            held.add(idea.body["idea_id"])
        held_types[idea.body["idea_id"]] = idea.body["trade_type"]
        ledger.append(cfg.book_id, "decision", {"idea_id": idea.body["idea_id"],
                                                "action": action, "reason": reason})
    return written


def settle(store: EvidenceStore, ledger: Ledger, cfg: BookConfig, *, now: datetime) -> int:
    """Write fills, exits and outcomes for entered ideas whose prices are now known."""
    entered = {e.body["idea_id"] for e in ledger.entries(cfg.book_id, kinds=("decision",))
               if e.body["action"] == "entered"}
    filled = {e.body["idea_id"]: e for e in ledger.entries(cfg.book_id, kinds=("paper_entry",))}
    done = {e.body["idea_id"] for e in ledger.entries(cfg.book_id, kinds=("outcome",))}
    # Every idea gets an outcome, traded or not, so labels can be compared on the same
    # base ideas; only entered ones get simulated fills.
    all_ideas = [e.body["idea_id"] for e in ledger.entries(cfg.book_id, kinds=("idea",))]
    pending = [i for i in all_ideas if i not in done]
    if not pending:
        return 0
    panel = base_layer.load_panel(store, cfg.price_feed, as_of=now, tickers=cfg.universe,
                                  lookback_days=400)
    if panel.close.empty:
        return 0
    days = list(panel.close.index)
    n = 0
    for idea_id in pending:
        idea = ledger.idea(cfg.book_id, idea_id)
        t = idea.body["ticker"]
        js = parse_iso(idea.body["judgment_start"]).astimezone(NY).date()
        after = [d for d in days if d >= js]
        if not after or t not in panel.close.columns:
            continue
        d_in = after[0]
        if pd.isna(panel.close.at[d_in, t]):
            continue
        side = idea.body["direction"]
        adv = float((panel.close[t] * panel.volume[t]).iloc[-21:].mean() or 0)
        traded = idea_id in entered
        c = cfg.costs.round_trip(notional=cfg.position_notional, adv_notional=adv,
                                 side=side, holding_days=cfg.holding_days)
        if traded and idea_id not in filled:
            px = float(panel.close.at[d_in, t])
            slip = px * cfg.costs.slippage_bps / 1e4 * (1 if side == "long" else -1)
            filled[idea_id] = ledger.append(cfg.book_id, "paper_entry", {
                "idea_id": idea_id, "simulated": True, "fill_time": iso(close_time(d_in)),
                "fill_price": px + slip, "side": "buy" if side == "long" else "sell_short",
                "notional": cfg.position_notional, "costs": c,
                "cost_model": asdict(cfg.costs), "fill_rule": "first close on or after the "
                "judgment start, plus slippage"})
        if len(after) <= cfg.holding_days:
            continue
        d_out = after[cfg.holding_days]
        window = panel.returns.loc[(panel.returns.index > d_in) &
                                   (panel.returns.index <= d_out)]
        if t not in window.columns or window[t].isna().any():
            continue
        gross = float((1 + window[t]).prod() - 1)
        bench = float((1 + window.mean(axis=1, skipna=True)).prod() - 1)
        sign = 1 if side == "long" else -1
        cost = (filled[idea_id].body["costs"] if traded else c)["total_bps"] / 1e4
        net = sign * gross - cost
        if traded:
            ledger.append(cfg.book_id, "paper_exit", {
                "idea_id": idea_id, "fill_time": iso(close_time(d_out)),
                "fill_price": float(panel.close.at[d_out, t])})
        ledger.append(cfg.book_id, "outcome", {
            "idea_id": idea_id, "return": net, "gross_return": sign * gross,
            "cost": cost, "benchmark_return": bench, "excess_return": net - bench,
            "holding_days": cfg.holding_days, "traded": traded,
            "price_times": [iso(close_time(d_in)), iso(close_time(d_out))],
            "benchmark": "equal-weight universe, same dates"})
        n += 1
    return n


def book_record(ledger: Ledger, book_id: str, *, sealed: bool = True) -> list[dict[str, Any]]:
    """One row per idea: base score, labels by rule, decision and outcome.

    With ``sealed`` (the default, used by reports and every read interface), outcomes
    recorded after the overlay judgment stay hidden until the holdout opens; such rows
    carry ``sealed: True`` and no outcome. The monitor reads them unsealed, because
    drawdown and data-quality protection must see every outcome.
    """
    from attest.holdout import verdict_time

    rows: dict[str, dict[str, Any]] = {}
    entries = ledger.entries(book_id)
    for e in entries:
        b = e.body
        if e.kind == "idea":
            rows[b["idea_id"]] = {"idea_id": b["idea_id"], "ticker": b["ticker"],
                                  "direction": b["direction"], "trade_type": b["trade_type"],
                                  "base_score": b["base_score"], "rank": b.get("rank"),
                                  "decision_time": b["decision_time"], "labels": {},
                                  "action": None, "outcome": None}
        elif e.kind == "label" and b["idea_id"] in rows:
            key = f"{b['rule_id']}@v{b['rule_version']}" if b.get("rule_id") else "none"
            rows[b["idea_id"]]["labels"][key] = {"label": b["label"],
                                                 "epoch": b.get("epoch"),
                                                 "recorded_at": iso(e.recorded_at)}
        elif e.kind == "decision" and b["idea_id"] in rows:
            rows[b["idea_id"]]["action"] = b["action"]
        elif e.kind == "outcome" and b["idea_id"] in rows:
            rows[b["idea_id"]]["outcome"] = b
            rows[b["idea_id"]]["outcome_recorded_at"] = iso(e.recorded_at)
    judged = verdict_time(entries)
    if sealed and judged and not any(e.kind == "holdout_opened" for e in entries):
        cut = parse_iso(judged)
        for r in rows.values():
            if r["outcome"] is not None and parse_iso(r["outcome_recorded_at"]) > cut:
                r["outcome"] = None
                r["sealed"] = True
    return list(rows.values())
