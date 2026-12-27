"""The untouched holdout: the paper trades after the pre-registered judgment.

The overlay is judged once, at the planned number of paper trades (see
``monitor.check_overlay_useful``). The next ``EvalPlan.holdout_trades`` paper trades,
decided after that judgment, are the holdout. Until the holdout is complete their
outcomes are **sealed**: ``paper.book_record`` hides every outcome recorded after the
judgment, so reports, the terminal interface and the research assistant cannot show
them. When the last holdout trade closes, the monitor opens the holdout by itself,
evaluates it once with the same method, and writes a ``holdout_opened`` entry. The
ledger accepts that entry once per book. No person chooses when to look.

What sealing does not do: the ledger stores each outcome as it happens, so the owner
can still read raw entries with ``attest ledger export``. Sealing keeps the summary
statistics out of every report and interface until the holdout opens; the ledger's
timestamps show whether anything was published before that.
"""

from __future__ import annotations

from typing import Any

from attest.core import parse_iso
from attest.evaluate import POOLED, EvalPlan, evaluate_overlay


def verdict_time(entries: list[Any]) -> str | None:
    """When the overlay was judged (the first verdict entry), as an ISO string."""
    from attest.switches import ACTIONS

    for e in entries:
        if e.kind == "kill_switch" and ACTIONS.get(e.body.get("action"), ("",))[0] == "verdict":
            return e.recorded_at.isoformat()
    return None


def holdout_rows(rows: list[dict[str, Any]], judged_at: str,
                 n: int) -> tuple[list[dict[str, Any]], int]:
    """The ideas in the holdout and how many of its ``n`` paper trades have closed.

    The holdout is every idea decided after the judgment, in decision order, up to and
    including the one that makes the ``n``-th paper trade. Ideas decided before the
    judgment whose trades closed after it belong to neither sample.
    """
    cut = parse_iso(judged_at)
    later = sorted((r for r in rows if parse_iso(r["decision_time"]) > cut),
                   key=lambda r: parse_iso(r["decision_time"]))
    out: list[dict[str, Any]] = []
    traded = 0
    for r in later:
        if traded >= n:
            break
        out.append(r)
        if r["action"] == "entered":
            traded += 1
    closed = sum(1 for r in out if r["outcome"] and r["outcome"].get("traded"))
    return out, closed


def evaluate_holdout(rows: list[dict[str, Any]], *, rules_tried: int, plan: EvalPlan,
                     judged_diff: float | None) -> dict[str, Any]:
    tests = evaluate_overlay(rows, rules_tried=rules_tried, plan=plan)
    pooled = next(t for t in tests if t.name == POOLED)
    diff = pooled.diff_confirmed.get("mean")
    same = None if diff is None or judged_diff is None else (diff > 0) == (judged_diff > 0)
    return {"conclusion": pooled.conclusion, "n_confirmed": pooled.groups["confirmed"].n,
            "n_neutral": pooled.groups["neutral"].n, "diff": diff,
            "ci": pooled.diff_confirmed.get("ci"), "p_adjusted": pooled.p_adjusted,
            "judged_diff": judged_diff, "same_sign": same}
