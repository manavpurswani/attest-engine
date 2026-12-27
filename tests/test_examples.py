"""The example book in docs/examples must pass the same checks the CLI applies."""

from pathlib import Path

from attest import ops
from attest.books import load_yaml, validate_mandate, validate_rule
from attest.evaluate import EvalPlan
from attest.ledger import validate_golive_criteria
from attest.monitor import KillPolicy

EXAMPLE = Path(__file__).resolve().parent.parent / "docs" / "examples" / "book"


def test_example_mandate_is_valid():
    m = load_yaml(EXAMPLE / "mandate.yaml")
    validate_mandate(m)
    cfg = ops.book_config(m)
    assert cfg.price_feed in m["allowed_feeds"]
    assert cfg.fundamentals_feed in m["allowed_feeds"]
    EvalPlan.from_mandate(m)
    KillPolicy.from_mandate(m)


def test_example_rules_are_valid():
    m = load_yaml(EXAMPLE / "mandate.yaml")
    rules = sorted((EXAMPLE / "rules").glob("*.yaml"))
    assert rules
    for path in rules:
        r = load_yaml(path)
        validate_rule(r)
        assert r["trade_type"] in set(m["paper"]["universe"].values())
        assert r["feed"] in m["allowed_feeds"]


def test_example_golive_has_no_dates():
    g = load_yaml(EXAMPLE / "golive.yaml")
    assert g["criteria"]
    validate_golive_criteria(g["criteria"])
    for c in g["criteria"]:
        assert set(c) == {"metric", "op", "value"}
        assert isinstance(c["value"], int | float)
