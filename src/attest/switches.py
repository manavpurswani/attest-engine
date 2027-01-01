"""Kill-switch state of a book, read back from its ledger.

Every kill rule acts by writing a ``kill_switch`` entry; nothing is held in memory or
in a config file. The state of a book is whatever its ledger says, so a reviewer with
the exported ledger can see when trading paused, why, and what review lifted it.

Actions come in pairs. Lifting a pause that protects money or data integrity (paused
trades, a frozen overlay, a quarantined feed) needs a written review note in the same
book, pointed at by ``review``. Paused labels lift on their own once the collector is
heard from again, because the label check itself refuses to run on a silent feed.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from attest.ledger import Ledger

#: action -> (what it switches, on or off)
ACTIONS: dict[str, tuple[str, bool]] = {
    "pause_new_trades": ("trades", True),
    "resume_trades": ("trades", False),
    "freeze_overlay": ("overlay", True),
    "unfreeze_overlay": ("overlay", False),
    "pause_labels": ("labels", True),
    "resume_labels": ("labels", False),
    "quarantine_feed": ("quarantine", True),
    "release_feed": ("quarantine", False),
    "overlay_not_useful": ("verdict", True),
    "overlay_judged_useful": ("verdict", True),
}
FEED_SCOPED = frozenset({"pause_labels", "resume_labels", "quarantine_feed", "release_feed"})
NEEDS_REVIEW = frozenset({"resume_trades", "unfreeze_overlay", "release_feed"})


@dataclass
class SwitchState:
    trades_paused: str | None = None
    overlay_frozen: str | None = None
    labels_paused: dict[str, str] = field(default_factory=dict)
    quarantined: dict[str, str] = field(default_factory=dict)
    #: feeds a written review released (needed for feeds quarantined on intake)
    released: set[str] = field(default_factory=set)
    overlay_not_useful: dict[str, Any] | None = None
    #: the one-time judgment at the pre-registered number of paper trades, either way
    overlay_verdict: dict[str, Any] | None = None

    def blocked_feeds(self) -> dict[str, str]:
        """Feeds the overlay must not read right now, with the reason."""
        out = {f: f"labels paused: {r}" for f, r in self.labels_paused.items()}
        out.update({f: f"feed quarantined: {r}" for f, r in self.quarantined.items()})
        return out

    def to_dict(self) -> dict[str, Any]:
        return {"trades_paused": self.trades_paused, "overlay_frozen": self.overlay_frozen,
                "labels_paused": dict(self.labels_paused),
                "quarantined": dict(self.quarantined),
                "released": sorted(self.released),
                "overlay_not_useful": self.overlay_not_useful,
                "overlay_verdict": self.overlay_verdict}


def state(ledger: Ledger, book_id: str) -> SwitchState:
    st = SwitchState()
    for e in ledger.entries(book_id, kinds=("kill_switch",)):
        b = e.body
        what, on = ACTIONS[b["action"]]
        reason = f"{b['trigger']} ({e.recorded_at:%Y-%m-%d})"
        if what == "trades":
            st.trades_paused = reason if on else None
        elif what == "overlay":
            st.overlay_frozen = reason if on else None
        elif what == "labels":
            if on:
                st.labels_paused[b["feed"]] = reason
            else:
                st.labels_paused.pop(b["feed"], None)
        elif what == "quarantine":
            if on:
                st.quarantined[b["feed"]] = reason
                st.released.discard(b["feed"])
            else:
                st.quarantined.pop(b["feed"], None)
                st.released.add(b["feed"])
        elif what == "verdict" and st.overlay_verdict is None:  # judged once only
            st.overlay_verdict = {"action": b["action"], "trigger": b["trigger"],
                                  "detail": b.get("detail"), "numbers": b.get("numbers"),
                                  "recorded_at": e.recorded_at.isoformat()}
            if b["action"] == "overlay_not_useful":
                st.overlay_not_useful = st.overlay_verdict
    return st
