"""Book operations the CLI runs: load a private book's files, decide, settle, monitor, report.

A private book lives in ``data/private/books/<book_id>/``:

    mandate.yaml      limits, allowed feeds, evaluation plan, kill rules, paper settings
    golive.yaml       go-live criteria, written once before paper trading starts
    rules/*.yaml      pre-registered overlay rules

The mandate file is checked against the hash in the ledger before every action, so
editing it without a logged ``mandate_changed`` entry stops the book.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from attest import monitor, report
from attest.books import Book, create_book, load_yaml, validate_mandate
from attest.core import InvariantViolation, hash_obj
from attest.evaluate import EvalPlan
from attest.ledger import Entry, Ledger
from attest.paper import BookConfig, CostModel, decide, settle
from attest.registry import Registry
from attest.store import EvidenceStore
from attest.workspace import Workspace


def book_dir(ws: Workspace, book_id: str) -> Path:
    return ws.private_dir / "books" / book_id


def load_mandate(ws: Workspace, book_id: str) -> dict[str, Any]:
    path = book_dir(ws, book_id) / "mandate.yaml"
    if not path.exists():
        raise InvariantViolation(f"no mandate at {path}")
    m = load_yaml(path)
    validate_mandate(m)
    if m["book_id"] != book_id:
        raise InvariantViolation(f"{path} names book {m['book_id']!r}, not {book_id!r}")
    return m


def checked_mandate(ws: Workspace, ledger: Ledger, book_id: str) -> dict[str, Any]:
    m = load_mandate(ws, book_id)
    Book(book_id, ledger).check_mandate_file(m)
    return m


def new_book(ws: Workspace, ledger: Ledger, book_id: str) -> Entry:
    return create_book(ledger, load_mandate(ws, book_id))


def change_mandate(ws: Workspace, ledger: Ledger, book_id: str, reason: str) -> Entry:
    m = load_mandate(ws, book_id)
    Book(book_id, ledger).created()
    if not reason:
        raise InvariantViolation("a mandate change needs a reason")
    return ledger.append(book_id, "mandate_changed", {"mandate_sha256": hash_obj(m),
                                                      "reason": reason})


def book_config(mandate: dict[str, Any]) -> BookConfig:
    p = mandate.get("paper")
    if not p:
        raise InvariantViolation("the mandate has no `paper` block (price_feed, universe)")
    lim = mandate["limits"]
    costs = CostModel(**(p.get("costs") or {}))
    return BookConfig(book_id=mandate["book_id"], price_feed=p["price_feed"],
                      fundamentals_feed=p.get("fundamentals_feed"),
                      trade_types=dict(p["universe"]), top_n=int(p.get("top_n", 5)),
                      allow_short=bool(p.get("allow_short", False)),
                      holding_days=int(lim["holding_days"]),
                      max_open_positions=int(lim["max_open_positions"]),
                      position_notional=float(p.get("position_notional", 10_000)),
                      max_position_pct=float(lim.get("max_position_pct", 100)),
                      max_sector_pct=float(lim.get("max_sector_pct", 100)),
                      model=p.get("model", "composite"), costs=costs)


def _check_feeds_allowed(mandate: dict[str, Any], cfg: BookConfig) -> None:
    allowed = set(mandate["allowed_feeds"])
    used = {cfg.price_feed} | ({cfg.fundamentals_feed} if cfg.fundamentals_feed else set())
    if used - allowed:
        raise InvariantViolation(f"feeds not allowed by the mandate: {sorted(used - allowed)}")


@dataclass
class BookContext:
    mandate: dict[str, Any]
    cfg: BookConfig
    plan: EvalPlan
    policy: monitor.KillPolicy


def context(ws: Workspace, ledger: Ledger, book_id: str) -> BookContext:
    m = checked_mandate(ws, ledger, book_id)
    cfg = book_config(m)
    _check_feeds_allowed(m, cfg)
    return BookContext(m, cfg, EvalPlan.from_mandate(m), monitor.KillPolicy.from_mandate(m))


def run_monitor(store: EvidenceStore, registry: Registry, ledger: Ledger, ctx: BookContext,
                now: datetime, apply: bool) -> list[monitor.Finding]:
    found = monitor.check(store, registry, ledger, ctx.cfg.book_id, now=now,
                          policy=ctx.policy, plan=ctx.plan,
                          max_open_positions=ctx.cfg.max_open_positions)
    if apply:
        monitor.apply(ledger, ctx.cfg.book_id, found)
    return found


def run_decide(store: EvidenceStore, registry: Registry, ledger: Ledger, ctx: BookContext,
               now: datetime) -> list[Entry]:
    """Kill rules first, then ideas, labels and decisions."""
    run_monitor(store, registry, ledger, ctx, now - timedelta(seconds=1), apply=True)
    feeds = {e.body["feed"] for e in ledger.active_rules(ctx.cfg.book_id, at=now).values()}
    silence = {f: ctx.policy.silence_limit(f) for f in feeds}
    return decide(store, registry, ledger, ctx.cfg, decision_time=now, max_silence=silence)


def run_settle(store: EvidenceStore, ledger: Ledger, ctx: BookContext, now: datetime) -> int:
    return settle(store, ledger, ctx.cfg, now=now)


def write_report(ws: Workspace, r: report.Report, ledger: Ledger | None = None,
                 publish: bool = False) -> tuple[Path, Path]:
    out = ws.reports_dir / r.book_id
    out.mkdir(parents=True, exist_ok=True)
    stem = f"{r.generated_at:%Y-%m-%d}-{r.kind}"
    md, htm = out / f"{stem}.md", out / f"{stem}.html"
    md.write_text(report.to_markdown(r), "utf-8")
    htm.write_text(report.to_html(r), "utf-8")
    if publish:
        if ledger is None:
            raise ValueError("publishing a report needs the ledger")
        ledger.append(r.book_id, "report_published", {"kind": r.kind,
                                                      "report_sha256": r.body_hash(),
                                                      "file": md.name})
    return md, htm
