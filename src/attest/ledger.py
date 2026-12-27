"""The paper-trading ledger: append-only, hash-chained, one chain per book.

Every entry's hash covers the previous entry's hash, so changing or removing any
past entry breaks every hash after it. ``verify`` recomputes the chain; ``export``
writes a plain JSONL file that anyone can re-verify with only this module.

The ledger is also where the method's timing rules are enforced, because it is the
one place that sees every idea, rule, label and outcome in order:

* a rule must be registered before a label uses it (pre-registration);
* at most two rules per trade type per epoch; a third needs a new epoch, which
  resets the evidence counted for that trade type;
* a label is rejected if it is written at or after the first price it would be
  judged on, or after the idea already has an outcome;
* labels are never recomputed: one label per (idea, rule version);
* labels must come from point-in-time ("observed") reads, never assumed availability;
* ideas must come from the base layer: an idea whose inputs include an
  alternative-data feed is rejected;
* go-live criteria are written once per book, before its first paper trade, and
  cannot name a calendar date or personal milestone;
* corrections and review notes point at an earlier entry in the same book.

Nothing here places orders. There is no broker code anywhere in this project.
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from attest.core import (
    AttestError,
    Clock,
    InvariantViolation,
    SystemClock,
    canonical_json,
    iso,
    parse_iso,
    sha256_hex,
    utc,
)

GENESIS_PREV = "0" * 64
LABELS = ("confirmed", "neutral", "contradicted", "not_evaluated")
DECISIONS = ("entered", "skipped", "deferred")
MAX_RULES_PER_TRADE_TYPE = 2

GOLIVE_METRICS = {
    "min_closed_paper_trades": ">=",
    "min_paper_trading_days": ">=",
    "min_labels_per_group": ">=",
    "base_excess_return_after_costs_ci_low": ">",
    "confirmed_minus_neutral_ci_low": ">",
    "contradicted_minus_neutral_ci_high": "<",
    "max_drawdown": "<=",
    "overlay_conclusion": "==",
}

KINDS = (
    "book_created", "mandate_changed", "golive_criteria", "rule_registered", "rule_retired",
    "idea", "label", "decision", "paper_entry", "paper_exit", "outcome", "review_note",
    "correction", "kill_switch", "report_published", "feed_exception", "holdout_opened",
)

_DATE_RE = re.compile(r"(19|20)\d{2}-\d{2}-\d{2}")
_MILESTONE_WORDS = ("birthday", "turn 18", "graduat", "years old", "when i ")

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS entries (
    book_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    kind TEXT NOT NULL,
    recorded_at TEXT NOT NULL,
    body TEXT NOT NULL,
    prev_hash TEXT NOT NULL,
    entry_hash TEXT NOT NULL UNIQUE,
    PRIMARY KEY (book_id, seq)
);
CREATE TRIGGER IF NOT EXISTS entries_no_update BEFORE UPDATE ON entries
BEGIN SELECT RAISE(ABORT, 'the ledger is append-only: write a correction entry instead'); END;
CREATE TRIGGER IF NOT EXISTS entries_no_delete BEFORE DELETE ON entries
BEGIN SELECT RAISE(ABORT, 'the ledger is append-only: entries are never deleted'); END;
"""


class LedgerError(AttestError):
    pass


@dataclass(frozen=True)
class Entry:
    book_id: str
    seq: int
    kind: str
    recorded_at: datetime
    body: dict[str, Any]
    prev_hash: str
    entry_hash: str

    def to_dict(self) -> dict[str, Any]:
        return {"book_id": self.book_id, "seq": self.seq, "kind": self.kind,
                "recorded_at": iso(self.recorded_at), "body": self.body,
                "prev_hash": self.prev_hash, "entry_hash": self.entry_hash}


def entry_hash(book_id: str, seq: int, kind: str, recorded_at: str, body: dict[str, Any],
               prev_hash: str) -> str:
    return sha256_hex(canonical_json({"book_id": book_id, "seq": seq, "kind": kind,
                                      "recorded_at": recorded_at, "body": body,
                                      "prev_hash": prev_hash}))


def verify_chain(entries: Iterable[dict[str, Any]]) -> list[str]:
    """Recompute every hash. Works on exported dicts, so it needs no database.

    Returns a list of problems; empty means the chain is intact.
    """
    problems: list[str] = []
    expected: dict[str, tuple[int, str]] = {}
    for e in entries:
        book = e["book_id"]
        seq_prev, hash_prev = expected.get(book, (0, GENESIS_PREV))
        if e["seq"] != seq_prev + 1:
            problems.append(f"{book}#{e['seq']}: expected sequence {seq_prev + 1}")
        if e["prev_hash"] != hash_prev:
            problems.append(f"{book}#{e['seq']}: prev_hash does not match the entry before it")
        h = entry_hash(book, e["seq"], e["kind"], e["recorded_at"], e["body"], e["prev_hash"])
        if h != e["entry_hash"]:
            problems.append(f"{book}#{e['seq']}: content does not match its hash")
        expected[book] = (e["seq"], e["entry_hash"])
    return problems


def verify_export(path: Path | str) -> list[str]:
    with open(path, encoding="utf-8") as fh:
        return verify_chain(json.loads(line) for line in fh if line.strip())


def validate_golive_criteria(criteria: list[dict[str, Any]]) -> None:
    if not criteria:
        raise InvariantViolation("go-live criteria cannot be empty")
    for c in criteria:
        metric = c.get("metric")
        if metric not in GOLIVE_METRICS:
            raise InvariantViolation(
                f"go-live metric {metric!r} is not allowed; use one of {sorted(GOLIVE_METRICS)}")
        if c.get("op") != GOLIVE_METRICS[metric]:
            raise InvariantViolation(f"{metric} must use operator {GOLIVE_METRICS[metric]}")
        if any(k in c for k in ("date", "on_date", "after_date", "deadline")):
            raise InvariantViolation("go-live criteria cannot be a date")
        text = canonical_json(c).lower()
        if _DATE_RE.search(text) or any(w in text for w in _MILESTONE_WORDS):
            raise InvariantViolation(
                "go-live criteria cannot be a date or a personal milestone; use evidence")


class Ledger:
    """All books in one SQLite file; each book has its own chain."""

    def __init__(self, path: Path | str, clock: Clock | None = None,
                 feed_roles: Callable[[str], str | None] | None = None,
                 read_only: bool = False) -> None:
        self.path = Path(path)
        self.clock: Clock = clock or SystemClock()
        # feed_roles maps a feed id to "base" or "alternative"; used to refuse alt-only ideas.
        self.feed_roles = feed_roles
        self.read_only = read_only
        if read_only:
            if not self.path.exists():
                raise LedgerError(f"no ledger at {self.path}")
            self.conn = sqlite3.connect(f"{self.path.resolve().as_uri()}?mode=ro", uri=True,
                                        check_same_thread=False)
        else:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.conn = sqlite3.connect(self.path, check_same_thread=False,
                                        isolation_level=None)
            self.conn.executescript(SCHEMA)
        self.conn.row_factory = sqlite3.Row
        if not read_only:
            kind = getattr(self.clock, "kind", "system")
            row = self.conn.execute("SELECT value FROM meta WHERE key='clock_kind'").fetchone()
            if row is None:
                with self.conn:
                    self.conn.execute("INSERT INTO meta VALUES ('clock_kind', ?)", (kind,))
            elif row["value"] != kind:
                raise InvariantViolation(
                    f"ledger was created with a {row['value']} clock; refusing a {kind} clock")
        row = self.conn.execute("SELECT value FROM meta WHERE key='clock_kind'").fetchone()
        self.clock_kind = row["value"] if row else "unknown"

    def close(self) -> None:
        self.conn.close()

    # ------------------------------------------------------------- reading
    @staticmethod
    def _row(r: sqlite3.Row) -> Entry:
        return Entry(r["book_id"], r["seq"], r["kind"], parse_iso(r["recorded_at"]),
                     json.loads(r["body"]), r["prev_hash"], r["entry_hash"])

    def books(self) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT book_id, COUNT(*) AS entries, MAX(recorded_at) AS last FROM entries "
            "GROUP BY book_id ORDER BY book_id").fetchall()
        out = []
        for r in rows:
            first = self.entries(r["book_id"], kinds=("book_created",))[0]
            out.append({"book_id": r["book_id"], "name": first.body.get("name"),
                        "synthetic": bool(first.body.get("synthetic")),
                        "entries": r["entries"], "last_entry": r["last"],
                        "head": self.head(r["book_id"])})
        return out

    def entries(self, book_id: str, kinds: Iterable[str] | None = None) -> list[Entry]:
        sql = "SELECT * FROM entries WHERE book_id = ?"
        params: list[Any] = [book_id]
        kinds = list(kinds) if kinds else None
        if kinds:
            sql += f" AND kind IN ({','.join('?' * len(kinds))})"
            params += kinds
        return [self._row(r) for r in self.conn.execute(sql + " ORDER BY seq", params)]

    def all_entries(self) -> list[Entry]:
        return [self._row(r) for r in
                self.conn.execute("SELECT * FROM entries ORDER BY book_id, seq")]

    def head(self, book_id: str) -> str | None:
        r = self.conn.execute("SELECT entry_hash FROM entries WHERE book_id = ? ORDER BY seq "
                              "DESC LIMIT 1", (book_id,)).fetchone()
        return r["entry_hash"] if r else None

    def get(self, book_id: str, entry_hash_: str) -> Entry | None:
        r = self.conn.execute("SELECT * FROM entries WHERE book_id = ? AND entry_hash = ?",
                              (book_id, entry_hash_)).fetchone()
        return self._row(r) if r else None

    def verify(self, book_id: str | None = None) -> list[str]:
        rows = self.all_entries() if book_id is None else self.entries(book_id)
        return verify_chain(e.to_dict() for e in rows)

    def export(self, out: Path | str, book_id: str | None = None) -> int:
        rows = self.all_entries() if book_id is None else self.entries(book_id)
        out = Path(out)
        out.parent.mkdir(parents=True, exist_ok=True)
        with open(out, "w", encoding="utf-8") as fh:
            for e in rows:
                fh.write(canonical_json(e.to_dict()) + "\n")
        return len(rows)

    # ------------------------------------------------------------- writing
    def append(self, book_id: str, kind: str, body: dict[str, Any]) -> Entry:
        """Validate ``body`` against the book's history, then chain it on."""
        if self.read_only:
            raise LedgerError("ledger opened read-only")
        if kind not in KINDS:
            raise LedgerError(f"unknown entry kind {kind!r}")
        body = json.loads(canonical_json(body))  # normalise, and reject non-JSON values early
        now = utc(self.clock.now())
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            last = self.conn.execute(
                "SELECT seq, entry_hash, recorded_at FROM entries WHERE book_id = ? "
                "ORDER BY seq DESC LIMIT 1", (book_id,)).fetchone()
            if last is None and kind != "book_created":
                raise InvariantViolation(f"book {book_id!r} does not exist; create it first")
            if last is not None and kind == "book_created":
                raise InvariantViolation(f"book {book_id!r} already exists")
            if last is not None and parse_iso(last["recorded_at"]) > now:
                raise InvariantViolation("ledger time cannot run backwards")
            self._validate(book_id, kind, body, now)
            seq = 1 if last is None else last["seq"] + 1
            prev = GENESIS_PREV if last is None else last["entry_hash"]
            rec = iso(now)
            h = entry_hash(book_id, seq, kind, rec, body, prev)
            self.conn.execute("INSERT INTO entries VALUES (?,?,?,?,?,?,?)",
                              (book_id, seq, kind, rec, canonical_json(body), prev, h))
            self.conn.execute("COMMIT")
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise
        return Entry(book_id, seq, kind, parse_iso(rec), body, prev, h)

    # ---------------------------------------------------------- validation
    def _book_entries(self, book_id: str, *kinds: str) -> list[Entry]:
        return self.entries(book_id, kinds=kinds or None)

    def idea(self, book_id: str, idea_id: str) -> Entry:
        for e in self._book_entries(book_id, "idea"):
            if e.body["idea_id"] == idea_id:
                return e
        raise InvariantViolation(f"idea {idea_id!r} is not in book {book_id!r}")

    def active_rules(self, book_id: str,
                     at: datetime | None = None) -> dict[tuple[str, int], Entry]:
        """Registered and not retired rules, keyed by (rule_id, version).

        With ``at``, only registrations recorded at or before that time count.
        """
        active: dict[tuple[str, int], Entry] = {}
        for e in self._book_entries(book_id, "rule_registered", "rule_retired"):
            if at is not None and e.recorded_at > at:
                break
            key = (e.body["rule_id"], int(e.body["version"]))
            if e.kind == "rule_registered":
                active[key] = e
            else:
                active.pop(key, None)
        return active

    def current_epoch(self, book_id: str, trade_type: str) -> int:
        epochs = [int(e.body["epoch"]) for e in self._book_entries(book_id, "rule_registered")
                  if e.body["trade_type"] == trade_type]
        return max(epochs) if epochs else 1

    def rules_tried(self, book_id: str) -> int:
        """Every rule version ever registered in the book: the multiple-testing count."""
        return len(self._book_entries(book_id, "rule_registered"))

    def _validate(self, book_id: str, kind: str, b: dict[str, Any], now: datetime) -> None:
        handler = getattr(self, f"_check_{kind}", None)
        if handler:
            handler(book_id, b, now)

    def _check_book_created(self, book_id: str, b: dict[str, Any], now: datetime) -> None:
        if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,62}", book_id):
            raise InvariantViolation("book ids are lowercase letters, digits, - and _")
        for k in ("name", "mandate_sha256", "benchmark"):
            if not b.get(k):
                raise InvariantViolation(f"book_created needs {k}")
        if self.clock_kind == "simulated" and not b.get("synthetic"):
            raise InvariantViolation("a book written with a simulated clock must be synthetic")

    def _check_mandate_changed(self, book_id: str, b: dict[str, Any], now: datetime) -> None:
        if not b.get("mandate_sha256") or not b.get("reason"):
            raise InvariantViolation("a mandate change needs the new hash and a reason")
        if "effective_from" in b and parse_iso(b["effective_from"]) < now:
            raise InvariantViolation("a mandate change cannot be backdated")

    def _check_golive_criteria(self, book_id: str, b: dict[str, Any], now: datetime) -> None:
        if self._book_entries(book_id, "golive_criteria"):
            raise InvariantViolation(
                "go-live criteria are written once and never edited; this book already has them")
        if self._book_entries(book_id, "paper_entry"):
            raise InvariantViolation("go-live criteria must be written before paper trading starts")
        validate_golive_criteria(b.get("criteria", []))

    def _check_rule_registered(self, book_id: str, b: dict[str, Any], now: datetime) -> None:
        for k in ("rule_id", "version", "trade_type", "rule_sha256", "epoch", "feed"):
            if b.get(k) in (None, ""):
                raise InvariantViolation(f"rule registration needs {k}")
        if self.feed_roles is not None and self.feed_roles(b["feed"]) is None:
            raise InvariantViolation(f"rule uses feed {b['feed']!r}, which is not in the registry")
        key = (b["rule_id"], int(b["version"]))
        for e in self._book_entries(book_id, "rule_registered"):
            if (e.body["rule_id"], int(e.body["version"])) == key:
                raise InvariantViolation(
                    "this rule version is already registered; a changed rule needs a new version")
        epoch = int(b["epoch"])
        current = self.current_epoch(book_id, b["trade_type"])
        if epoch < current:
            raise InvariantViolation(f"epoch {epoch} is closed for {b['trade_type']}")
        if epoch > current + 1:
            raise InvariantViolation("epochs advance one at a time")
        has_any = any(e.body["trade_type"] == b["trade_type"]
                      for e in self._book_entries(book_id, "rule_registered"))
        if epoch == current + 1 and has_any and not b.get("resets_evidence"):
            raise InvariantViolation("a new epoch must say resets_evidence: true")
        tried = [e for e in self._book_entries(book_id, "rule_registered")
                 if e.body["trade_type"] == b["trade_type"] and int(e.body["epoch"]) == epoch]
        if len(tried) >= MAX_RULES_PER_TRADE_TYPE:
            raise InvariantViolation(
                f"{b['trade_type']} already has {MAX_RULES_PER_TRADE_TYPE} checks in epoch "
                f"{epoch}; a third needs a new registration epoch, which resets the evidence")

    def _check_rule_retired(self, book_id: str, b: dict[str, Any], now: datetime) -> None:
        key = (b.get("rule_id"), int(b.get("version", 0)))
        if key not in self.active_rules(book_id):
            raise InvariantViolation("only an active rule can be retired")
        if not b.get("reason"):
            raise InvariantViolation("retiring a rule needs a reason")

    def _check_idea(self, book_id: str, b: dict[str, Any], now: datetime) -> None:
        for k in ("idea_id", "ticker", "direction", "base_score", "model_version", "factors",
                  "decision_time", "judgment_start", "trade_type", "input_feeds"):
            if b.get(k) in (None, "", []):
                raise InvariantViolation(f"an idea needs {k}")
        if b["direction"] not in ("long", "short"):
            raise InvariantViolation("direction must be long or short")
        if self.feed_roles is not None:
            for f in b["input_feeds"]:
                role = self.feed_roles(f)
                if role != "base":
                    raise InvariantViolation(
                        f"ideas come from the base layer only; feed {f!r} has role {role!r}. "
                        "Alternative data may confirm or contradict an idea, never create one")
        if parse_iso(b["decision_time"]) > now:
            raise InvariantViolation("an idea cannot be decided in the future")
        if parse_iso(b["judgment_start"]) <= parse_iso(b["decision_time"]):
            raise InvariantViolation("judgment must start after the decision time")
        if any(e.body["idea_id"] == b["idea_id"] for e in self._book_entries(book_id, "idea")):
            raise InvariantViolation(f"idea {b['idea_id']!r} already exists")

    def _check_label(self, book_id: str, b: dict[str, Any], now: datetime) -> None:
        if b.get("label") not in LABELS:
            raise InvariantViolation(f"label must be one of {LABELS}")
        idea = self.idea(book_id, b.get("idea_id", ""))
        if b.get("read_mode") != "observed":
            raise InvariantViolation(
                "ledger labels must come from point-in-time reads (read_mode: observed), "
                "never from assumed availability")
        if now >= parse_iso(idea.body["judgment_start"]):
            raise InvariantViolation(
                "label written at or after the first price it would be judged on: rejected")
        if parse_iso(b["decision_time"]) != parse_iso(idea.body["decision_time"]):
            raise InvariantViolation("label decision time must equal the idea's decision time")
        if self._outcomes_for(book_id, idea.body["idea_id"]):
            raise InvariantViolation("this idea already has an outcome; labels come first")
        if b.get("rule_id") is None:
            if b["label"] != "not_evaluated":
                raise InvariantViolation("only 'not_evaluated' may be written without a rule")
        else:
            key = (b["rule_id"], int(b["rule_version"]))
            active = self.active_rules(book_id, at=parse_iso(b["decision_time"]))
            rule = active.get(key)
            if rule is None:
                raise InvariantViolation(
                    "rule was not registered (and active) before the decision time")
            if rule.body["trade_type"] != idea.body["trade_type"]:
                raise InvariantViolation("rule trade type does not match the idea")
        for e in self._book_entries(book_id, "label"):
            if e.body["idea_id"] == b["idea_id"] and e.body.get("rule_id") == b.get("rule_id") \
                    and e.body.get("rule_version") == b.get("rule_version"):
                raise InvariantViolation(
                    "labels are never recomputed: this idea already has a label from this rule")
        if b["label"] != "not_evaluated" and not b.get("snapshot_id"):
            raise InvariantViolation("an evaluated label must cite its evidence snapshot")

    def _outcomes_for(self, book_id: str, idea_id: str) -> list[Entry]:
        return [e for e in self._book_entries(book_id, "outcome") if e.body["idea_id"] == idea_id]

    def _check_decision(self, book_id: str, b: dict[str, Any], now: datetime) -> None:
        self.idea(book_id, b.get("idea_id", ""))
        if b.get("action") not in DECISIONS:
            raise InvariantViolation(f"decision must be one of {DECISIONS}")
        if not b.get("reason"):
            raise InvariantViolation("every decision, including a skip, needs a reason")

    def _check_paper_entry(self, book_id: str, b: dict[str, Any], now: datetime) -> None:
        if b.get("simulated") is not True:
            raise InvariantViolation("paper entries must be marked simulated: true")
        if not self._book_entries(book_id, "golive_criteria"):
            raise InvariantViolation(
                "write the book's go-live criteria before its first paper trade")
        idea = self.idea(book_id, b.get("idea_id", ""))
        decisions = [e for e in self._book_entries(book_id, "decision")
                     if e.body["idea_id"] == b["idea_id"]]
        if not decisions or decisions[-1].body["action"] != "entered":
            raise InvariantViolation("a paper entry needs an 'entered' decision first")
        if parse_iso(b["fill_time"]) < parse_iso(idea.body["judgment_start"]):
            raise InvariantViolation("a simulated fill cannot precede the judgment start")
        if parse_iso(b["fill_time"]) > now:
            raise InvariantViolation("a simulated fill cannot be in the future")

    def _check_paper_exit(self, book_id: str, b: dict[str, Any], now: datetime) -> None:
        if not any(e.body["idea_id"] == b.get("idea_id")
                   for e in self._book_entries(book_id, "paper_entry")):
            raise InvariantViolation("cannot exit a paper position that was never entered")
        if parse_iso(b["fill_time"]) > now:
            raise InvariantViolation("a simulated fill cannot be in the future")

    def _check_outcome(self, book_id: str, b: dict[str, Any], now: datetime) -> None:
        idea = self.idea(book_id, b.get("idea_id", ""))
        if self._outcomes_for(book_id, b["idea_id"]):
            raise InvariantViolation("outcome already recorded; use a correction entry")
        times = [parse_iso(t) for t in b.get("price_times", [])]
        if not times:
            raise InvariantViolation("an outcome must list the price times it was judged on")
        if min(times) < parse_iso(idea.body["judgment_start"]):
            raise InvariantViolation("outcome uses a price from before the judgment start")
        if max(times) > now:
            raise InvariantViolation("outcome uses a price that does not exist yet")
        for e in self._book_entries(book_id, "label"):
            if e.body["idea_id"] == b["idea_id"] and e.recorded_at >= min(times):
                raise InvariantViolation("a label was written after the price it is judged on")

    def _check_review_note(self, book_id: str, b: dict[str, Any], now: datetime) -> None:
        if not b.get("text"):
            raise InvariantViolation("a review note needs text")
        if b.get("refers_to") and self.get(book_id, b["refers_to"]) is None:
            raise InvariantViolation("review notes may only point at entries in the same book")

    def _check_correction(self, book_id: str, b: dict[str, Any], now: datetime) -> None:
        if not b.get("refers_to") or not b.get("reason"):
            raise InvariantViolation("a correction needs refers_to and a reason")
        target = self.get(book_id, b["refers_to"])
        if target is None:
            raise InvariantViolation(
                "a correction must point at an entry in the same book; books cannot change "
                "each other's records")
        if target.kind == "label":
            raise InvariantViolation(
                "labels are never recomputed; register a new rule version instead")
        if target.kind == "golive_criteria":
            raise InvariantViolation("go-live criteria are never edited")

    def _check_kill_switch(self, book_id: str, b: dict[str, Any], now: datetime) -> None:
        from attest.switches import ACTIONS, FEED_SCOPED, NEEDS_REVIEW

        if not b.get("trigger") or not b.get("action"):
            raise InvariantViolation("a kill-switch entry needs a trigger and an action")
        if b["action"] not in ACTIONS:
            raise InvariantViolation(f"unknown kill-switch action {b['action']!r}")
        if b["action"] in FEED_SCOPED and not b.get("feed"):
            raise InvariantViolation(f"{b['action']} needs the feed it applies to")
        if b["action"] in NEEDS_REVIEW:
            ref = b.get("review")
            target = self.get(book_id, ref) if ref else None
            if target is None or target.kind != "review_note":
                raise InvariantViolation(
                    f"{b['action']} needs a written review: point `review` at a review_note "
                    "entry in this book")

    def _check_holdout_opened(self, book_id: str, b: dict[str, Any], now: datetime) -> None:
        from attest.holdout import verdict_time

        if verdict_time(self._book_entries(book_id, "kill_switch")) is None:
            raise InvariantViolation("the holdout opens only after the overlay judgment")
        if self._book_entries(book_id, "holdout_opened"):
            raise InvariantViolation("the holdout is opened once; it is already open")
        for k in ("trades", "numbers"):
            if k not in b:
                raise InvariantViolation(f"a holdout_opened entry needs {k}")

    def _check_report_published(self, book_id: str, b: dict[str, Any], now: datetime) -> None:
        if not b.get("report_sha256") or not b.get("kind"):
            raise InvariantViolation("a published report needs its kind and hash")

    def _check_feed_exception(self, book_id: str, b: dict[str, Any], now: datetime) -> None:
        for k in ("feed", "terms_ref", "approved_by", "approved_on", "reason", "conditions"):
            if not b.get(k):
                raise InvariantViolation(f"a feed exception needs {k}")
        if b["approved_by"] != "owner":
            raise InvariantViolation("only the owner can approve a feed exception")
        if not str(b["terms_ref"]).startswith(f"{b['feed']}@"):
            raise InvariantViolation("terms_ref must name the same feed")
        first = self.entries(book_id, kinds=("book_created",))[0]
        if first.body.get("synthetic"):
            raise InvariantViolation("restricted feeds are for private books, not synthetic ones")

    def feed_exceptions(self) -> list[dict[str, Any]]:
        out = []
        for e in self.all_entries():
            if e.kind == "feed_exception":
                out.append({**e.body, "book_id": e.book_id, "entry_hash": e.entry_hash})
        return out

