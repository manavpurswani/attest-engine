"""Registry: every entry is complete, and the terms gate refuses what it should."""

from datetime import date

import pytest

from attest.core import AttestError
from attest.registry import COLLECTABLE, Feed, TermsBlocked, load_registry


def test_public_registry_is_valid(registry):
    assert registry.feeds  # loading validates every entry


def test_every_real_feed_cites_live_pages_and_a_check_date(registry):
    for f in registry.feeds.values():
        if f.synthetic or f.raw["endpoint"] == "file":
            continue
        assert f.terms["sources"], f.feed_id
        assert all(s.startswith(("http://", "https://")) for s in f.terms["sources"])
        assert f.checked <= date.today()


@pytest.mark.parametrize("feed_id", ["opensky_aircraft", "marinecadastre_ais", "aisstream",
                                     "stooq_prices", "user_prices_csv"])
def test_blocked_conflicting_and_unverified_feeds_are_refused(registry, feed_id):
    with pytest.raises(TermsBlocked):
        registry.gate(feed_id)


def test_unknown_feed_is_refused(registry):
    with pytest.raises(TermsBlocked, match="no registry entry"):
        registry.gate("a_friend_who_works_at_the_port")


def test_restricted_feed_needs_exception_for_current_terms(registry):
    with pytest.raises(TermsBlocked, match="restricted"):
        registry.gate("massive_prices")
    feed = registry.get("massive_prices")
    registry.add_exceptions([{"feed": "massive_prices", "terms_ref": "massive_prices@stale"}])
    with pytest.raises(TermsBlocked):
        registry.gate("massive_prices")  # an exception for older terms does not count
    registry.add_exceptions([{"feed": "massive_prices", "terms_ref": feed.terms_ref}])
    assert registry.gate("massive_prices").feed_id == "massive_prices"


def test_open_feeds_pass(registry):
    for f in registry.feeds.values():
        if f.status in COLLECTABLE:
            assert registry.gate(f.feed_id) is f


def test_massive_prices_carries_its_constraints(registry):
    c = registry.get("massive_prices").constraints
    assert {"no_ml_training", "no_assistant_access", "no_redistribution"} <= c


def test_private_registry_cannot_loosen_public_terms(tmp_path):
    p = tmp_path / "feeds.yaml"
    p.write_text("feeds:\n  opensky_aircraft:\n    name: x\n")
    with pytest.raises(AttestError, match="may not override"):
        load_registry(p)


def test_private_registry_entries_are_validated(tmp_path):
    p = tmp_path / "feeds.yaml"
    p.write_text("feeds:\n  my_prices:\n    name: x\n    role: base\n")
    with pytest.raises(AttestError, match="missing"):
        load_registry(p)


def test_terms_ref_changes_when_terms_change(registry):
    f = registry.get("usgs_earthquakes")
    edited = Feed(f.feed_id, {**f.raw, "terms": {**f.terms, "summary": "changed"}})
    assert edited.terms_ref != f.terms_ref


def test_stale_terms_are_reported(registry):
    assert registry.stale(date(2026, 12, 27)) == []
    assert len(registry.stale(date(2027, 12, 27))) > 5
