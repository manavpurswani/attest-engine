"""Feed registry: what each feed is, its terms as read on its live pages, and the gate.

The gate is the single check every collector and intake path calls before it
touches the network or the store. A feed passes only when:

* its terms status is ``open`` or ``open_with_conditions``; or
* its status is ``restricted`` and a book's ledger holds a ``feed_exception`` entry
  approved by the owner for exactly the current terms text (if the terms entry is
  edited, its hash changes and the exception lapses).

``conflicting``, ``blocked`` and ``unverified`` never pass.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date
from importlib import resources
from pathlib import Path
from typing import Any

import yaml

from attest.core import AttestError, hash_obj

COLLECTABLE = {"open", "open_with_conditions"}
STATUSES = COLLECTABLE | {"restricted", "conflicting", "blocked", "unverified"}
ROLES = {"base", "alternative"}
HISTORY = {"recoverable", "forward_only", "unverified", "n/a"}
VERDICTS = {"not_evaluated", "useful", "not_useful", "forward_only_insufficient"}
CONSTRAINTS = {"no_ml_training", "no_assistant_access", "no_redistribution",
               "delete_on_license_end"}
REQUIRED = ("name", "role", "measures", "operator", "endpoint", "terms", "history",
            "latency", "rate_limit", "coverage", "biases", "crowding", "linked_trade_types",
            "evaluation")


class TermsBlocked(AttestError):
    """The feed's terms do not allow collection. Nothing was fetched."""


@dataclass(frozen=True)
class Feed:
    feed_id: str
    raw: dict[str, Any]

    @property
    def role(self) -> str:
        return self.raw["role"]

    @property
    def quarantined_on_intake(self) -> bool:
        """New feeds held back from labels until a book's written review releases them."""
        return self.raw.get("intake") == "quarantined"

    @property
    def name(self) -> str:
        return self.raw["name"]

    @property
    def terms(self) -> dict[str, Any]:
        return self.raw["terms"]

    @property
    def status(self) -> str:
        return self.terms["status"]

    @property
    def synthetic(self) -> bool:
        return bool(self.raw.get("synthetic"))

    @property
    def constraints(self) -> frozenset[str]:
        return frozenset(self.raw.get("constraints", []))

    @property
    def key_env(self) -> str | None:
        return self.raw.get("key_env")

    @property
    def terms_ref(self) -> str:
        """``feed@hash``: changes whenever the recorded terms change."""
        return f"{self.feed_id}@{hash_obj(self.terms)[:16]}"

    @property
    def checked(self) -> date:
        c = self.terms["checked"]
        return c if isinstance(c, date) else date.fromisoformat(str(c))


@dataclass
class Registry:
    feeds: dict[str, Feed]
    exceptions: list[dict[str, Any]] = field(default_factory=list)

    def get(self, feed_id: str) -> Feed:
        try:
            return self.feeds[feed_id]
        except KeyError:
            raise TermsBlocked(
                f"feed {feed_id!r} has no registry entry, so it is not collected") from None

    def role(self, feed_id: str) -> str | None:
        f = self.feeds.get(feed_id)
        return f.role if f else None

    def add_exceptions(self, entries: Iterable[dict[str, Any]]) -> None:
        self.exceptions.extend(entries)

    def exception_for(self, feed: Feed) -> dict[str, Any] | None:
        for e in self.exceptions:
            if e.get("feed") == feed.feed_id and e.get("terms_ref") == feed.terms_ref:
                return e
        return None

    def gate(self, feed_id: str) -> Feed:
        """Return the feed if collection is allowed; raise TermsBlocked otherwise."""
        feed = self.get(feed_id)
        status = feed.status
        if status in COLLECTABLE:
            return feed
        if status == "restricted":
            if self.exception_for(feed):
                return feed
            raise TermsBlocked(
                f"{feed_id}: terms are restricted ({feed.terms.get('summary', '').strip()[:160]}"
                "...). Collection needs an owner-approved feed_exception in a private book's "
                f"ledger for terms {feed.terms_ref}.")
        reason = feed.terms.get("blocked_reason") or feed.terms.get("summary", "")
        raise TermsBlocked(f"{feed_id}: terms status is {status!r}. {reason.strip()}")

    def stale(self, today: date, max_age_days: int = 90) -> list[Feed]:
        """Feeds whose terms were last checked more than ``max_age_days`` ago."""
        return [f for f in self.feeds.values() if not f.synthetic
                and (today - f.checked).days > max_age_days]


def validate_entry(feed_id: str, d: dict[str, Any]) -> list[str]:
    problems = []
    for k in REQUIRED:
        if k not in d:
            problems.append(f"{feed_id}: missing {k}")
    if problems:
        return problems
    if d["role"] not in ROLES:
        problems.append(f"{feed_id}: role must be one of {sorted(ROLES)}")
    t = d["terms"]
    if t.get("status") not in STATUSES:
        problems.append(f"{feed_id}: terms.status must be one of {sorted(STATUSES)}")
    for k in ("summary", "checked"):
        if not t.get(k):
            problems.append(f"{feed_id}: terms.{k} is required")
    if not d.get("synthetic") and t.get("status") in COLLECTABLE | {"restricted"} \
            and d.get("endpoint") != "file" and not t.get("sources"):
        problems.append(f"{feed_id}: a collectable feed needs the live pages its terms came from")
    if t.get("status") in {"blocked", "conflicting"} and not t.get("blocked_reason"):
        problems.append(f"{feed_id}: a blocked feed must say why")
    if t.get("status") == "restricted" and not t.get("exception"):
        problems.append(f"{feed_id}: a restricted feed must describe its approved exception")
    if d["history"] not in HISTORY:
        problems.append(f"{feed_id}: history must be one of {sorted(HISTORY)}")
    if d["evaluation"].get("verdict") not in VERDICTS:
        problems.append(f"{feed_id}: evaluation.verdict must be one of {sorted(VERDICTS)}")
    if not d["evaluation"].get("reason"):
        problems.append(f"{feed_id}: evaluation needs a reason")
    bad = set(d.get("constraints", [])) - CONSTRAINTS
    if bad:
        problems.append(f"{feed_id}: unknown constraints {sorted(bad)}")
    return problems


def _read_yaml(path_or_text: Path | str) -> dict[str, Any]:
    text = Path(path_or_text).read_text("utf-8") if isinstance(path_or_text, Path) \
        else path_or_text
    return yaml.safe_load(text) or {}


def load_registry(private_path: Path | None = None) -> Registry:
    """The public registry, plus private feed entries (for a private book) if given.

    Private entries may add feeds; they may not loosen a public feed's terms.
    """
    text = resources.files("attest.registry").joinpath("feeds.yaml").read_text("utf-8")
    data = _read_yaml(text)
    feeds_raw: dict[str, dict[str, Any]] = dict(data["feeds"])
    if private_path is not None and private_path.exists():
        private = _read_yaml(private_path).get("feeds", {}) or {}
        for fid, d in private.items():
            if fid in feeds_raw:
                raise AttestError(
                    f"private registry may not override public feed {fid!r}; add a new id")
            d = dict(d)
            d["private"] = True
            feeds_raw[fid] = d
    problems = [p for fid, d in feeds_raw.items() for p in validate_entry(fid, d)]
    if problems:
        raise AttestError("feed registry is invalid:\n  " + "\n  ".join(problems))
    return Registry({fid: Feed(fid, d) for fid, d in feeds_raw.items()})
