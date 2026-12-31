"""Read a fixed legacy packet without maintaining a retired broker writer."""

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta

from tests.helpers.legacy_us_listing import legacy_us_listing_bytes

from baibai_engine.machine_analysis.observations.stocks.listing_master import ListingMasterRow
from baibai_engine.machine_analysis.observations.stocks.listing_master_file import (
    decode_current_listing_master,
    encode_current_listing_master,
    read_bound_rakuten_scope,
)

_DAY = date(2026, 11, 27)
_AT = datetime(2026, 11, 27, 23, tzinfo=UTC)
_US_KEY = ("XNAS", "AAA")
_BW_KEY = ("XNYS", "BW")
_CLASS_KEY = ("XNYS", "BRK.B")
_CATALOG_AT = _AT + timedelta(minutes=5)
_EXCLUSIONS_AT = _AT + timedelta(minutes=10)
_CUTOFF = _AT + timedelta(minutes=45)


def _read(current, *, session=_DAY, cutoff=_CUTOFF):
    return read_bound_rakuten_scope(current, session=session, cutoff=cutoff)


def _change(current, rows):
    return replace(
        current,
        slice=replace(current.slice, rows=rows),
        received_at=_AT + timedelta(minutes=20),
        received_count=len(rows),
    )


def test_fixed_packet_keeps_original_scope_and_identity():
    body = legacy_us_listing_bytes("mixed")
    markets = decode_current_listing_master(body)
    scope = _read(markets["US"])
    assert scope is not None
    assert (scope.catalog_count, scope.exclusions_count) == (2, 2)
    assert (scope.catalog_received_at, scope.exclusions_received_at) == (
        _CATALOG_AT,
        _EXCLUSIONS_AT,
    )
    assert {(row.listing_key, row.broker_symbol, row.state) for row in scope.rows} == {
        (_US_KEY, "AAA", "buy_suspended"),
        (_CLASS_KEY, "BRK B", "catalog_target"),
        (_BW_KEY, "BW", "sell_only"),
    }
    assert markets["JP"].rakuten is None
    assert encode_current_listing_master(markets) == body
    assert _read(markets["US"], cutoff=_EXCLUSIONS_AT - timedelta(seconds=1)) is None
    assert _read(markets["US"], cutoff=_EXCLUSIONS_AT) == scope
    assert _read(markets["US"], cutoff=_CUTOFF + timedelta(days=3)) == scope
    assert _read(markets["US"], session=_DAY + timedelta(days=3)) is None


def test_old_scope_cannot_authorize_reused_or_newly_active_identity():
    current = decode_current_listing_master(legacy_us_listing_bytes("mixed"))["US"]
    prior = current.slice.rows
    reused = tuple(
        replace(row, security_name="Different security on same key", instrument_id="different-id")
        if row.key == _US_KEY
        else row
        for row in prior
    )
    announced = ListingMasterRow(
        ("XNAS", "NEXT"), "Recognized after capture", "not_flagged_fund", "listed", "new-id", _DAY
    )
    for rows in (reused, (*prior, announced)):
        changed = _change(current, rows)
        assert changed.rakuten == current.rakuten
        assert _read(changed) is None


def test_unrelated_unsupported_venue_does_not_change_fixed_scope():
    current = decode_current_listing_master(legacy_us_listing_bytes("mixed"))["US"]
    unrelated = ListingMasterRow(
        ("IEXG", "OTHER"), "Outside broker matching", "not_flagged_fund", "listed", "other-id", _DAY
    )
    changed = _change(current, (*current.slice.rows, unrelated))
    assert _read(changed) == _read(current)


def test_wrong_bound_identity_is_not_a_verified_scope():
    current = decode_current_listing_master(legacy_us_listing_bytes("mixed"))["US"]
    scope = current.rakuten
    assert scope is not None
    first, *remaining = scope.rows
    broken = replace(scope, rows=(replace(first, instrument_id="wrong-id"), *remaining))
    assert _read(replace(current, rakuten=broken)) is None
