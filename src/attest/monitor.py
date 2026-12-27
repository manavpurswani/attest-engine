"""Kill rules: checks that stop a book from trusting broken data or a failing method.

Each rule reads the store, registry and ledger as they are at ``now`` and returns a
finding. ``apply`` turns new findings into ledger entries (``kill_switch`` or
``rule_retired``); the book's behaviour then follows from the ledger alone (see
``attest.switches``). The thresholds come from the book's mandate (``kill_rules``),
which is hashed into the ledger before trading starts, so they cannot be loosened
after the fact without a logged mandate change.

| Trigger                          | Action                                         |
| -------------------------------- | ---------------------------------------------- |
| collector silent past its limit  | pause labels from that feed (lifts by itself)  |
| rule's recent record below floor | retire the rule, with the numbers              |
| feed terms changed or check due  | quarantine the feed until a written review     |
| paper drawdown past the limit    | pause new paper trades until a written review  |
| too many data-quality incidents  | freeze the overlay until a written review      |
| enough trades, overlay no better | record "overlay not useful" as the result      |
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any

import numpy as np

from attest import switches
from attest.core import InvariantViolation, parse_iso
from attest.evaluate import (
    POOLED,
    EvalPlan,
    cluster_diff,
    evaluate_overlay,
    max_drawdown,
    rule_items,
)
from attest.holdout import evaluate_holdout, holdout_rows
from attest.ledger import Entry, Ledger
from attest.paper import book_record
from attest.registry import COLLECTABLE, Registry
from attest.store import EvidenceStore

POLICY_KEYS = ("max_silence_hours", "silence_hours_by_feed", "retire_min_per_group",
               "retire_window", "retire_below", "quality_window_days",
               "max_quality_incidents", "judge_overlay_after_trades", "terms_max_age_days")


@dataclass(frozen=True)
class KillPolicy:
    max_silence_hours: float = 48.0
    silence_hours_by_feed: dict[str, float] = field(default_factory=dict)
    #: a rule is judged on its most recent ``retire_window`` labelled outcomes ...
    retire_window: int = 120
    #: ... once confirmed and neutral each have this many ...
    retire_min_per_group: int = 30
    #: ... and retired if the upper end of the 95% interval for confirmed minus
    #: neutral (excess return after costs) is below this.
    retire_below: float = 0.0
    max_drawdown: float = 0.20
    quality_window_days: int = 7
    max_quality_incidents: int = 5
    judge_overlay_after_trades: int = 200
    terms_max_age_days: int = 90

    @classmethod
    def from_mandate(cls, mandate: dict[str, Any] | None) -> KillPolicy:
        mandate = mandate or {}
        kr = dict(mandate.get("kill_rules") or {})
        unknown = set(kr) - set(POLICY_KEYS)
        if unknown:
            raise InvariantViolation(f"unknown kill_rules keys: {sorted(unknown)}")
        dd = (mandate.get("limits") or {}).get("max_drawdown_pct")
        if dd is not None:
            kr.setdefault("max_drawdown", float(dd) / 100)
        return cls(**kr)

    def silence_limit(self, feed_id: str) -> timedelta:
        return timedelta(hours=float(self.silence_hours_by_feed.get(feed_id,
                                                                    self.max_silence_hours)))


@dataclass
class Finding:
    trigger: str
    action: str
    detail: str
    feed: str | None = None
    rule: tuple[str, int] | None = None
    numbers: dict[str, Any] = field(default_factory=dict)
    #: already reflected in the ledger: reported, not written again
    active: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {"trigger": self.trigger, "action": self.action, "detail": self.detail,
                "feed": self.feed, "rule": list(self.rule) if self.rule else None,
                "numbers": self.numbers, "active": self.active}


def monitored_feeds(ledger: Ledger, book_id: str, at: datetime) -> dict[str, list[str]]:
    """Feeds the book's active rules read, mapped to the rules that read them."""
    out: dict[str, list[str]] = {}
    for (rid, ver), e in ledger.active_rules(book_id, at=at).items():
        out.setdefault(e.body["feed"], []).append(f"{rid}@v{ver}")
    return out


# --------------------------------------------------------------------- the rules
def check_silence(store: EvidenceStore, feeds: dict[str, list[str]], st: switches.SwitchState,
                  policy: KillPolicy, now: datetime) -> list[Finding]:
    out = []
    for feed, rules in sorted(feeds.items()):
        last = store.last_ingested(feed, as_of=now)
        limit = policy.silence_limit(feed)
        silent = last is None or now - last > limit
        nums = {"last_ingested": last.isoformat() if last else None,
                "limit_hours": limit.total_seconds() / 3600, "rules": rules}
        if silent:
            age = "never heard from" if last is None else \
                f"last record ingested {(now - last).total_seconds() / 3600:.0f} h ago"
            out.append(Finding("collector_silent", "pause_labels",
                               f"{feed}: {age}; limit {nums['limit_hours']:.0f} h. Labels "
                               "from it are 'not evaluated' until it is heard from again.",
                               feed=feed, numbers=nums, active=feed in st.labels_paused))
        elif feed in st.labels_paused:
            out.append(Finding("collector_recovered", "resume_labels",
                               f"{feed} is delivering again (last record {last:%Y-%m-%d %H:%M} "
                               "UTC)", feed=feed, numbers=nums))
    return out


def check_terms(store: EvidenceStore, registry: Registry, feeds: dict[str, list[str]],
                st: switches.SwitchState, policy: KillPolicy, today: date) -> list[Finding]:
    out = []
    for feed_id in sorted(feeds):
        feed = registry.feeds.get(feed_id)
        reason = None
        if feed is None:
            reason = "no longer in the feed registry"
        elif feed.status not in COLLECTABLE and registry.exception_for(feed) is None:
            reason = f"terms status is now '{feed.status}'"
        elif not feed.synthetic and (today - feed.checked).days > policy.terms_max_age_days:
            reason = (f"terms last checked {feed.checked} ({(today - feed.checked).days} days "
                      f"ago; the limit is {policy.terms_max_age_days})")
        else:
            old = [r for r in store.terms_refs(feed_id) if r != feed.terms_ref]
            if old:
                reason = ("the registry's terms changed since some records were collected "
                          f"(collected under {', '.join(old)}; now {feed.terms_ref})")
        if reason:
            out.append(Finding("terms_check_failed", "quarantine_feed",
                               f"{feed_id}: {reason}. Stop collecting and do not read it "
                               "until the terms are reviewed.", feed=feed_id,
                               active=feed_id in st.quarantined))
    return out


def check_drawdown(rows: list[dict[str, Any]], st: switches.SwitchState, policy: KillPolicy,
                   book_fraction: float) -> list[Finding]:
    traded = [r for r in rows if r["outcome"] and r["outcome"].get("traded")]
    dd = max_drawdown(traded, book_fraction)
    if dd is None or dd <= policy.max_drawdown:
        return []
    return [Finding("drawdown_limit", "pause_new_trades",
                    f"paper drawdown {dd:.1%} is past the {policy.max_drawdown:.0%} limit. New "
                    "paper trades stop until a written review.",
                    numbers={"max_drawdown": dd, "limit": policy.max_drawdown,
                             "traded_outcomes": len(traded)},
                    active=st.trades_paused is not None)]


def quality_incidents(store: EvidenceStore, feeds: list[str], now: datetime,
                      days: int) -> list[dict[str, Any]]:
    """Runs that ended partial or failed, plus gaps recorded outside any run."""
    since = now - timedelta(days=days)
    out = []
    for f in feeds:
        bad_runs = set()
        for r in store.runs(f, limit=5000):
            if parse_iso(r["started"]) < since or parse_iso(r["started"]) >= now:
                continue
            if r["status"] in ("partial", "failed"):
                bad_runs.add(r["run_id"])
                out.append({"feed": f, "kind": f"run {r['status']}", "id": r["run_id"],
                            "at": r["started"]})
        for g in store.gaps(f, as_of=now):
            if parse_iso(g["recorded_at"]) < since or g.get("run_id") in bad_runs:
                continue
            out.append({"feed": f, "kind": "gap", "id": g["gap_id"], "at": g["recorded_at"],
                        "reason": g["reason"]})
    return out


def check_quality(store: EvidenceStore, feeds: dict[str, list[str]], st: switches.SwitchState,
                  policy: KillPolicy, now: datetime) -> list[Finding]:
    inc = quality_incidents(store, sorted(feeds), now, policy.quality_window_days)
    if len(inc) <= policy.max_quality_incidents:
        return []
    return [Finding("data_quality_incidents", "freeze_overlay",
                    f"{len(inc)} data-quality incidents in {policy.quality_window_days} days "
                    f"(limit {policy.max_quality_incidents}). The overlay is frozen: every new "
                    "idea is labelled 'not evaluated' until a written review.",
                    numbers={"incidents": inc[:50], "count": len(inc)},
                    active=st.overlay_frozen is not None)]


def check_rules(ledger: Ledger, book_id: str, rows: list[dict[str, Any]], policy: KillPolicy,
                now: datetime, plan: EvalPlan) -> list[Finding]:
    out = []
    rng = np.random.default_rng(plan.seed)
    for (rid, ver) in sorted(ledger.active_rules(book_id, at=now)):
        items, epoch = rule_items(rows, f"{rid}@v{ver}")
        items = sorted(items, key=lambda i: parse_iso(i.cluster))[-policy.retire_window:]
        nc = sum(1 for i in items if i.label == "confirmed")
        nn = sum(1 for i in items if i.label == "neutral")
        if min(nc, nn) < policy.retire_min_per_group:
            continue
        d = cluster_diff(items, "confirmed", "neutral", rng, plan.n_boot)
        if d["ci"] is None or d["ci"][1] >= policy.retire_below:
            continue
        out.append(Finding(
            "rule_below_floor", "retire_rule",
            f"{rid} v{ver}: over its last {len(items)} labelled outcomes, confirmed minus "
            f"neutral is {d['mean']:+.2%} (95% interval {d['ci'][0]:+.2%} to "
            f"{d['ci'][1]:+.2%}), wholly below the {policy.retire_below:+.2%} floor.",
            rule=(rid, ver), numbers={"n_confirmed": nc, "n_neutral": nn, "epoch": epoch,
                                      "diff": d["mean"], "ci": list(d["ci"])}))
    return out


def check_overlay_useful(ledger: Ledger, book_id: str, rows: list[dict[str, Any]],
                         st: switches.SwitchState, policy: KillPolicy,
                         plan: EvalPlan) -> list[Finding]:
    """Judge the overlay once, at the pre-registered number of paper trades.

    The judgment waits until confirmed and neutral each have the planned number of
    outcomes, so an underpowered sample is never called a verdict. Whatever the
    answer, it is written once and later data never overturns it: results after the
    judgment point are reported, but they are exploration, not the test.
    """
    if st.overlay_verdict is not None:
        v = st.overlay_verdict
        return [Finding("overlay_judged", v["action"], str(v.get("detail")), active=True)]
    traded = [r for r in rows if r["outcome"] and r["outcome"].get("traded")]
    if len(traded) < policy.judge_overlay_after_trades:
        return []
    tests = evaluate_overlay(rows, rules_tried=ledger.rules_tried(book_id), plan=plan)
    pooled = next(t for t in tests if t.name == POOLED)
    nc, nn = pooled.groups["confirmed"].n, pooled.groups["neutral"].n
    nums = {"traded": len(traded), "conclusion": pooled.conclusion, "n_confirmed": nc,
            "n_neutral": nn, "diff": pooled.diff_confirmed.get("mean"),
            "ci": pooled.diff_confirmed.get("ci"), "p_adjusted": pooled.p_adjusted}
    if min(nc, nn) < plan.min_per_group:
        return [Finding("overlay_judgment_waiting", "none",
                        f"{len(traded)} paper trades reached, but confirmed ({nc}) and neutral "
                        f"({nn}) need {plan.min_per_group} outcomes each before the overlay "
                        "is judged.", numbers=nums, active=True)]
    if pooled.conclusion == "positive":
        return [Finding("overlay_judged", "overlay_judged_useful",
                        f"After {len(traded)} paper trades, confirmed ideas beat neutral ones "
                        f"after costs ({pct_s(nums['diff'])}, corrected p "
                        f"{nums['p_adjusted']:.3f}). This is the pre-registered judgment; it "
                        "is written once.", numbers=nums)]
    return [Finding("overlay_judged", "overlay_not_useful",
                    f"After {len(traded)} paper trades, confirmed ideas do not beat neutral "
                    f"ones after costs (pooled result: {pooled.conclusion}). The overlay is "
                    "reported as not useful. This is a finished, valid result.",
                    numbers=nums)]


def check_holdout(ledger: Ledger, book_id: str, rows: list[dict[str, Any]],
                  st: switches.SwitchState, plan: EvalPlan) -> list[Finding]:
    """Open the untouched holdout once, by itself, when its last paper trade closes."""
    if st.overlay_verdict is None or plan.holdout_trades <= 0:
        return []
    opened = ledger.entries(book_id, kinds=("holdout_opened",))
    if opened:
        return [Finding("holdout_opened", "none", opened[0].body.get("detail", ""),
                        numbers=opened[0].body.get("numbers"), active=True)]
    judged_at = st.overlay_verdict["recorded_at"]
    hold, closed = holdout_rows(rows, judged_at, plan.holdout_trades)
    if closed < plan.holdout_trades:
        return [Finding("holdout_sealed", "none",
                        f"{closed} of {plan.holdout_trades} holdout paper trades have closed. "
                        "Their outcomes stay sealed until the last one closes.",
                        numbers={"closed": closed, "needed": plan.holdout_trades},
                        active=True)]
    judged = (st.overlay_verdict.get("numbers") or {}).get("diff")
    nums = evaluate_holdout(hold, rules_tried=ledger.rules_tried(book_id), plan=plan,
                            judged_diff=judged)
    nums["holdout_trades"] = plan.holdout_trades
    nums["judged_at"] = judged_at
    sign = {True: "the same sign as", False: "the opposite sign to", None: "no comparison with"}
    detail = (f"Holdout of {plan.holdout_trades} paper trades after the judgment, opened once: "
              f"{nums['conclusion']}, confirmed minus neutral {pct_s(nums['diff'])}, "
              f"{sign[nums['same_sign']]} the judged sample.")
    return [Finding("holdout_opened", "open_holdout", detail, numbers=nums)]


def pct_s(x: float | None) -> str:
    return "n/a" if x is None else f"{x:+.2%}"


# ----------------------------------------------------------------------- driver
def check(store: EvidenceStore, registry: Registry, ledger: Ledger, book_id: str, *,
          now: datetime, policy: KillPolicy, plan: EvalPlan | None = None,
          max_open_positions: int = 10) -> list[Finding]:
    plan = plan or EvalPlan()
    st = switches.state(ledger, book_id)
    feeds = monitored_feeds(ledger, book_id, now)
    # Protection reads every outcome; rule retirement reads the sealed view, so the
    # rules stay fixed while the holdout runs and its numbers never leak through.
    rows = book_record(ledger, book_id, sealed=False)
    visible = book_record(ledger, book_id)
    today = now.date()
    return [
        *check_silence(store, feeds, st, policy, now),
        *check_terms(store, registry, feeds, st, policy, today),
        *check_drawdown(rows, st, policy, 1 / max(1, max_open_positions)),
        *check_quality(store, feeds, st, policy, now),
        *check_rules(ledger, book_id, visible, policy, now, plan),
        *check_overlay_useful(ledger, book_id, rows, st, policy, plan),
        *check_holdout(ledger, book_id, rows, st, plan),
    ]


def apply(ledger: Ledger, book_id: str, findings: list[Finding]) -> list[Entry]:
    """Write each new finding to the ledger. Lifting a protective pause is never automatic."""
    written = []
    for f in findings:
        if f.active:
            continue
        if f.action == "open_holdout":
            written.append(ledger.append(book_id, "holdout_opened", {
                "detail": f.detail, "trades": (f.numbers or {}).get("holdout_trades"),
                "numbers": f.numbers}))
            continue
        if f.action == "retire_rule":
            assert f.rule is not None
            written.append(ledger.append(book_id, "rule_retired", {
                "rule_id": f.rule[0], "version": f.rule[1], "reason": f.detail,
                "trigger": f.trigger, "numbers": f.numbers}))
            continue
        body: dict[str, Any] = {"trigger": f.trigger, "action": f.action, "detail": f.detail,
                                "numbers": f.numbers}
        if f.feed:
            body["feed"] = f.feed
        written.append(ledger.append(book_id, "kill_switch", body))
    return written


def lift(ledger: Ledger, book_id: str, action: str, review_text: str, *,
         feed: str | None = None) -> tuple[Entry, Entry]:
    """Write the review note and the entry that lifts a protective pause."""
    if action not in switches.NEEDS_REVIEW:
        raise InvariantViolation(f"{action} is not a pause that needs a review to lift")
    note = ledger.append(book_id, "review_note", {"text": review_text, "about": action,
                                                  "feed": feed})
    body: dict[str, Any] = {"trigger": "written_review", "action": action,
                            "review": note.entry_hash}
    if feed:
        body["feed"] = feed
    return note, ledger.append(book_id, "kill_switch", body)
