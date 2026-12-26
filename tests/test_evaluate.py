"""Evaluation statistics: known answers on hand-built samples."""

import numpy as np

from attest.evaluate import (
    POOLED,
    EvalPlan,
    Item,
    base_track_record,
    evaluate_overlay,
    holm,
    max_drawdown,
    pooled_label,
    stratified_perm_p,
)


def rows_with(effect, n_dates=60, per_date=6, seed=0, noise=0.05):
    rng = np.random.default_rng(seed)
    rows = []
    for d in range(n_dates):
        dt = f"2024-{1 + d // 28:02d}-{1 + d % 28:02d}T21:00:00.000000Z"
        market = rng.normal(0, 0.03)
        for k in range(per_date):
            lab = ("confirmed", "neutral", "contradicted")[k % 3]
            shift = {"confirmed": effect, "neutral": 0.0, "contradicted": -effect}[lab]
            x = market + shift + rng.normal(0, noise)
            rows.append({"idea_id": f"{d}-{k}", "decision_time": dt,
                         "labels": {"r1@v1": {"label": lab, "epoch": 1}},
                         "outcome": {"excess_return": x, "benchmark_return": market,
                                     "return": x, "traded": True,
                                     "price_times": [dt, dt]}})
    return rows


def test_strong_effect_is_positive():
    res = evaluate_overlay(rows_with(0.05), rules_tried=1)
    pooled = next(r for r in res if r.name == POOLED)
    assert pooled.conclusion == "positive", pooled.reasons


def test_no_effect_with_lots_of_data_is_negative():
    res = evaluate_overlay(rows_with(0.0, n_dates=200, noise=0.01), rules_tried=1,
                           plan=EvalPlan(min_effect=0.005))
    assert res[0].conclusion == "negative", res[0].reasons


def test_small_sample_is_inconclusive():
    res = evaluate_overlay(rows_with(0.05, n_dates=10), rules_tried=1)
    assert res[0].conclusion == "inconclusive" and "too few" in res[0].reasons[0]


def test_rules_tried_raise_the_bar():
    rows = rows_with(0.012, n_dates=80, noise=0.05, seed=3)
    one = evaluate_overlay(rows, rules_tried=1)[0]
    many = evaluate_overlay(rows, rules_tried=40)[0]
    assert many.p_adjusted >= one.p_adjusted
    assert many.p_adjusted > 0.05 or one.p_adjusted < 0.05


def test_holm():
    assert holm([0.01, 0.04, None], 2) == [0.02, 0.04, None]
    assert holm([0.01], 10) == [0.1]


def test_stratified_permutation_ignores_date_effects():
    # Every confirmed idea sits on a good date: a naive test would call it significant.
    items = []
    for d in range(30):
        good = d % 2 == 0
        for _ in range(4):
            lab = "confirmed" if good else "neutral"
            items.append(Item(lab, 0.05 if good else -0.05, f"d{d}", 0.0))
        items.append(Item("neutral", 0.05 if good else -0.05, f"d{d}", 0.0))
    p = stratified_perm_p(items, "confirmed", "neutral", np.random.default_rng(0), 500)
    assert p > 0.2


def test_pooled_label_rules():
    assert pooled_label(["confirmed", "neutral"]) == "confirmed"
    assert pooled_label(["contradicted", "not_evaluated"]) == "contradicted"
    assert pooled_label(["confirmed", "contradicted"]) is None
    assert pooled_label(["not_evaluated"]) == "not_evaluated"
    assert pooled_label(["neutral", "neutral"]) == "neutral"


def test_new_epoch_resets_evidence():
    rows = rows_with(0.05)
    for r in rows[: len(rows) // 2]:
        r["labels"]["r1@v1"]["epoch"] = 1
    for r in rows[len(rows) // 2:]:
        r["labels"]["r1@v1"]["epoch"] = 2
    res = evaluate_overlay(rows, rules_tried=1)
    rule = next(r for r in res if r.name == "r1@v1")
    assert rule.epoch == 2
    assert sum(g.n for g in rule.groups.values()) == len(rows) // 2


def test_base_record_and_drawdown():
    rows = rows_with(0.0)
    rec = base_track_record(rows)
    assert rec.n_ideas == len(rows) and rec.ci is not None
    dd = max_drawdown([{"outcome": {"return": r, "price_times": ["a", str(i)]}}
                       for i, r in enumerate([0.1, -0.5, 0.2])], book_fraction=1.0)
    assert abs(dd - 0.5) < 1e-9
