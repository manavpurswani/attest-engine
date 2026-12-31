"""The confirmation overlay: label an existing idea from pre-registered evidence checks.

This module never creates an idea. It reads ideas from the ledger, applies the
rules registered for the idea's trade type, and writes one label per rule. Labels:

* ``confirmed``     the evidence moved in the idea's direction beyond the threshold
* ``contradicted``  it moved against the idea beyond the threshold
* ``neutral``       it did not move beyond the threshold either way
* ``not_evaluated`` the check could not be run honestly (missing data, a recorded gap,
                    a silent collector, a quarantined feed, a frozen overlay). Never a guess.

Measurement reads only records ingested before the decision time (observed mode),
compares the current window with the entity's own previous windows of the same
length (whole weeks, so every window holds each weekday equally), and freezes the
exact records it used in a snapshot cited by the label.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from attest import switches
from attest.core import parse_iso
from attest.ledger import Entry, Ledger
from attest.registry import COLLECTABLE, Registry
from attest.store import EvidenceStore, Record

#: SEC Standard Industrial Classification codes mapped to the trade types rules use.
SIC_TRADE_TYPES = {
    "4512": "airline", "4513": "airline", "4522": "airline",
    "1311": "energy_producer", "1381": "energy_producer",
    "2911": "energy_refiner",
    "4412": "tanker_shipping", "4400": "tanker_shipping",
    "0100": "agricultural_exporter", "2070": "agricultural_exporter",
    "6331": "insurer", "6311": "insurer",
    "3674": "semiconductor_supply_chain",
}


MARKER_FLAGS = ("empty_snapshot", "empty_window")


def trade_type_from_sic(sic: str | None) -> str:
    return SIC_TRADE_TYPES.get(str(sic or ""), "unclassified")


@dataclass
class Measurement:
    label: str
    reason: str
    numbers: dict[str, Any] = field(default_factory=dict)
    records: list[Record] = field(default_factory=list)


def _selectors(rule: dict[str, Any], ticker: str) -> tuple[str, list[str]] | None:
    link = rule["entity_link"]
    fieldname = link.get("field", "entity_id")
    if fieldname not in ("entity_id", "region"):
        raise ValueError("entity_link.field must be entity_id or region")
    if link.get("same_as_ticker"):
        return fieldname, [ticker]
    ids = (link.get("map") or {}).get(ticker)
    if not ids:
        return None
    return fieldname, list(ids)


def _count(records: Sequence[Record], measure: str) -> float:
    if measure == "distinct_entities":
        return float(len({r.entity_id for r in records if r.entity_id}))
    if measure == "sum_payload":
        # Records whose value is a mean (camera occupancy) carry an additive sum_value.
        return float(sum(float(r.payload.get("sum_value", r.payload.get("value", 0)) or 0)
                         for r in records))
    return float(sum(1 for r in records if "empty_snapshot" not in r.quality_flags))


def measure(store: EvidenceStore, registry: Registry, rule: dict[str, Any], idea: Entry, *,
            decision_time: datetime, max_silence: timedelta | None = None) -> Measurement:
    """Run one pre-registered check for one idea, reading only what was known then."""
    feed_id = rule["feed"]
    feed = registry.feeds.get(feed_id)
    if feed is None or feed.status not in COLLECTABLE | {"restricted"}:
        return Measurement("not_evaluated", f"feed {feed_id} is quarantined or unregistered")
    if feed.role != "alternative":
        return Measurement("not_evaluated", "overlay checks must use alternative data")
    sel = _selectors(rule, idea.body["ticker"])
    if sel is None:
        return Measurement("not_evaluated",
                           f"no public entity link for {idea.body['ticker']} in this rule")
    fieldname, ids = sel
    w = timedelta(days=int(rule["window_days"]))
    k = int(rule["baseline"].get("windows", 8))
    first = decision_time - w * (k + 1)
    windows = [(decision_time - w * (i + 1), decision_time - w * i) for i in range(k + 1)]

    # Silence is not absence: the feed must have produced *something* in the current
    # window, for any entity, or we cannot tell "no activity" from "no collection".
    alive = store.query(as_of=decision_time, feed_id=feed_id, start=windows[0][0],
                        end=decision_time, limit=1)
    if not alive:
        return Measurement("not_evaluated", "feed silent in the current window")
    if max_silence is not None:
        last = store.query(as_of=decision_time, feed_id=feed_id,
                           start=decision_time - max_silence, end=decision_time, limit=1)
        if not last:
            return Measurement("not_evaluated", "collector silent beyond its limit")

    # Recorded gaps: if one touches the current window the check cannot run; baseline
    # windows that touch a gap are dropped, as long as enough clean ones remain.
    gaps = store.gaps(feed_id, as_of=decision_time, start=first, end=decision_time)
    def touches(ws: datetime, we: datetime) -> bool:
        return any(parse_iso(g["window_start"]) < we and parse_iso(g["window_end"]) > ws
                   for g in gaps)
    if touches(*windows[0]):
        return Measurement("not_evaluated", "a recorded gap overlaps the current window",
                           {"gaps": [g["gap_id"] for g in gaps]})
    dropped = [w_ for w_ in windows[1:] if touches(*w_)]
    min_windows = int(rule["baseline"].get("min_windows", max(4, k // 2)))
    if k - len(dropped) < min_windows:
        return Measurement("not_evaluated",
                           f"only {k - len(dropped)} clean baseline windows; the rule needs "
                           f"{min_windows}", {"gaps": [g["gap_id"] for g in gaps]})
    windows = [windows[0]] + [w_ for w_ in windows[1:] if w_ not in dropped]

    # Markers that say "the feed was read and saw nothing" prove the feed was alive
    # (above) but are never counted as activity.
    exclude = tuple(rule.get("exclude_flags", ("suspect_mmsi", "stale_position"))) + \
        MARKER_FLAGS
    records: list[Record] = []
    for ident in ids:
        kwargs = {"region": ident} if fieldname == "region" else {"entity_id": ident}
        records += store.query(as_of=decision_time, feed_id=feed_id, start=first,
                               end=decision_time, exclude_flags=exclude, **kwargs)
    m = rule.get("measure", "record_count")
    counts = []
    for ws, we in windows:
        in_w = [r for r in records if ws <= r.event_time < we]
        counts.append(_count(in_w, m))
    current, base = counts[0], counts[1:]
    n_empty = sum(1 for c in base if c == 0)
    numbers: dict[str, Any] = {"current": current, "baseline": base, "measure": m,
                               "baseline_windows_dropped_for_gaps": len(dropped),
                               "window_days": int(rule["window_days"]), "n_records":
                               len(records), "selectors": ids}
    if n_empty > len(base) // 2:
        return Measurement("not_evaluated", "baseline too sparse", numbers, records)
    mean = sum(base) / len(base)
    var = sum((c - mean) ** 2 for c in base) / (len(base) - 1)
    sd = math.sqrt(var)
    if sd == 0:
        return Measurement("not_evaluated", "baseline has no variation", numbers, records)
    z = (current - mean) / sd
    numbers.update({"baseline_mean": mean, "baseline_sd": sd, "z": z})
    thr = float(rule["threshold"]["z"])
    sign = 1 if rule.get("direction", "higher_supports_long") == "higher_supports_long" else -1
    supports = sign * z if idea.body["direction"] == "long" else -sign * z
    if supports >= thr:
        label = "confirmed"
    elif supports <= -thr:
        label = "contradicted"
    else:
        label = "neutral"
    return Measurement(label, f"z = {z:+.2f} against threshold {thr}", numbers, records)


def label_idea(store: EvidenceStore, registry: Registry, ledger: Ledger, book_id: str,
               idea: Entry, *, frozen: bool = False,
               max_silence: dict[str, timedelta] | None = None,
               blocked_feeds: dict[str, str] | None = None) -> list[Entry]:
    """Write one label per active rule for the idea's trade type (or one not_evaluated)."""
    decision_time = parse_iso(idea.body["decision_time"])
    rules = [e for e in ledger.active_rules(book_id, at=decision_time).values()
             if e.body["trade_type"] == idea.body["trade_type"]]
    base = {"idea_id": idea.body["idea_id"], "decision_time": idea.body["decision_time"],
            "read_mode": "observed"}
    if frozen:
        return [ledger.append(book_id, "label", base | {
            "rule_id": None, "rule_version": None, "label": "not_evaluated",
            "reason": "overlay frozen by a kill rule"})]
    if not rules:
        return [ledger.append(book_id, "label", base | {
            "rule_id": None, "rule_version": None, "label": "not_evaluated",
            "reason": f"no registered rule for trade type {idea.body['trade_type']}"})]
    out = []
    released = switches.state(ledger, book_id).released
    for r in rules:
        rule = r.body.get("rule")
        if rule is None:
            raise ValueError("rule text is private; pass it in from the book's files")
        silence = (max_silence or {}).get(rule["feed"])
        block = (blocked_feeds or {}).get(rule["feed"])
        feed = registry.feeds.get(rule["feed"])
        if not block and feed is not None and feed.quarantined_on_intake \
                and rule["feed"] not in released:
            block = ("feed quarantined on intake: a written review must release it for this "
                     "book (attest book lift <book> release_feed --feed ...)")
        if block:
            m = Measurement("not_evaluated", block)
        else:
            m = measure(store, registry, rule, idea, decision_time=decision_time,
                        max_silence=silence)
        body = base | {"rule_id": r.body["rule_id"], "rule_version": r.body["version"],
                       "rule_sha256": r.body["rule_sha256"], "epoch": r.body["epoch"],
                       "label": m.label, "reason": m.reason, "numbers": m.numbers}
        if m.records:
            snap = store.snapshot(m.records, as_of=decision_time, mode="observed",
                                  query={"rule": r.body["rule_id"],
                                         "idea": idea.body["idea_id"]})
            body |= {"snapshot_id": snap.snapshot_id, "snapshot_sha256": snap.content_sha256,
                     "flags_seen": sorted({f for x in m.records for f in x.quality_flags})}
        elif m.label != "not_evaluated":
            raise AssertionError("an evaluated label must come with its records")
        out.append(ledger.append(book_id, "label", body))
    return out
