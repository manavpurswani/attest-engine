"""The ``attest`` command line. Paper trading only; every command says so."""

from __future__ import annotations

import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated

import typer
from rich.console import Console
from rich.table import Table

from attest import monitor, ops, report, switches
from attest.books import load_yaml, register_rule
from attest.core import DISCLAIMER, AttestError, SimulatedClock, parse_iso
from attest.evaluate import EvalPlan
from attest.ledger import verify_export
from attest.workspace import Workspace

app = typer.Typer(no_args_is_help=True, add_completion=False,
                  help="Research engine: base ideas, alternative-data labels, a paper ledger. "
                       + DISCLAIMER)
feeds_app = typer.Typer(no_args_is_help=True, help="The feed registry and its terms.")
store_app = typer.Typer(no_args_is_help=True, help="The evidence store.")
book_app = typer.Typer(no_args_is_help=True, help="Books: mandates, rules, go-live criteria.")
ledger_app = typer.Typer(no_args_is_help=True, help="The append-only, hash-chained ledger.")
app.add_typer(feeds_app, name="feeds")
app.add_typer(store_app, name="store")
app.add_typer(book_app, name="book")
app.add_typer(ledger_app, name="ledger")

out = Console()
err = Console(stderr=True)

DataOpt = Annotated[Path | None, typer.Option("--data", help="Data directory (default "
                                              "$ATTEST_DATA or ./data).")]


def ws_for(data: Path | None) -> Workspace:
    return Workspace(root=data.resolve()) if data else Workspace()


def now_utc() -> datetime:
    return datetime.now(UTC)


def parse_when(s: str | None) -> datetime | None:
    if not s:
        return None
    if len(s) == 10:
        return datetime.fromisoformat(s).replace(tzinfo=UTC)
    return parse_iso(s)


@app.callback()
def main() -> None:
    err.print(f"[dim]{DISCLAIMER}[/dim]")


def run() -> None:  # pragma: no cover - console entry point wrapper
    try:
        app()
    except AttestError as exc:
        err.print(f"[red]refused:[/red] {exc}")
        sys.exit(1)


# ------------------------------------------------------------------- init
@app.command()
def init(data: DataOpt = None) -> None:
    """Create the data directory, evidence store and ledger."""
    ws = ws_for(data)
    ws.root.mkdir(parents=True, exist_ok=True)
    (ws.private_dir / "books").mkdir(parents=True, exist_ok=True)
    ws.store().close()
    ws.ledger().close()
    out.print(f"Data directory ready: {ws.root}")
    out.print("Keep it out of git. Book files go in "
              f"{ws.private_dir / 'books'}/<book_id>/.")


# ------------------------------------------------------------------ feeds
@feeds_app.command("list")
def feeds_list(data: DataOpt = None) -> None:
    """Every feed with its role, terms status and the date its terms were checked."""
    reg = ws_for(data).registry()
    t = Table("Feed", "Role", "Terms", "Checked", "Collect?", box=None)
    for fid, f in sorted(reg.feeds.items()):
        try:
            reg.gate(fid)
            ok = "yes"
        except AttestError:
            ok = "no"
        t.add_row(fid, f.role, f.status, str(f.checked), ok)
    out.print(t)


@feeds_app.command("show")
def feeds_show(feed_id: str, data: DataOpt = None) -> None:
    """The registry entry for one feed, including its terms and sources."""
    reg = ws_for(data).registry()
    f = reg.feeds.get(feed_id)
    if f is None:
        raise typer.BadParameter(f"no feed {feed_id!r}")
    out.print_json(json.dumps(f.raw, default=str))
    out.print(f"terms_ref: {f.terms_ref}")


@feeds_app.command("stale")
def feeds_stale(days: int = 90, data: DataOpt = None) -> None:
    """Feeds whose terms were last read more than DAYS ago (they will not be collected)."""
    reg = ws_for(data).registry()
    stale = reg.stale(now_utc().date(), days)
    if not stale:
        out.print("No feed is overdue for a terms check.")
    for f in stale:
        out.print(f"{f.feed_id}: checked {f.checked}")


# --------------------------------------------------------------- collect
@app.command()
def collect(name: str, since: str | None = None, until: str | None = None,
            backfill: bool = False, data: DataOpt = None) -> None:
    """Run one collector once, by hand. Nothing here schedules anything."""
    from attest.collectors import COLLECTORS, env_key, run_collector

    if name not in COLLECTORS:
        raise typer.BadParameter(f"unknown collector; choose from {', '.join(COLLECTORS)}")
    ws = ws_for(data)
    reg = ws.registry()
    cls = COLLECTORS[name]
    feed = reg.feeds.get(cls.feed_id)
    key = env_key(feed.key_env if feed else None)
    c = cls(key=key, **ws.collector_options(name))
    store = ws.store()
    try:
        rep = run_collector(c, store, reg, start=parse_when(since), end=parse_when(until),
                            backfill=backfill)
    finally:
        store.close()
    colour = {"ok": "green", "partial": "yellow"}.get(rep.status, "red")
    out.print(f"[{colour}]{rep.status}[/{colour}] {rep.feed_id}: {rep.raw_count} raw "
              f"responses, {rep.records_written} records written, {rep.duplicates} unchanged, "
              f"{len(rep.gaps)} gaps")
    for e in rep.errors:
        out.print(f"  {e}")
    if rep.status in ("failed", "blocked"):
        raise typer.Exit(1)


@app.command("import-prices")
def import_prices(path: Path, feed: Annotated[str, typer.Option(help="A private base feed "
                                                                "with endpoint: file.")],
                  adjusted: Annotated[bool, typer.Option(
                      "--adjusted/--unadjusted", help="Are the closes split-adjusted?")],
                  data: DataOpt = None) -> None:
    """Load your own daily prices from CSV (date,ticker,close[,volume])."""
    from attest.collectors.csvprices import import_prices_csv

    ws = ws_for(data)
    store = ws.store()
    try:
        rep = import_prices_csv(store, ws.registry(), feed, path, adjusted=adjusted)
    finally:
        store.close()
    out.print(f"{rep.status}: {rep.rows} rows read, {rep.written} bars written, "
              f"{rep.unchanged} unchanged, {len(rep.rejected)} rejected")
    for r in rep.rejected[:20]:
        out.print(f"  {r}")
    if rep.status in ("failed", "blocked"):
        raise typer.Exit(1)


@app.command("import-scenemeter")
def import_scenemeter(path: Path, data: DataOpt = None) -> None:
    """Check a Scenemeter evidence export and load it (camera counts, quarantined)."""
    from attest.collectors.scenemeter import import_export

    ws = ws_for(data)
    store = ws.store()
    try:
        rep = import_export(store, ws.registry(), path)
    finally:
        store.close()
    out.print(f"{rep.status}: export {rep.export_id or '?'}, {rep.series} series, "
              f"{rep.points} buckets, {rep.written} records written, {rep.unchanged} "
              f"unchanged, {rep.gaps} gap buckets")
    for line in rep.problems[:30]:
        out.print(f"  refused: {line}")
    for line in rep.warnings:
        out.print(f"  warning: {line}")
    if rep.status != "ok":
        raise typer.Exit(1)


@app.command("import-parallax", hidden=True, deprecated=True)
def import_parallax(path: Path, data: DataOpt = None) -> None:
    """Old name of import-scenemeter (the lab was called parallax-lab)."""
    out.print("note: import-parallax is now import-scenemeter; the old name still works.")
    import_scenemeter(path, data)


@app.command()
def health(feed: str | None = None, limit: int = 10, data: DataOpt = None) -> None:
    """Recent collector runs and recorded gaps."""
    store = ws_for(data).store(read_only=True)
    try:
        t = Table("Started (UTC)", "Feed", "Status", "Raw", "Records", "Errors", box=None)
        for r in store.runs(feed, limit=limit):
            errs = json.loads(r["errors"] or "[]")
            t.add_row(r["started"][:16], r["feed_id"], r["status"] or "no finish",
                      str(r["raw_count"] or 0), str(r["records_written"] or 0),
                      (errs[0][:70] if errs else ""))
        out.print(t)
        gaps = store.gaps(feed)
        out.print(f"{len(gaps)} recorded gaps" + (f"; latest: {gaps[-1]['reason']}"
                                                  if gaps else ""))
    finally:
        store.close()


# ------------------------------------------------------------------ store
@store_app.command("stats")
def store_stats(data: DataOpt = None) -> None:
    """Records per feed, raw responses and disk use."""
    store = ws_for(data).store(read_only=True)
    try:
        s = store.stats()
    finally:
        store.close()
    t = Table("Feed", "Records", "First event", "Last event", "Last ingested", box=None)
    for f in s["feeds"]:
        t.add_row(f["feed_id"], str(f["records"]), f["first_event"][:10],
                  f["last_event"][:10], f["last_ingested"][:16])
    out.print(t)
    out.print(f"{s['raw_responses']} raw responses, {s['raw_bytes'] / 1e6:.1f} MB raw, "
              f"database {s['db_bytes'] / 1e6:.1f} MB, clock {s['clock']}")


@store_app.command("query")
def store_query(feed: str, as_of: str | None = None, entity: str | None = None,
                region: str | None = None, start: str | None = None, end: str | None = None,
                limit: int = 20, data: DataOpt = None) -> None:
    """Records visible at AS_OF (default now), newest version of each."""
    store = ws_for(data).store(read_only=True)
    try:
        recs = store.query(as_of=parse_when(as_of) or now_utc(), feed_id=feed,
                           entity_id=entity, region=region, start=parse_when(start),
                           end=parse_when(end), limit=limit)
    finally:
        store.close()
    for r in recs:
        out.print(json.dumps(r.to_dict(), default=str))
    out.print(f"[dim]{len(recs)} records[/dim]")


# ------------------------------------------------------------------- books
@book_app.command("create")
def book_create(book_id: str, data: DataOpt = None) -> None:
    """Register a book from data/private/books/BOOK_ID/mandate.yaml."""
    ws = ws_for(data)
    lg = ws.ledger()
    try:
        e = ops.new_book(ws, lg, book_id)
    finally:
        lg.close()
    out.print(f"Book {book_id} created; mandate hash {e.body['mandate_sha256'][:16]}")


@book_app.command("list")
def book_list(data: DataOpt = None) -> None:
    lg = ws_for(data).ledger(read_only=True)
    try:
        for b in lg.books():
            out.print(f"{b['book_id']}: {b['entries']} entries")
    finally:
        lg.close()


@book_app.command("mandate-change")
def book_mandate_change(book_id: str, reason: Annotated[str, typer.Option()],
                        data: DataOpt = None) -> None:
    """Log an edit to the mandate file. Dated now; it cannot be backdated."""
    ws = ws_for(data)
    lg = ws.ledger()
    try:
        e = ops.change_mandate(ws, lg, book_id, reason)
    finally:
        lg.close()
    out.print(f"Mandate change logged at {e.recorded_at:%Y-%m-%d %H:%M} UTC")


@book_app.command("golive")
def book_golive(book_id: str, data: DataOpt = None) -> None:
    """Write go-live criteria from golive.yaml. Once only; never edited afterwards."""
    ws = ws_for(data)
    spec = load_yaml(ops.book_dir(ws, book_id) / "golive.yaml")
    lg = ws.ledger()
    try:
        lg.append(book_id, "golive_criteria", spec)
    finally:
        lg.close()
    out.print("Go-live criteria written and dated. They cannot be changed.")


@book_app.command("rule")
def book_rule(book_id: str, rule_file: Path, private: bool = False, new_epoch: bool = False,
              data: DataOpt = None) -> None:
    """Pre-register a rule. With --private only its hash goes in the ledger."""
    ws = ws_for(data)
    lg = ws.ledger()
    try:
        ops.checked_mandate(ws, lg, book_id)
        e = register_rule(lg, book_id, load_yaml(rule_file), publish_text=not private,
                          resets_evidence=new_epoch)
    finally:
        lg.close()
    out.print(f"Registered {e.body['rule_id']} v{e.body['version']} (epoch {e.body['epoch']}); "
              f"rule hash {e.body['rule_sha256']}")


@book_app.command("exception")
def book_exception(book_id: str, feed: str, reason: Annotated[str, typer.Option()],
                   condition: Annotated[list[str], typer.Option()],
                   i_am_the_owner: Annotated[bool, typer.Option(
                       "--i-am-the-owner", help="Required: only the owner approves.")] = False,
                   data: DataOpt = None) -> None:
    """Log the owner's approval to collect a restricted feed for this book."""
    if not i_am_the_owner:
        raise typer.BadParameter("only the owner can approve; pass --i-am-the-owner")
    ws = ws_for(data)
    f = ws.registry().feeds.get(feed)
    if f is None:
        raise typer.BadParameter(f"no feed {feed!r}")
    lg = ws.ledger()
    try:
        lg.append(book_id, "feed_exception", {
            "feed": feed, "terms_ref": f.terms_ref, "approved_by": "owner",
            "approved_on": now_utc().date().isoformat(), "reason": reason,
            "conditions": list(condition), "constraints": sorted(f.constraints)})
    finally:
        lg.close()
    out.print(f"Exception for {feed} logged against terms {f.terms_ref}. If the registry's "
              "terms change, the exception lapses.")


@book_app.command("status")
def book_status(book_id: str, data: DataOpt = None) -> None:
    """Kill-switch state, rules and counts."""
    lg = ws_for(data).ledger(read_only=True)
    try:
        st = switches.state(lg, book_id)
        out.print_json(json.dumps(st.to_dict()))
        for (rid, ver), e in sorted(lg.active_rules(book_id).items()):
            out.print(f"rule {rid} v{ver}: {e.body['trade_type']} on {e.body['feed']} "
                      f"(epoch {e.body['epoch']})")
        out.print(json.dumps(report.summary_counts(lg, book_id)))
    finally:
        lg.close()


@book_app.command("lift")
def book_lift(book_id: str, action: str, review: Annotated[str, typer.Option()],
              feed: str | None = None, data: DataOpt = None) -> None:
    """Lift a protective pause (resume_trades, unfreeze_overlay, release_feed) with a review."""
    lg = ws_for(data).ledger()
    try:
        monitor.lift(lg, book_id, action, review, feed=feed)
    finally:
        lg.close()
    out.print(f"{action} logged with its review note.")


def _book_run(data: Path | None, book_id: str, step: str, apply: bool = True) -> None:
    ws = ws_for(data)
    store, lg = ws.store(), ws.ledger()
    reg = ws.registry()
    try:
        ctx = ops.context(ws, lg, book_id)
        now = now_utc()
        if step == "decide":
            ideas = ops.run_decide(store, reg, lg, ctx, now)
            from attest.names import company_names, label

            names = company_names(store, {i.body["ticker"] for i in ideas}, as_of=now)
            for i in ideas:
                out.print(f"idea {label(i.body['ticker'], names)} {i.body['direction']} rank "
                          f"{i.body['rank']} ({i.body['trade_type']})")
            out.print(f"{len(ideas)} ideas written, labelled and decided.")
        elif step == "settle":
            out.print(f"{ops.run_settle(store, lg, ctx, now)} outcomes written.")
        elif step == "monitor":
            found = ops.run_monitor(store, reg, lg, ctx, now, apply)
            for f in found:
                tag = "active" if f.active else ("written" if apply else "would write")
                out.print(f"[{tag}] {f.action}: {f.detail}")
            if not found:
                out.print("No kill rule fired.")
    finally:
        store.close()
        lg.close()


@app.command()
def decide(book_id: str, data: DataOpt = None) -> None:
    """Run kill rules, then rank base ideas, label them and log decisions."""
    _book_run(data, book_id, "decide")


@app.command()
def settle(book_id: str, data: DataOpt = None) -> None:
    """Write outcomes for ideas whose holding period has prices."""
    _book_run(data, book_id, "settle")


@app.command("monitor")
def monitor_cmd(book_id: str, dry_run: bool = False, data: DataOpt = None) -> None:
    """Check the kill rules and write what fires (or only show it with --dry-run)."""
    _book_run(data, book_id, "monitor", apply=not dry_run)


@app.command("report")
def report_cmd(book_id: str, kind: str = "evaluation", publish: bool = False,
               data: DataOpt = None) -> None:
    """Write the evaluation or weekly report (Markdown and HTML) under data/reports/."""
    ws = ws_for(data)
    probe = ws.ledger(read_only=True)
    try:
        created = probe.entries(book_id, kinds=("book_created",))
        last = probe.all_entries()[-1].recorded_at if created else None
    finally:
        probe.close()
    if not created:
        raise typer.BadParameter(f"no book {book_id!r}")
    synthetic = bool(created[0].body.get("synthetic"))
    if synthetic:  # a simulated book is read at its own simulated time
        assert last is not None
        ws = Workspace(root=ws.root, clock=SimulatedClock(last + timedelta(seconds=1)))
    now = ws.clock.now()
    store, lg = ws.store(read_only=True), ws.ledger(read_only=not publish)
    reg = ws.registry()
    try:
        if synthetic:
            from attest.demo import demo_mandate
            m = demo_mandate(book_id)
        else:
            m = ops.checked_mandate(ws, lg, book_id)
        ctx_plan = EvalPlan.from_mandate(m)
        policy = monitor.KillPolicy.from_mandate(m)
        found = monitor.check(store, reg, lg, book_id, now=now, policy=policy, plan=ctx_plan)
        if kind == "evaluation":
            r = report.evaluation_report(store, reg, lg, book_id, now=now, plan=ctx_plan,
                                         findings=found)
        elif kind == "weekly":
            r = report.weekly_report(store, reg, lg, book_id, now=now, plan=ctx_plan,
                                     policy=policy, findings=found)
        else:
            raise typer.BadParameter("kind is evaluation or weekly")
        md, htm = ops.write_report(ws, r, lg, publish=publish)
    finally:
        store.close()
        lg.close()
    out.print(f"Wrote {md}\n      {htm}")


# ----------------------------------------------------------------- ledger
@ledger_app.command("verify")
def ledger_verify(book: str | None = None, data: DataOpt = None) -> None:
    """Recompute every hash chain. Exit code 1 if any entry was altered."""
    lg = ws_for(data).ledger(read_only=True)
    try:
        problems = lg.verify(book)
    finally:
        lg.close()
    if problems:
        for p in problems:
            out.print(f"[red]{p}[/red]")
        raise typer.Exit(1)
    out.print("[green]intact[/green]: every hash chain recomputes.")


@ledger_app.command("export")
def ledger_export(path: Path, book: str | None = None, data: DataOpt = None) -> None:
    """Write the ledger as plain JSONL that anyone can re-verify."""
    lg = ws_for(data).ledger(read_only=True)
    try:
        n = lg.export(path, book)
    finally:
        lg.close()
    out.print(f"{n} entries written to {path}")


@ledger_app.command("verify-export")
def ledger_verify_export(path: Path) -> None:
    """Re-verify an exported JSONL ledger without the database."""
    problems = verify_export(path)
    if problems:
        for p in problems:
            out.print(f"[red]{p}[/red]")
        raise typer.Exit(1)
    out.print("[green]intact[/green]")


# -------------------------------------------------------------------- demo
@app.command()
def demo(out_dir: Annotated[Path, typer.Option("--dir")] = Path("data/demo"),
         effect: float = 0.0, years: float = 7.5, seed: int = 11) -> None:
    """Run the whole method on invented data, with a known answer, and write its reports."""
    from attest.demo import DemoParams, run_demo

    res = run_demo(out_dir, DemoParams(effect=effect, years=years, seed=seed),
                   progress=lambda d, n: err.print(f"[dim]{d}: {n} ideas[/dim]"))
    out.print(f"{res.ideas} ideas, {res.outcomes} outcomes. Planted effect: {effect}.")
    report_cmd("demo", "evaluation", False, out_dir)
    report_cmd("demo", "weekly", False, out_dir)


@app.command()
def serve(port: int = 4471, data: DataOpt = None) -> None:
    """Serve the read-only terminal contract (v1) on 127.0.0.1. Ctrl-C stops it."""
    from attest.api import make_server

    root = ws_for(data).root
    srv = make_server(root, port)
    out.print(f"Contract v1, read-only, on http://127.0.0.1:{srv.server_address[1]} "
              f"(data: {root})")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()


# --------------------------------------------------------------------- mcp
@app.command()
def mcp(data: DataOpt = None) -> None:
    """Serve the read-only research assistant tools over MCP (stdio)."""
    from attest.mcp_server import serve

    serve(ws_for(data).root)


if __name__ == "__main__":  # pragma: no cover
    run()
