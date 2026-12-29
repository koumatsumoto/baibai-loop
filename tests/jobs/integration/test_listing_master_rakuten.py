"""Read the fixed legacy packet without maintaining a retired broker writer."""

from dataclasses import replace
from datetime import timedelta
from hashlib import sha256

from tests.jobs.integration.test_listing_master_current import (
    _AT,
    _DAY,
    _JP,
    _US,
    _refresh,
    _Store,
    read_current_listing_master,
)

from baibai_engine.machine_analysis.observations.stocks.listing_master import (
    ObservedListing,
    refresh_listing_slice,
)
from baibai_engine.machine_analysis.observations.stocks.listing_master_file import (
    CurrentListingMarket,
    CurrentRakutenScope,
    NasdaqDirectoryVersion,
    RakutenBrokerRow,
    active_us_listing_ids,
    active_us_listing_sha256,
    decode_current_listing_master,
    encode_current_listing_master,
    read_bound_rakuten_scope,
)

_BW = ObservedListing(("XNYS", "BW"), "Synthetic BW", "not_flagged_fund")
_CLASS = ObservedListing(("XNYS", "BRK.B"), "Synthetic separate Class B", "not_flagged_fund")
_CATALOG_AT = _AT + timedelta(minutes=5)
_EXCLUSIONS_AT = _AT + timedelta(minutes=10)
_CUTOFF = _AT + timedelta(minutes=45)


def legacy_us_listing(observations, *, day=_DAY, received=_AT, previous=None):
    """Build a synthetic, already-retained Nasdaq packet for historical decoding only."""
    native_minute = f"{day:%m%d%Y}{received:%H:%M}"
    digest = sha256(native_minute.encode()).hexdigest()
    return CurrentListingMarket(
        refresh_listing_slice(
            previous.slice if previous is not None else None,
            market="US",
            session=day,
            observations=observations,
            complete=True,
        ),
        "nasdaq-trader",
        received,
        len(observations),
        (
            NasdaqDirectoryVersion("nasdaqlisted.txt", native_minute, digest),
            NasdaqDirectoryVersion("otherlisted.txt", native_minute, digest),
        ),
    )


def _fixed_packet():
    store = _Store()
    assert _refresh(store, "JP", (_JP,)) == "updated"
    markets = read_current_listing_master(store)
    old = legacy_us_listing((_US, _BW, _CLASS))
    ids = active_us_listing_ids(old)
    rows = (
        RakutenBrokerRow(_US.key, ids[_US.key], "AAA", "buy_suspended"),
        RakutenBrokerRow(_CLASS.key, ids[_CLASS.key], "BRK B", "catalog_target"),
        RakutenBrokerRow(_BW.key, ids[_BW.key], "BW", "sell_only"),
    )
    scope = CurrentRakutenScope(
        _DAY,
        _CATALOG_AT,
        _EXCLUSIONS_AT,
        2,
        2,
        active_us_listing_sha256(ids),
        tuple(sorted(rows, key=lambda row: row.listing_key)),
    )
    markets["US"] = replace(old, rakuten=scope)
    body = encode_current_listing_master(markets)
    return decode_current_listing_master(body), body


def _read(current, *, session=_DAY, cutoff=_CUTOFF):
    return read_bound_rakuten_scope(current, session=session, cutoff=cutoff)


def _change(current, rows, *, day=_DAY, received=_AT + timedelta(minutes=20)):
    return replace(
        current,
        slice=refresh_listing_slice(
            current.slice, market="US", session=day, observations=rows, complete=True
        ),
        received_at=received,
        received_count=len(rows),
    )


def test_fixed_packet_keeps_original_scope_and_identity():
    markets, body = _fixed_packet()
    scope = _read(markets["US"])
    assert scope is not None
    assert (scope.catalog_count, scope.exclusions_count) == (2, 2)
    assert (scope.catalog_received_at, scope.exclusions_received_at) == (
        _CATALOG_AT,
        _EXCLUSIONS_AT,
    )
    assert {(row.listing_key, row.broker_symbol, row.state) for row in scope.rows} == {
        (_US.key, "AAA", "buy_suspended"),
        (_CLASS.key, "BRK B", "catalog_target"),
        (_BW.key, "BW", "sell_only"),
    }
    assert markets["JP"].rakuten is None
    assert encode_current_listing_master(markets) == body
    assert _read(markets["US"], cutoff=_EXCLUSIONS_AT - timedelta(seconds=1)) is None
    assert _read(markets["US"], cutoff=_EXCLUSIONS_AT) == scope
    assert _read(markets["US"], cutoff=_CUTOFF + timedelta(days=3)) == scope
    assert _read(markets["US"], session=_DAY + timedelta(days=3)) is None


def test_old_scope_cannot_authorize_reused_or_newly_active_identity():
    markets, _ = _fixed_packet()
    current = markets["US"]
    replaced_issue = replace(_US, security_name="Different security on the same key")
    announced = ObservedListing(("XNAS", "NEXT"), "Recognized after capture", "not_flagged_fund")
    for observations in ((_BW, _CLASS, replaced_issue), (_US, _BW, _CLASS, announced)):
        changed = _change(current, observations)
        assert changed.rakuten == current.rakuten
        assert _read(changed) is None


def test_unrelated_unsupported_venue_does_not_change_fixed_scope():
    markets, _ = _fixed_packet()
    current = markets["US"]
    unrelated = ObservedListing(("IEXG", "OTHER"), "Outside broker matching", "not_flagged_fund")
    changed = _change(current, (_US, _BW, _CLASS, unrelated))
    assert _read(changed) == _read(current)


def test_wrong_bound_identity_is_not_a_verified_scope():
    markets, _ = _fixed_packet()
    current = markets["US"]
    scope = current.rakuten
    assert scope is not None
    first, *remaining = scope.rows
    broken = replace(scope, rows=(replace(first, instrument_id="wrong-id"), *remaining))
    assert _read(replace(current, rakuten=broken)) is None
