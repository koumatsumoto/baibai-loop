from datetime import date

import pytest

from baibai_engine.data_collection.providers.nasdaq_symbols import read_us_symbol_directory
from baibai_engine.machine_analysis.observations.stocks.listing_master import (
    ObservedListing,
    refresh_listing_slice,
)
from baibai_engine.machine_analysis.observations.stocks.us_listing_input import (
    normalize_us_listings,
)

_NASDAQ = "Symbol|Security Name|Market Category|Test Issue|Financial Status|Round Lot Size|ETF|NextShares\n"
_OTHER = (
    "ACT Symbol|Security Name|Exchange|CQS Symbol|ETF|Round Lot Size|Test Issue|NASDAQ Symbol\n"
)
_D8, _D9, _D10 = (date(2025, 12, day) for day in (8, 9, 10))
_WMT_NASDAQ = ("WMT", "Walmart Inc. Common Stock", False)
_WMT_NYSE = ("WMT", "Walmart Inc. Common Stock")
_WMT_OLD = ("XNYS", "WMT")
_WMT_NEW = ("XNAS", "WMT")


def _native(*, nasdaq=(), nyse=()):
    xn = (("NVDA", "NVIDIA Corporation Common Stock", False), *nasdaq)
    yn = (
        ("BRK.A", "Berkshire Hathaway Inc."),
        ("BRK.B", "Berkshire Hathaway Inc. New Common Stock"),
        ("LEN.B", "Lennar Corporation Class B"),
        *nyse,
    )
    n = _NASDAQ + "".join(
        f"{ticker}|{name}|Q|N|N|100|{'Y' if fund else 'N'}|N\n" for ticker, name, fund in xn
    )
    y = _OTHER + "".join(f"{ticker}|{name}|N|{ticker}|N|100|N|{ticker}\n" for ticker, name in yn)
    return (
        read_us_symbol_directory(
            (n + "File Creation Time: 1209202508:41|||||||\n").encode(), file="nasdaqlisted.txt"
        ),
        read_us_symbol_directory(
            (y + "File Creation Time: 1209202508:39||||||\n").encode(), file="otherlisted.txt"
        ),
    )


def _refresh(previous=None, *, day=_D8, native=None, complete=True):
    return refresh_listing_slice(
        previous,
        market="US",
        session=day,
        observations=normalize_us_listings(
            _native() if native is None else native, complete=complete
        ),
        complete=complete,
    )


def _row(refresh, key):
    return next(row for row in refresh.rows if row.key == key)


def test_baseline_keeps_primary_classes_separate_and_does_not_invent_effective_dates():
    state = _refresh()
    cls = [_row(state, ("XNYS", ticker)) for ticker in ("BRK.A", "BRK.B", "LEN.B")]
    assert len({row.instrument_id for row in cls}) == 3
    assert all(row.listing_state == "listed" and row.effective_session is None for row in cls)
    assert _refresh(state) == state


def test_wmt_unproved_transfer_does_not_join_two_price_identities():
    before = _refresh(native=_native(nyse=(_WMT_NYSE,)))
    after = _refresh(before, day=_D9, native=_native(nasdaq=(_WMT_NASDAQ,)))
    assert _row(after, _WMT_OLD).listing_state == "unverified"
    assert _row(after, _WMT_NEW).instrument_id != _row(before, _WMT_OLD).instrument_id
    assert _row(after, _WMT_NEW).listing_state == "listed"


def test_wmt_incoherent_overlap_holds_only_wmt_and_can_recover_once():
    before = _refresh(native=_native(nyse=(_WMT_NYSE,)))
    overlap = _refresh(
        before,
        day=_D9,
        native=_native(nasdaq=(_WMT_NASDAQ,), nyse=(_WMT_NYSE,)),
    )
    assert (
        _row(overlap, _WMT_OLD).listing_state
        == _row(overlap, _WMT_NEW).listing_state
        == "unverified"
    )
    assert _row(overlap, ("XNAS", "NVDA")).listing_state == "listed"
    recovered = _refresh(overlap, day=_D9, native=_native(nasdaq=(_WMT_NASDAQ,)))
    assert _row(recovered, _WMT_NEW).listing_state == "listed"
    assert _row(recovered, _WMT_NEW).instrument_id != _row(before, _WMT_OLD).instrument_id


def test_reused_meta_symbol_does_not_splice_after_an_unproved_gap_or_type_change():
    key = ("XNAS", "META")
    old_native = _native(nasdaq=(("META", "Roundhill Ball Metaverse ETF", True),))
    new_native = _native(nasdaq=(("META", "Meta Platforms Class A Common Stock", False),))
    old = _refresh(native=old_native)
    missing = _refresh(old, day=_D9)
    current = _refresh(missing, day=_D10, native=new_native)
    assert _row(current, key).instrument_id != _row(old, key).instrument_id
    without_gap = _refresh(old, day=_D9, native=new_native)
    assert _row(without_gap, key).instrument_id != _row(old, key).instrument_id


def test_older_partial_missing_or_duplicate_input_cannot_replace_the_current_view():
    previous = _refresh(day=_D9)
    with pytest.raises(ValueError, match="older listing session"):
        _refresh(previous)
    good = _native()
    for directories, complete in [(good, False), (good[:1], True), ((good[0], good[0]), True)]:
        with pytest.raises(ValueError, match="both complete"):
            _refresh(previous, day=_D10, native=directories, complete=complete)


def test_unproved_same_day_reappearance_never_cycles_to_the_first_identity():
    native = _native(nasdaq=(_WMT_NASDAQ,))
    initial = _refresh(native=native)
    missing = _refresh(initial)
    next_identity = _refresh(missing, native=native)
    missing_again = _refresh(next_identity)
    third = _refresh(missing_again, native=native)
    assert (
        len({_row(state, _WMT_NEW).instrument_id for state in (initial, next_identity, third)}) == 3
    )


def test_jp_current_list_does_not_reconstruct_delisting_or_market_identity():
    retired = ("XTKS", "10010")
    active = ("XTKS", "10020")
    before = refresh_listing_slice(
        None,
        market="JP",
        session=_D8,
        observations=(
            ObservedListing(retired, "先行株式会社", None),
            ObservedListing(active, "営業株式会社", None),
        ),
        complete=True,
    )
    after = refresh_listing_slice(
        before,
        market="JP",
        session=_D9,
        observations=(ObservedListing(active, "営業株式会社", None),),
        complete=True,
    )
    assert after.market == "JP"
    assert [row.key for row in after.rows] == [active]
    assert after.rows[0].instrument_id is None
    with pytest.raises(ValueError, match="other-market"):
        _refresh(before)
