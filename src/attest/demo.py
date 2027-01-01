"""A synthetic world to run the whole method end to end, with a known answer.

Nothing here is market data. Tickers are invented (``SYN-A01``...), every feed is a
``synthetic_*`` feed, the store and ledger run on a simulated clock and are marked
synthetic, and every report says so on its first line.

Why it exists: a method is only trustworthy if it gives the right answer when the
answer is known. The generator plants an effect of chosen size between activity
counts and later returns (``effect``; zero by default) and the evaluation must:

* find no useful effect when none was planted (``effect = 0``), and
* report a positive result when a large one was planted.

The simulation walks the clock forward one day at a time. Prices for a day are
ingested after that day's close, activity counts the next morning, fundamentals
40 days after the quarter they describe. Ideas are decided on those observed
records only, so the demo exercises the same point-in-time rules as a real book.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import numpy as np

from attest import monitor
from attest.books import create_book, register_rule
from attest.core import SimulatedClock, hash_obj, iso
from attest.evaluate import EvalPlan
from attest.ledger import Ledger
from attest.paper import BookConfig, CostModel, close_time, decide, settle
from attest.registry import Registry, load_registry
from attest.store import EvidenceStore, NewRecord

TRADE_TYPES = ("airline", "energy_producer", "tanker_shipping", "agricultural_exporter")


@dataclass(frozen=True)
class DemoParams:
    seed: int = 11
    years: float = 5.0
    tickers_per_type: int = 10
    #: Daily return per unit of (lagged) demand. 0 means the overlay has nothing to find.
    effect: float = 0.0
    #: Daily drift per unit of slow "quality", which momentum can pick up.
    base_edge: float = 0.0008
    start: date = date(2019, 1, 7)
    rebalance_every_days: int = 28
    outage_days: int = 12


@dataclass
class DemoResult:
    data_dir: Path
    book_id: str
    ideas: int
    outcomes: int
    params: DemoParams


def _tickers(p: DemoParams) -> dict[str, str]:
    out = {}
    for i, tt in enumerate(TRADE_TYPES):
        for j in range(p.tickers_per_type):
            out[f"SYN-{'ABCD'[i]}{j + 1:02d}"] = tt
    return out


DEMO_RULE_TEMPLATE = {
    "version": 1, "feed": "synthetic_activity",
    "entity_link": {"field": "entity_id", "same_as_ticker": True,
                    "public_basis": "synthetic: each invented company has its own counter"},
    "measure": "sum_payload", "window_days": 28,
    "baseline": {"kind": "own_history", "windows": 8},
    "threshold": {"z": 1.0}, "direction": "higher_supports_long",
    "exclude_flags": [],
}


def demo_mandate(book_id: str) -> dict:
    return {
        "book_id": book_id, "name": "Synthetic demo book (invented data)",
        "benchmark": "equal-weight synthetic universe",
        "limits": {"max_position_pct": 10, "max_sector_pct": 40, "max_drawdown_pct": 20,
                   "holding_days": 20, "max_open_positions": 10},
        "allowed_feeds": ["synthetic_prices", "synthetic_fundamentals", "synthetic_activity"],
        "evaluation_plan": {"min_per_group": 30, "min_effect": 0.005, "alpha": 0.05},
        "kill_rules": {"max_silence_hours": 48, "max_quality_incidents": 3,
                       "judge_overlay_after_trades": 200, "retire_min_per_group": 30},
    }


def run_demo(data_dir: Path, params: DemoParams = DemoParams(), *,
             progress=None) -> DemoResult:
    data_dir = Path(data_dir)
    if (data_dir / "evidence.sqlite").exists() or (data_dir / "ledger.sqlite").exists():
        raise FileExistsError(f"{data_dir} already holds a store; pick an empty directory")
    rng = np.random.default_rng(params.seed)
    tickers = _tickers(params)
    names = list(tickers)
    n = len(names)
    clock = SimulatedClock(datetime.combine(params.start - timedelta(days=1),
                                            datetime.min.time(), tzinfo=UTC))
    store = EvidenceStore(data_dir, clock=clock)
    registry: Registry = load_registry()
    ledger = Ledger(data_dir / "ledger.sqlite", clock=clock, feed_roles=registry.role)
    book_id = "demo"
    mandate = demo_mandate(book_id)
    create_book(ledger, mandate, synthetic=True)
    ledger.append(book_id, "golive_criteria", {"criteria": [
        {"metric": "min_closed_paper_trades", "op": ">=", "value": 200},
        {"metric": "min_labels_per_group", "op": ">=", "value": 30},
        {"metric": "base_excess_return_after_costs_ci_low", "op": ">", "value": 0},
        {"metric": "confirmed_minus_neutral_ci_low", "op": ">", "value": 0},
        {"metric": "max_drawdown", "op": "<=", "value": 0.20},
    ], "note": "synthetic demo; this book can never go live"})
    for tt in TRADE_TYPES:
        register_rule(ledger, book_id, {**DEMO_RULE_TEMPLATE,
                                        "rule_id": f"{tt}_activity_28d", "trade_type": tt})
    cfg = BookConfig(book_id=book_id, price_feed="synthetic_prices",
                     fundamentals_feed="synthetic_fundamentals", trade_types=tickers,
                     top_n=8, holding_days=20, max_open_positions=10,
                     max_position_pct=mandate["limits"]["max_position_pct"],
                     max_sector_pct=mandate["limits"]["max_sector_pct"],
                     costs=CostModel())

    policy = monitor.KillPolicy.from_mandate(mandate)
    plan = EvalPlan.from_mandate(mandate)
    silence = {f: policy.silence_limit(f) for f in ("synthetic_activity",)}

    # ---- latent world -------------------------------------------------------------
    total_days = int(params.years * 365)
    days = [params.start + timedelta(days=i) for i in range(total_days)]
    demand = np.zeros(n)
    quality = rng.normal(0, 1, n)
    vol = rng.uniform(0.012, 0.03, n)
    price = rng.uniform(20, 120, n)
    adv_shares = rng.uniform(2e5, 2e6, n)
    lag = 21  # trading days between demand and the price response
    demand_hist: list[np.ndarray] = []
    outage_start = params.start + timedelta(days=int(total_days * 0.55))
    outage = (outage_start, outage_start + timedelta(days=params.outage_days))
    terms = {f: registry.get(f).terms_ref for f in
             ("synthetic_prices", "synthetic_activity", "synthetic_fundamentals")}
    next_rebalance = params.start + timedelta(days=400)
    ideas = 0

    def ingest(feed: str, recs: list[NewRecord], body: dict) -> None:
        raw = store.put_raw(feed, "generated", {"demo_seed": params.seed},
                            hash_obj(body).encode(), terms_ref=terms[feed])
        store.add_records(feed, "attest.demo", recs, raw_ids=[raw.raw_id],
                          parser="synthetic@1", terms_ref=terms[feed])

    for d in days:
        weekday = d.weekday()
        demand = 0.97 * demand + rng.normal(0, np.sqrt(1 - 0.97 ** 2), n)
        quality = 0.999 * quality + rng.normal(0, 0.045, n)
        day0 = datetime.combine(d, datetime.min.time(), tzinfo=UTC)

        # 14:00 UTC: fundamentals for the quarter that ended 40 days ago are "filed".
        q_end = _quarter_end_published_on(d)
        if q_end is not None:
            clock.set(day0 + timedelta(hours=14))
            ey = 0.06 + 0.01 * quality + rng.normal(0, 0.01, n)
            ingest("synthetic_fundamentals", [
                NewRecord(record_key=f"{t}:{q_end.isoformat()}",
                          event_time=datetime.combine(q_end, datetime.min.time(), tzinfo=UTC),
                          payload={"earnings_yield": float(e), "filed": d.isoformat()},
                          entity_type="company", entity_id=t)
                for t, e in zip(names, ey, strict=True)], {"q": q_end.isoformat()})

        if weekday < 5:
            # An hour after the close: that day's prices arrive.
            demand_hist.append(demand.copy())
            lagged = demand_hist[-lag] if len(demand_hist) > lag else np.zeros(n)
            market = rng.normal(0.0003, 0.009)
            r = market + params.base_edge * quality + params.effect * lagged + \
                rng.normal(0, 1, n) * vol
            price = price * (1 + r)
            vols = adv_shares * rng.lognormal(0, 0.3, n)
            clock.set(close_time(d) + timedelta(hours=1))
            ingest("synthetic_prices", [
                NewRecord(record_key=f"{t}:{d.isoformat()}", event_time=close_time(d),
                          payload={"ticker": t, "date": d.isoformat(), "c": float(px),
                                   "v": float(v)}, entity_type="ticker", entity_id=t)
                for t, px, v in zip(names, price, vols, strict=True)], {"d": d.isoformat()})
            if d >= next_rebalance:
                clock.set(close_time(d) + timedelta(hours=2) - timedelta(minutes=5))
                monitor.apply(ledger, book_id, monitor.check(
                    store, registry, ledger, book_id, now=clock.now(), policy=policy,
                    plan=plan, max_open_positions=cfg.max_open_positions))
                clock.set(close_time(d) + timedelta(hours=2))
                written = decide(store, registry, ledger, cfg, decision_time=clock.now(),
                                 max_silence=silence)
                ideas += len(written)
                next_rebalance = d + timedelta(days=params.rebalance_every_days)
                if progress:
                    progress(d, ideas)
            if weekday == 4:
                clock.set(close_time(d) + timedelta(hours=3))
                settle(store, ledger, cfg, now=clock.now())

        # Next morning, 06:00 UTC: activity counts for day d, unless the collector is down.
        lam = 40 * np.clip(1 + 0.35 * demand, 0.1, None) * (0.7 if weekday >= 5 else 1.0)
        counts = rng.poisson(lam)
        clock.set(day0 + timedelta(days=1, hours=6))
        if outage[0] <= d < outage[1]:
            if d == outage[0]:
                store.record_gap("synthetic_activity", day0,
                                 day0 + timedelta(days=params.outage_days),
                                 "simulated collector outage")
        else:
            ingest("synthetic_activity", [
                NewRecord(record_key=f"{t}:{d.isoformat()}", event_time=day0 + timedelta(hours=12),
                          payload={"value": int(c)}, entity_type="company", entity_id=t)
                for t, c in zip(names, counts, strict=True)], {"d": d.isoformat()})
    clock.advance(timedelta(hours=1))
    settle(store, ledger, cfg, now=clock.now())
    outcomes = len(ledger.entries(book_id, kinds=("outcome",)))
    ledger.append(book_id, "review_note", {
        "text": f"Demo run finished: seed {params.seed}, planted effect {params.effect}, "
                f"base edge {params.base_edge}, {params.years} years, at {iso(clock.now())}."})
    store.close()
    ledger.close()
    return DemoResult(data_dir, book_id, ideas, outcomes, params)


def _quarter_end_published_on(d: date) -> date | None:
    """If ``d`` is 40 days after a quarter end, return that quarter end."""
    q = d - timedelta(days=40)
    nxt = q + timedelta(days=1)
    if q.month in (3, 6, 9, 12) and nxt.month != q.month:
        return q
    return None
