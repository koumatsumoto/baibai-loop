from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta

import pytest

from baibai_jobs.integration.us_listing_refresh import (
    USListingDirectoryReceipt,
    USListingInputs,
    prepare_us_listing_update,
)

_DAY = date(2026, 11, 27)
_RECEIVED = datetime(2026, 11, 27, 13, 48, tzinfo=UTC)
_NASDAQ = (
    b"Symbol|Security Name|Market Category|Test Issue|Financial Status|Round Lot Size|ETF|NextShares\n"
    b"GOOG|Fixture - Class C Common Stock|Q|N|N|100|N|N\n"
    b"File Creation Time: 1127202608:47|||||||\n"
)
_NYSE = (
    b"ACT Symbol|Security Name|Exchange|CQS Symbol|ETF|Round Lot Size|Test Issue|NASDAQ Symbol\n"
    b"BRK.B|Fixture - Class B Common Stock|N|BRK.B|N|100|N|BRKB\n"
    b"File Creation Time: 1127202608:47|||||||\n"
)


def _inputs() -> USListingInputs:
    return USListingInputs(
        (
            USListingDirectoryReceipt("nasdaqlisted.txt", _DAY, _RECEIVED, True, _NASDAQ),
            USListingDirectoryReceipt("otherlisted.txt", _DAY, _RECEIVED, True, _NYSE),
        )
    )


def test_explicit_pair_builds_only_the_observed_listings_and_is_repeatable():
    inputs = _inputs()
    received, prepare = prepare_us_listing_update(inputs, target=_DAY)
    assert received == _RECEIVED
    current = prepare(None)
    assert current is not None
    assert {row.key for row in current.slice.rows} == {("XNAS", "GOOG"), ("XNYS", "BRK.B")}
    assert current.nasdaq_directories is not None
    assert {v.file for v in current.nasdaq_directories} == {"nasdaqlisted.txt", "otherlisted.txt"}

    _, again = prepare_us_listing_update(
        replace(inputs, receipts=inputs.receipts[::-1]), target=_DAY
    )
    assert again(current) == current


@pytest.mark.parametrize(
    "changes",
    [
        {"source_session": _DAY - timedelta(days=1)},
        {"received_at": _RECEIVED - timedelta(days=1)},
        {"received_at": _RECEIVED.replace(tzinfo=None)},
        {"complete": False},
        {"file": "nasdaqlisted.txt", "body": _NASDAQ},
        {"body": b"not the native file"},
        {"body": _NYSE.replace(b"11272026", b"11252026")},
    ],
)
def test_operator_pair_must_belong_to_the_requested_session(changes):
    first, second = _inputs().receipts
    with pytest.raises(ValueError, match=r"US listing|symbol director"):
        prepare_us_listing_update(USListingInputs((first, replace(second, **changes))), target=_DAY)


def test_corrected_directory_cannot_claim_the_original_native_version():
    first, second = _inputs().receipts
    _, prepare = prepare_us_listing_update(_inputs(), target=_DAY)
    current = prepare(None)
    different = replace(second, body=second.body.replace(b"Fixture", b"Revised"))
    _, revised = prepare_us_listing_update(USListingInputs((first, different)), target=_DAY)
    with pytest.raises(ValueError, match="same native creation minute"):
        revised(current)


def test_one_lagging_directory_cannot_replace_a_newer_combined_pair():
    first, second = _inputs().receipts
    _, original = prepare_us_listing_update(_inputs(), target=_DAY)
    current = original(None)
    later = _RECEIVED + timedelta(minutes=2)
    amended = USListingInputs(
        (
            replace(first, received_at=later, body=first.body.replace(b"08:47", b"08:46")),
            replace(second, received_at=later, body=second.body.replace(b"08:47", b"08:48")),
        )
    )
    _, prepare = prepare_us_listing_update(amended, target=_DAY)
    assert prepare(current) is None
