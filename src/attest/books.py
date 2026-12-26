"""Books: mandates, rules and go-live criteria as versioned YAML, registered by hash.

A book's mandate file and rule files live in the private data directory. What goes
in the ledger is their SHA-256 (plus, for rules, the parsed text unless the owner
asks to keep it private), so pre-registration can be proved later by publishing
only the hash and the date.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from attest.core import InvariantViolation, hash_obj
from attest.ledger import Entry, Ledger

MANDATE_REQUIRED = ("book_id", "name", "benchmark", "limits", "allowed_feeds")
LIMIT_KEYS = ("max_position_pct", "max_sector_pct", "max_drawdown_pct", "holding_days",
              "max_open_positions")
RULE_REQUIRED = ("rule_id", "version", "trade_type", "feed", "entity_link", "window_days",
                 "baseline", "threshold")


def load_yaml(path: Path) -> dict[str, Any]:
    data = yaml.safe_load(Path(path).read_text("utf-8"))
    if not isinstance(data, dict):
        raise InvariantViolation(f"{path} is not a YAML mapping")
    return data


def validate_mandate(m: dict[str, Any]) -> None:
    for k in MANDATE_REQUIRED:
        if k not in m:
            raise InvariantViolation(f"mandate needs {k}")
    unknown = set(m["limits"]) - set(LIMIT_KEYS)
    if unknown:
        raise InvariantViolation(f"unknown mandate limits: {sorted(unknown)}")
    if any(not isinstance(v, int | float) or v <= 0 for v in m["limits"].values()):
        raise InvariantViolation("mandate limits must be positive numbers")


def validate_rule(r: dict[str, Any]) -> None:
    for k in RULE_REQUIRED:
        if k not in r:
            raise InvariantViolation(f"rule needs {k}")
    if not isinstance(r["window_days"], int) or r["window_days"] < 1:
        raise InvariantViolation("window_days must be a positive whole number")
    if r["window_days"] % 7:
        raise InvariantViolation(
            "window_days must be a multiple of 7, so every window holds each weekday equally")
    thr = r["threshold"]
    if "z" not in thr or float(thr["z"]) <= 0:
        raise InvariantViolation("threshold needs a positive z")
    base = r["baseline"]
    if base.get("kind") != "own_history":
        raise InvariantViolation("baseline.kind must be own_history (the entity against itself)")
    if int(base.get("windows", 0)) < 4:
        raise InvariantViolation("baseline needs at least 4 prior windows")


def rule_hash(rule: dict[str, Any]) -> str:
    return hash_obj(rule)


@dataclass
class Book:
    book_id: str
    ledger: Ledger

    def created(self) -> Entry:
        e = self.ledger.entries(self.book_id, kinds=("book_created",))
        if not e:
            raise InvariantViolation(f"no book {self.book_id!r}")
        return e[0]

    @property
    def synthetic(self) -> bool:
        return bool(self.created().body.get("synthetic"))

    def mandate_hash(self) -> str:
        changes = self.ledger.entries(self.book_id, kinds=("book_created", "mandate_changed"))
        return changes[-1].body["mandate_sha256"]

    def check_mandate_file(self, mandate: dict[str, Any]) -> None:
        """Refuse to act if the mandate file was edited without a logged change."""
        if hash_obj(mandate) != self.mandate_hash():
            raise InvariantViolation(
                "the mandate file does not match the hash in the ledger. Log the change with "
                "`attest book mandate-change` (it cannot be backdated) or restore the file.")


def create_book(ledger: Ledger, mandate: dict[str, Any], *, synthetic: bool = False) -> Entry:
    validate_mandate(mandate)
    return ledger.append(mandate["book_id"], "book_created", {
        "name": mandate["name"], "mandate_sha256": hash_obj(mandate),
        "benchmark": mandate["benchmark"], "synthetic": synthetic,
        "clock_kind": ledger.clock_kind,
    })


def register_rule(ledger: Ledger, book_id: str, rule: dict[str, Any], *,
                  publish_text: bool = True, resets_evidence: bool = False) -> Entry:
    validate_rule(rule)
    epoch = ledger.current_epoch(book_id, rule["trade_type"])
    tried = [e for e in ledger.entries(book_id, kinds=("rule_registered",))
             if e.body["trade_type"] == rule["trade_type"] and int(e.body["epoch"]) == epoch]
    if resets_evidence or len(tried) >= 2:
        if not resets_evidence:
            raise InvariantViolation(
                f"{rule['trade_type']} already has two checks; a third needs "
                "--new-epoch, which resets the evidence counted for this trade type")
        epoch += 1 if tried else 0
    body = {"rule_id": rule["rule_id"], "version": int(rule["version"]),
            "trade_type": rule["trade_type"], "feed": rule["feed"],
            "rule_sha256": rule_hash(rule), "epoch": epoch,
            "resets_evidence": bool(resets_evidence and tried)}
    if publish_text:
        body["rule"] = rule
    return ledger.append(book_id, "rule_registered", body)


def registered_rule(ledger: Ledger, book_id: str, rule_id: str, version: int) -> dict[str, Any]:
    for e in ledger.entries(book_id, kinds=("rule_registered",)):
        if e.body["rule_id"] == rule_id and int(e.body["version"]) == int(version):
            if "rule" not in e.body:
                raise InvariantViolation("rule text is private; load it from the book's files")
            return e.body["rule"]
    raise InvariantViolation(f"rule {rule_id} v{version} is not registered in {book_id}")
