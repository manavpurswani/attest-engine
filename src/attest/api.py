"""Read-only HTTP interface for the terminal (meridian-terminal), contract version 1.

The terminal reads ideas, labels, checks, label statistics, evidence, snapshots and
the ledger from here. It can never change any of them, and neither can anyone else
through this server:

* GET only; every other method gets 405.
* Binds to 127.0.0.1 and refuses requests whose Host is not a loopback name, so a
  web page cannot reach it through DNS rebinding.
* Opens the store and ledger with SQLite ``mode=ro`` for each request.
* Serves alternative-data evidence only, never rows of base price feeds, and withholds
  the identity of aircraft not on an airline callsign (as the assistant does).

The contract itself is ``meridian-terminal/docs/ENGINE-CONTRACT.md``.
"""

from __future__ import annotations

import json
from collections import Counter
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import numpy as np

from attest.core import AttestError, iso, parse_iso
from attest.evaluate import Item, group_stats, pooled_label
from attest.ledger import Entry, Ledger
from attest.mcp_server import _minimise
from attest.monitor import KillPolicy
from attest.registry import Registry, load_registry
from attest.store import EvidenceStore, Record

CONTRACT = "1"
DEFAULT_PORT = 4471
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "[::1]", "::1"}
MAX_EVIDENCE = 500
#: payload field and unit that stand for "the value" of a record, per feed
VALUE_FIELDS = {"usgs_earthquakes": ("mag", "magnitude"), "nasa_firms": ("frp", "MW"),
                "synthetic_activity": ("value", "count")}


class NotFound(Exception):
    pass


def _q(params: dict[str, list[str]], key: str) -> str | None:
    v = params.get(key)
    return v[0] if v else None


def _when(s: str | None) -> datetime | None:
    if not s:
        return None
    if len(s) == 10:
        return datetime.fromisoformat(s).replace(tzinfo=UTC)
    return parse_iso(s)


class Engine:
    """The contract's routes as plain methods, so they can be tested without HTTP."""

    def __init__(self, root: Path, registry: Registry | None = None,
                 policy: KillPolicy | None = None) -> None:
        self.root = Path(root)
        self.registry = registry or load_registry(self.root / "private" / "feeds.yaml")
        self.policy = policy or KillPolicy()

    def _store(self) -> EvidenceStore:
        return EvidenceStore(self.root, read_only=True)

    def _ledger(self) -> Ledger:
        return Ledger(self.root / "ledger.sqlite", read_only=True)

    def _now(self) -> datetime:
        return datetime.now(UTC)

    def _books(self, lg: Ledger, book: str | None) -> list[str]:
        ids = [b["book_id"] for b in lg.books()]
        if book is not None:
            if book not in ids:
                raise NotFound(f"no book {book!r}")
            return [book]
        return ids

    # ------------------------------------------------------------------ health
    def health(self) -> dict[str, Any]:
        st = self._store()
        try:
            stats = {f["feed_id"]: f for f in st.stats()["feeds"]}
            gaps = {fid: st.gaps(fid) for fid in stats}
            now = self._as_of(st)
        finally:
            st.close()
        lg = self._ledger() if (self.root / "ledger.sqlite").exists() else None
        retired: set[str] = set()
        if lg is not None:
            try:
                for b in lg.books():
                    for e in lg.entries(b["book_id"], kinds=("kill_switch",)):
                        if e.body["action"] == "quarantine_feed":
                            retired.add(e.body["feed"])
            finally:
                lg.close()
        feeds = []
        for fid, s in sorted(stats.items()):
            f = self.registry.feeds.get(fid)
            if f is None or f.role != "alternative":
                continue
            last = parse_iso(s["last_ingested"]) if s.get("last_ingested") else None
            hours = (now - last).total_seconds() / 3600 if last else None
            open_gap = any(parse_iso(g["window_end"]) > now - self.policy.silence_limit(fid)
                           for g in gaps[fid])
            if fid in retired:
                status = "retired"
            elif hours is None or hours > self.policy.silence_limit(fid).total_seconds() / 3600:
                status = "silent"
            elif open_gap:
                status = "gap"
            else:
                status = "running"
            verdict = (f.raw.get("evaluation") or {}).get("verdict", "not_evaluated")
            feeds.append({
                "id": fid, "name": f.name, "status": status,
                "last_record_at": iso(last) if last else None,
                "gap_hours": round(hours, 1) if hours is not None else None,
                "forward_only": f.raw.get("history") != "recoverable",
                "useful": {"useful": "useful", "not_useful": "not useful"}.get(
                    verdict, "under evaluation")})
        try:
            ver = version("attest-engine")
        except PackageNotFoundError:  # pragma: no cover
            ver = "0"
        return {"name": "attest-engine", "version": ver, "contract": CONTRACT,
                "as_of": iso(now), "feeds": feeds}

    def _as_of(self, st: EvidenceStore) -> datetime:
        """A simulated store is read at its own latest time, a real one at now."""
        if st.clock_kind == "simulated":
            row = st.conn.execute("SELECT MAX(ingestion_time) AS t FROM records").fetchone()
            if row and row["t"]:
                return parse_iso(row["t"])
        return self._now()

    # ------------------------------------------------------------------- ideas
    def _rules(self, lg: Ledger, book_id: str) -> dict[tuple[str, int], Entry]:
        return {(e.body["rule_id"], int(e.body["version"])): e
                for e in lg.entries(book_id, kinds=("rule_registered",))}

    def _idea_obj(self, lg: Ledger, idea: Entry, labels: list[Entry],
                  rules: dict[tuple[str, int], Entry]) -> dict[str, Any]:
        b = idea.body
        factors = b.get("factors") or {}
        w = 1 / len(factors) if factors else 0.0
        checks = []
        for lab in labels:
            lb = lab.body
            rule = rules.get((lb.get("rule_id"), int(lb.get("rule_version") or 0)))
            nums = lb.get("numbers") or {}
            rb = rule.body if rule else {}
            text = rb.get("rule")
            checks.append({
                "check_id": f"{lab.book_id}:{lab.seq}",
                "rule_id": lb.get("rule_id"), "rule_version": lb.get("rule_version"),
                "rule_text": json.dumps(text, sort_keys=True) if text else
                "private: only the hash is registered",
                "rule_hash": rb.get("rule_sha256"),
                "registered_at": iso(rule.recorded_at) if rule else None,
                "observed": nums.get("current"),
                "baseline": {"mean": nums.get("baseline_mean"), "sd": nums.get("baseline_sd"),
                             "windows": nums.get("baseline")},
                "threshold": (text or {}).get("threshold"),
                "window": nums.get("window_days") or (text or {}).get("window_days"),
                "result": lb["label"], "reason": lb.get("reason"),
                "quality_flags": lb.get("flags_seen", []),
                "evidence_snapshot_id": lb.get("snapshot_id")})
        values = [lab.body["label"] for lab in labels if lab.body.get("rule_id")]
        pooled = pooled_label(values) if values else "not_evaluated"
        if pooled is None:
            pooled, reason = "not_evaluated", "the registered rules disagree"
        else:
            reason = "; ".join(f"{lab.body.get('rule_id') or 'no rule'}: {lab.body['reason']}"
                               for lab in labels)
        ref = next((lab for lab in labels if lab.body["label"] == pooled),
                   labels[0] if labels else None)
        ref_rule = rules.get((ref.body.get("rule_id"), int(ref.body.get("rule_version") or 0))) \
            if ref else None
        return {
            "idea_id": b["idea_id"], "subject": b["ticker"], "name": b["ticker"],
            "direction": b["direction"], "book": idea.book_id,
            "created_at": b["decision_time"], "base_score": b["base_score"],
            "factors": [{"name": k, "value": v, "weight": w} for k, v in factors.items()],
            "label": {
                "value": pooled, "reason": reason,
                "rule_id": ref.body.get("rule_id") if ref else None,
                "rule_version": ref.body.get("rule_version") if ref else None,
                "registered_at": iso(ref_rule.recorded_at) if ref_rule else None,
                "labelled_at": iso(ref.recorded_at) if ref else None,
                "ledger_ref": {"book_id": ref.book_id, "seq": ref.seq} if ref else None},
            "checks": checks}

    def ideas(self, book: str | None = None) -> list[dict[str, Any]]:
        lg = self._ledger()
        try:
            out = []
            for bid in self._books(lg, book):
                rules = self._rules(lg, bid)
                labels: dict[str, list[Entry]] = {}
                for e in lg.entries(bid, kinds=("label",)):
                    labels.setdefault(e.body["idea_id"], []).append(e)
                for idea in lg.entries(bid, kinds=("idea",)):
                    out.append(self._idea_obj(lg, idea, labels.get(idea.body["idea_id"], []),
                                              rules))
            return out
        finally:
            lg.close()

    def idea(self, idea_id: str) -> dict[str, Any]:
        lg = self._ledger()
        try:
            for b in lg.books():
                bid = b["book_id"]
                hits = [e for e in lg.entries(bid) if e.body.get("idea_id") == idea_id]
                idea = next((e for e in hits if e.kind == "idea"), None)
                if idea is None:
                    continue
                labels = [e for e in hits if e.kind == "label"]
                obj = self._idea_obj(lg, idea, labels, self._rules(lg, bid))
                obj["history"] = [e.to_dict() for e in hits]
                return obj
        finally:
            lg.close()
        raise NotFound(f"no idea {idea_id!r}")

    # -------------------------------------------------------------- label stats
    def label_stats(self, book: str | None = None) -> list[dict[str, Any]]:
        from attest.paper import book_record

        lg = self._ledger()
        try:
            rows = [r for bid in self._books(lg, book) for r in book_record(lg, bid)]
        finally:
            lg.close()
        items: list[Item] = []
        horizons: Counter[int] = Counter()
        for r in rows:
            if not r["outcome"]:
                continue
            keys = [k for k in r["labels"] if k != "none"]
            lab = pooled_label([r["labels"][k]["label"] for k in keys]) if keys \
                else "not_evaluated"
            if lab is None:
                continue
            o = r["outcome"]
            items.append(Item(lab, float(o["return"]), r["decision_time"],
                              float(o["benchmark_return"])))
            horizons[int(o.get("holding_days") or 0)] += 1
        horizon = f"{horizons.most_common(1)[0][0]} trading days" if horizons else None
        rng = np.random.default_rng(7)
        out = []
        for lab in ("confirmed", "neutral", "contradicted", "not_evaluated"):
            grp = [i for i in items if i.label == lab]
            g = group_stats(grp, rng, 1000)
            out.append({"label": lab, "n": g.n, "mean_return": g.mean,
                        "ci_low": g.ci[0] if g.ci else None,
                        "ci_high": g.ci[1] if g.ci else None,
                        "benchmark_mean": float(np.mean([i.bench for i in grp])) if grp
                        else None, "horizon": horizon})
        return out

    # ----------------------------------------------------------------- evidence
    def _evidence_obj(self, r: Record) -> dict[str, Any]:
        field, unit = VALUE_FIELDS.get(r.feed_id, (None, "record"))
        entity_id, payload = _minimise(r)
        value = payload.get(field) if field else None
        return {"record_id": r.record_id, "feed_id": r.feed_id, "entity": entity_id,
                "place": {"name": r.region, "lat": r.lat, "lon": r.lon},
                "event_time": iso(r.event_time), "ingestion_time": iso(r.ingestion_time),
                "value": value if isinstance(value, int | float) else None,
                "unit": unit, "quality_flags": list(r.quality_flags),
                "source": r.source, "terms": r.terms_ref}

    def evidence(self, entity: str | None = None, place: str | None = None,
                 start: str | None = None, end: str | None = None) -> list[dict[str, Any]]:
        st = self._store()
        try:
            at = self._as_of(st)
            out: list[dict[str, Any]] = []
            for fid, f in sorted(self.registry.feeds.items()):
                if f.role != "alternative":
                    continue
                recs = st.query(as_of=at, feed_id=fid, entity_id=entity, region=place,
                                start=_when(start), end=_when(end),
                                limit=MAX_EVIDENCE - len(out))
                out += [self._evidence_obj(r) for r in recs]
                if len(out) >= MAX_EVIDENCE:
                    break
            return out
        finally:
            st.close()

    def snapshot(self, snapshot_id: str) -> dict[str, Any]:
        st = self._store()
        try:
            row = st.conn.execute("SELECT * FROM snapshots WHERE snapshot_id = ?",
                                  (snapshot_id,)).fetchone()
        finally:
            st.close()
        if row is None:
            raise NotFound(f"no snapshot {snapshot_id!r}")
        q = json.loads(row["query"])
        return {"snapshot_id": row["snapshot_id"], "idea_id": q.get("idea"),
                "frozen_at": row["created_at"], "records": json.loads(row["record_ids"]),
                "content_sha256": row["content_sha256"]}

    def latest_snapshot(self, subject: str | None) -> dict[str, Any]:
        if not subject:
            raise NotFound("subject is required")
        lg = self._ledger()
        try:
            best: Entry | None = None
            for b in lg.books():
                ideas = {e.body["idea_id"] for e in lg.entries(b["book_id"], kinds=("idea",))
                         if e.body["ticker"] == subject}
                for e in lg.entries(b["book_id"], kinds=("label",)):
                    if e.body["idea_id"] in ideas and e.body.get("snapshot_id") and \
                            (best is None or e.recorded_at > best.recorded_at):
                        best = e
        finally:
            lg.close()
        if best is None:
            raise NotFound(f"no snapshot for {subject!r}")
        return {"snapshot_id": best.body["snapshot_id"]}

    # ------------------------------------------------------------ ledger, changes
    def ledger(self, since: str | None = None) -> list[dict[str, Any]]:
        t = _when(since)
        lg = self._ledger()
        try:
            out = []
            for b in lg.books():
                out += [e.to_dict() for e in lg.entries(b["book_id"])
                        if t is None or e.recorded_at > t]
            return out
        finally:
            lg.close()

    def changes(self, since: str | None = None) -> list[dict[str, Any]]:
        t = _when(since)
        lg = self._ledger()
        try:
            out = []
            for b in lg.books():
                bid = b["book_id"]
                tickers = {e.body["idea_id"]: e.body["ticker"]
                           for e in lg.entries(bid, kinds=("idea",))}
                for e in lg.entries(bid, kinds=("label", "rule_registered", "rule_retired",
                                                "kill_switch")):
                    if t is not None and e.recorded_at <= t:
                        continue
                    b_ = e.body
                    if e.kind == "label":
                        subj = tickers.get(b_["idea_id"])
                        out.append({"kind": "label", "at": iso(e.recorded_at),
                                    "text": f"{subj} labelled {b_['label']} "
                                            f"({b_.get('rule_id') or 'no rule'})",
                                    "idea_id": b_["idea_id"], "subject": subj})
                    elif e.kind in ("rule_registered", "rule_retired"):
                        word = "registered" if e.kind == "rule_registered" else "retired"
                        out.append({"kind": "rule", "at": iso(e.recorded_at),
                                    "text": f"rule {b_['rule_id']} v{b_['version']} {word} "
                                            f"in {bid}"})
                    elif b_.get("feed"):
                        out.append({"kind": "feed", "at": iso(e.recorded_at),
                                    "text": f"{b_['feed']}: {b_['action'].replace('_', ' ')}",
                                    "feed_id": b_["feed"]})
            return sorted(out, key=lambda c: c["at"], reverse=True)
        finally:
            lg.close()


# ------------------------------------------------------------------------ HTTP
def route(engine: Engine, path: str, query: dict[str, list[str]]) -> Any:
    parts = [p for p in path.split("/") if p]
    if parts[:1] != ["v1"]:
        raise NotFound(path)
    p = parts[1:]
    if p == ["health"]:
        return engine.health()
    if p == ["ideas"]:
        return engine.ideas(_q(query, "book"))
    if len(p) == 2 and p[0] == "ideas":
        return engine.idea(p[1])
    if p == ["label-stats"]:
        return engine.label_stats(_q(query, "book"))
    if p == ["evidence"]:
        return engine.evidence(_q(query, "entity"), _q(query, "place"), _q(query, "start"),
                               _q(query, "end"))
    if p == ["evidence", "snapshots", "latest"]:
        return engine.latest_snapshot(_q(query, "subject"))
    if len(p) == 3 and p[:2] == ["evidence", "snapshots"]:
        return engine.snapshot(p[2])
    if p == ["ledger"]:
        return engine.ledger(_q(query, "since"))
    if p == ["changes"]:
        return engine.changes(_q(query, "since"))
    raise NotFound(path)


def make_handler(engine: Engine) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        server_version = "attest-engine"
        sys_version = ""

        def _send(self, status: int, obj: Any) -> None:
            body = json.dumps(obj, default=str).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            host = (self.headers.get("Host") or "").rsplit(":", 1)[0]
            if host not in LOOPBACK_HOSTS:
                self._send(403, {"error": "this server answers on loopback only"})
                return
            url = urlparse(self.path)
            try:
                self._send(200, route(engine, url.path, parse_qs(url.query)))
            except NotFound as exc:
                self._send(404, {"error": f"not found: {str(exc)[:200]}"})
            except (ValueError, AttestError) as exc:
                self._send(400, {"error": f"bad request: {str(exc)[:200]}"})

        def _refuse(self) -> None:
            self._send(405, {"error": "read-only: GET only"})

        do_POST = do_PUT = do_PATCH = do_DELETE = _refuse

        def log_message(self, fmt: str, *args: Any) -> None:  # keep the console quiet
            return

    return Handler


def make_server(root: Path, port: int = DEFAULT_PORT) -> ThreadingHTTPServer:
    return ThreadingHTTPServer(("127.0.0.1", port), make_handler(Engine(root)))
