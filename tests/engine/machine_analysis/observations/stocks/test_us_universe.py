from datetime import UTC, date, datetime, timedelta

import pytest

from baibai_engine.data_collection.providers.nasdaq_symbols import read_us_symbol_directory
from baibai_engine.machine_analysis.observations.stocks.listing_master import ListingMasterRow
from baibai_engine.machine_analysis.observations.stocks.us_universe import (
    RakutenOrdinaryRow,
    RakutenRestrictionRow,
    eligible_rakuten_listing_keys,
    parse_rakuten_ordinary_snapshot,
    rakuten_listing_key,
)

_NASDAQ = b"""Symbol|Security Name|Market Category|Test Issue|Financial Status|Round Lot Size|ETF|NextShares
MSTA|Mesa Group Inc. - Class A Common Stock|Q|N|N|100|N|N
MSTB|Mesa Group Inc. - Class B Common Stock|Q|N|N|100|N|N
FUND|Mesa ETF|G|N|N|100|Y|N
PMF|Mesa NextShares|S|N|N|100|N|Y
TEST|Market Test Issue|Q|Y|N|100|N|N
File Creation Time: 1127202618:01|||||||
"""
_OTHER = b"""ACT Symbol|Security Name|Exchange|CQS Symbol|ETF|Round Lot Size|Test Issue|NASDAQ Symbol
ACTP|Prairie Inc. Common Stock|N|PR.B|N|100|N|PRB
CT|Capital Technologies, Inc.|N|CT|N|100|N|CT
ARC|Plains ETF|P|ARC|Y|100|N|ARC
UNIQCTRL|Synthetic American Common Stock|A|QUALA|N|100|N|ACTLA
QUALP|Synthetic Arca Common Stock|P|QUALP|N|100|N|QUALP
QUALZ|Synthetic BZX Common Stock|Z|QUALZ|N|100|N|QUALZ
RDEPO|Synthetic American Depositary Shares|Z|RDEPO|N|100|N|RDEPO
ATST|Test Issue|A|ATST|N|100|Y|ATST
OUT|Unsupported equity listing|V|OUT|N|100|N|OUT
NTST|Test Issue|N|NTST|N|100|Y|NTST
File Creation Time: 1127202618:01||||||
"""


@pytest.mark.parametrize(
    ("ticker", "exchange", "expected"),
    [
        ("BRK A", "NYSE", ("XNYS", "BRK.A")),
        ("BRK B", "NYSE", ("XNYS", "BRK.B")),
        ("BRK.B", "NYSE", ("XNYS", "BRK.B")),
        ("BRK B", "NASDAQ", ("XNAS", "BRK B")),
        ("LEN P", "NYSE", ("XNYS", "LEN P")),
        ("BW", "NYSE American", ("XASE", "BW")),
        ("BW", "AMEX", ("XASE", "BW")),
        ("QUALZ", "CBOE", ("BATS", "QUALZ")),
        ("BRK A", "NYSE American", ("XASE", "BRK A")),
        ("ARC", "NYSE Arca", ("ARCX", "ARC")),
        ("QUALZ", "Cboe", ("BATS", "QUALZ")),
        ("BW", "OTC", None),
    ],
)
def test_rakuten_listing_key_only_applies_supported_native_aliases(ticker, exchange, expected):
    assert rakuten_listing_key(ticker, exchange) == expected


def _directories():
    return (
        read_us_symbol_directory(_NASDAQ, file="nasdaqlisted.txt"),
        read_us_symbol_directory(_OTHER, file="otherlisted.txt"),
    )


def test_native_directories_keep_separate_share_classes_and_choose_the_nyse_quote_alias():
    nasdaq, nyse = _directories()
    assert nasdaq.creation_stamp == nyse.creation_stamp == "1127202618:01"
    listings = {row.ticker: row for row in (*nasdaq.listings, *nyse.listings)}
    assert set(listings) == {
        "MSTA",
        "MSTB",
        "FUND",
        "PMF",
        "PR.B",
        "CT",
        "QUALA",
        "QUALP",
        "QUALZ",
        "ARC",
        "RDEPO",
    }
    assert (listings["QUALA"].venue, listings["QUALP"].venue, listings["QUALZ"].venue) == (
        "XASE",
        "ARCX",
        "BATS",
    )
    assert listings["ARC"].fund_flag
    assert not listings["RDEPO"].fund_flag
    assert listings["RDEPO"].declared_depositary
    assert listings["MSTA"].security_name.endswith("Class A Common Stock")
    assert listings["MSTB"].security_name.endswith("Class B Common Stock")
    assert listings["PR.B"].venue == "XNYS"
    assert not listings["CT"].fund_flag  # The NYSE name need not say "Common Stock".


@pytest.mark.parametrize(
    "body",
    [
        _NASDAQ.split(b"File Creation Time:")[0],
        _NASDAQ.replace(b"1127202618:01", b"1131202618:01"),
        _NASDAQ.replace(b"|ETF|NextShares", b"|Fund|NextShares"),
        _NASDAQ.replace(b"|Q|N|N|100|N|N", b"|Q|N|N|100|"),
        _NASDAQ.replace(b"|Q|N|N|100|N|N", b"|P|N|N|100|N|N"),
        _NASDAQ.replace(b"|Q|N|N|100|N|N", b"|Q|N|N|100|?|N"),
        _NASDAQ.replace(b"MSTB|", b"MSTA|"),
        _OTHER,
    ],
)
def test_bad_or_wrong_native_directory_is_not_interpreted_as_an_empty_universe(body):
    with pytest.raises(ValueError, match=r"Nasdaq Trader|Nasdaq listing tier"):
        read_us_symbol_directory(body, file="nasdaqlisted.txt")


def test_bound_broker_targets_require_unique_ordinary_listing_and_exact_price_symbol():
    def listing(mic, symbol, name="Common Stock", *, kind="not_flagged_fund", state="listed"):
        return ListingMasterRow((mic, symbol), name, kind, state)

    listings = (
        listing("XNAS", "MSTA"),
        listing("XNAS", "MSTB"),
        listing("XNYS", "BRK.B"),
        listing("XNAS", "DUAL"),
        listing("XNYS", "DUAL"),
        listing("ARCX", "FUND", kind="fund"),
        listing("BATS", "DEPO", "American Depositary Shares"),
        listing("XASE", "QUALA"),
        listing("XNAS", "UNVERIFIED", state="unverified"),
        listing("XNAS", "FUTURE", state="scheduled"),
        listing("XNAS", "UNCLASSIFIED", kind=None),
        listing("XNAS", "UNNAMED", name=None),
        listing("XNYS", "PR  B"),
    )
    targets = [
        ((mic, symbol), "BRK B" if symbol == "BRK.B" else symbol)
        for mic, symbol in (row.key for row in listings)
    ]
    targets.extend([(("XNYS", "MSTA"), "MSTA"), (("BATS", "ABSENT"), "ABSENT")])
    expected = (("XASE", "QUALA"), ("XNAS", "MSTA"), ("XNAS", "MSTB"), ("XNYS", "BRK.B"))
    assert eligible_rakuten_listing_keys(targets, listings=listings) == expected
    assert eligible_rakuten_listing_keys(reversed(targets), listings=reversed(listings)) == expected


def test_foreign_or_mismatched_bound_key_cannot_supply_a_rakuten_price_request():
    for target in ((("XNAS", "BRK.B"), "BRK B"), (("XTKS", "7203"), "7203")):
        with pytest.raises(ValueError, match="exact exchange listing"):
            eligible_rakuten_listing_keys([target], listings=())


def test_two_spellings_cannot_double_count_one_bound_price_symbol():
    aliases = ((("XNYS", "BRK.B"), "BRK B"), (("XNYS", "BRK.B"), "BRK.B"))
    with pytest.raises(ValueError, match="duplicate Rakuten"):
        eligible_rakuten_listing_keys(aliases, listings=())


_NY_SESSION = date(2026, 11, 27)
_CATALOG_RECEIVED = datetime.fromisoformat("2026-11-28T11:55:00+09:00")
_EXCLUSIONS_RECEIVED = datetime.fromisoformat("2026-11-27T22:07:00-05:00")
_CATALOG = "ticker,exchange\nMSTA,NASDAQ\nMSTB,NASDAQ\nPR B,NYSE\nCT,NYSE\n"
_EXCLUSION_HEADER = "ticker,exchange,restriction\n"
_TRADABLE = "cash_ordinary_tradable"
_CATALOG_ONLY = "cash_ordinary_catalog"


def _parsed_snapshot(
    *,
    mode=_TRADABLE,
    catalog=_CATALOG,
    count=4,
    exclusions=None,
    excluded_count=None,
    target=_NY_SESSION,
    catalog_time=_CATALOG_RECEIVED,
    restrictions_time=_EXCLUSIONS_RECEIVED,
):
    return parse_rakuten_ordinary_snapshot(
        catalog,
        catalog_mode=mode,
        effective_session=target,
        catalog_received_at=catalog_time,
        reported_count=count,
        exclusions_csv=exclusions,
        exclusions_received_at=restrictions_time if exclusions is not None else None,
        exclusions_reported_count=excluded_count,
    )


def test_complete_cash_catalog_records_restrictions_before_price_qualification():
    exclusions = (
        f"{_EXCLUSION_HEADER}MSTB,NASDAQ,sell_only\nPR.B,NYSE,buy_suspended\n"
        "MSTA,NYSE,sell_only\nOLD,OTC,sell_only\n"
    )
    snapshot = _parsed_snapshot(
        catalog="\ufeff" + _CATALOG.replace("\n", "\r\n"),
        exclusions=exclusions,
        excluded_count=4,
    )
    assert (snapshot.catalog_mode, snapshot.effective_session) == (_TRADABLE, _NY_SESSION)
    assert snapshot.catalog_received_at == _CATALOG_RECEIVED
    assert snapshot.catalog_received_at.tzinfo is UTC
    assert snapshot.exclusions_received_at == _EXCLUSIONS_RECEIVED
    assert snapshot.exclusions_received_at.tzinfo is UTC
    assert (snapshot.reported_count, snapshot.exclusions_reported_count) == (4, 4)
    assert snapshot.restriction_only == (
        RakutenRestrictionRow("MSTA", "NYSE", "sell_only"),
        RakutenRestrictionRow("OLD", "OTC", "sell_only"),
    )
    assert [(row.ticker, row.buy_status) for row in snapshot.rows] == [
        ("MSTA", "buyable"),
        ("MSTB", "sell_only"),
        ("PR B", "buy_suspended"),
        ("CT", "buyable"),
    ]


def test_catalog_only_never_derives_positive_status_even_with_an_empty_exclusion_capture():
    snapshot = _parsed_snapshot(mode=_CATALOG_ONLY, exclusions=_EXCLUSION_HEADER, excluded_count=0)
    assert {row.buy_status for row in snapshot.rows} == {"unknown"}


def test_completed_zero_restrictions_is_not_a_missing_capture():
    with pytest.raises(ValueError, match="incomplete Rakuten buy restriction"):
        _parsed_snapshot()
    snapshot = _parsed_snapshot(exclusions=_EXCLUSION_HEADER, excluded_count=0)
    assert {row.buy_status for row in snapshot.rows} == {"buyable"}
    assert snapshot.restriction_only == ()
    assert snapshot.exclusions_reported_count == 0
    assert snapshot.exclusions_received_at == _EXCLUSIONS_RECEIVED


def test_restriction_only_rows_do_not_expand_the_ordinary_listing_or_price_denominator():
    exclusion_rows = (
        "PR B,NYSE,buy_suspended",
        "PR.B,NASDAQ,sell_only",
        "ZRESTR,NYSE,sell_only",
    )

    def with_restrictions(lines):
        return _parsed_snapshot(
            catalog="ticker,exchange\nMSTA,NASDAQ\n",
            count=1,
            exclusions=_EXCLUSION_HEADER + "\n".join(lines) + "\n",
            excluded_count=len(exclusion_rows),
        )

    snapshot = with_restrictions(exclusion_rows)
    assert snapshot == with_restrictions(reversed(exclusion_rows))
    assert snapshot.restriction_only == (
        RakutenRestrictionRow("PR.B", "NASDAQ", "sell_only"),
        RakutenRestrictionRow("PR B", "NYSE", "buy_suspended"),
        RakutenRestrictionRow("ZRESTR", "NYSE", "sell_only"),
    )
    assert snapshot.rows == (RakutenOrdinaryRow("MSTA", "NASDAQ", "buyable"),)


def test_informational_missing_restrictions_remain_explicitly_unknown():
    snapshot = _parsed_snapshot(mode=_CATALOG_ONLY)
    assert snapshot.exclusions_received_at is None
    assert snapshot.exclusions_reported_count is None
    assert snapshot.restriction_only == ()
    assert {row.buy_status for row in snapshot.rows} == {"unknown"}


@pytest.mark.parametrize(
    ("overrides", "error"),
    [
        ({"mode": "cash_ordinary_tradable_nasdaq_only"}, "snapshot mode"),
        ({"count": 5}, "incomplete Rakuten snapshot"),
        ({"count": True}, "incomplete Rakuten snapshot"),
        ({"catalog": "ticker,exchange\n", "count": 0}, "empty Rakuten ordinary catalog"),
        ({"catalog": "ticker,exchange,buy_status\n", "count": 0}, "CSV header"),
        ({"catalog": _CATALOG.replace("MSTA,NASDAQ", "MSTA,NASDAQ,○")}, "CSV row"),
        ({"catalog": _CATALOG.replace("MSTA,NASDAQ", "MSTB,NASDAQ")}, "duplicate Rakuten"),
        ({"catalog": _CATALOG.replace("PR B,NYSE", '"PR B,NYSE')}, "snapshot CSV"),
        ({"excluded_count": 1}, "incomplete Rakuten snapshot"),
        ({"excluded_count": None}, "incomplete Rakuten buy restriction"),
        (
            {"exclusions": _EXCLUSION_HEADER + "MSTA,NASDAQ,buyable\n", "excluded_count": 1},
            "unknown Rakuten buy restriction",
        ),
        (
            {
                "exclusions": _EXCLUSION_HEADER + "PR B,NYSE,sell_only\nPR.B,NYSE,buy_suspended\n",
                "excluded_count": 2,
            },
            "duplicate Rakuten",
        ),
    ],
)
def test_incomplete_or_wrong_snapshot_has_no_screening_result(overrides, error):
    arguments = {"exclusions": _EXCLUSION_HEADER, "excluded_count": 0, **overrides}
    with pytest.raises(ValueError, match=error):
        _parsed_snapshot(**arguments)


@pytest.mark.parametrize(
    ("overrides", "error"),
    [
        ({"target": _CATALOG_RECEIVED}, "requires a target NY session date"),
        ({"target": date(2026, 11, 28)}, "receipt is outside its target NY session date"),
        ({"catalog_time": _CATALOG_RECEIVED - timedelta(days=1)}, "outside its target NY session"),
        (
            {"restrictions_time": _EXCLUSIONS_RECEIVED + timedelta(days=1)},
            "outside its target NY session",
        ),
        (
            {"restrictions_time": _EXCLUSIONS_RECEIVED - timedelta(days=1)},
            "outside its target NY session",
        ),
        ({"catalog_time": _CATALOG_RECEIVED.replace(tzinfo=None)}, "receipt time.*UTC offset"),
        (
            {"restrictions_time": _EXCLUSIONS_RECEIVED.replace(tzinfo=None)},
            "receipt time.*UTC offset",
        ),
        ({"restrictions_time": None}, "incomplete Rakuten buy restriction"),
    ],
)
def test_rakuten_snapshot_requires_a_complete_pair_of_same_session_source_clocks(overrides, error):
    with pytest.raises(ValueError, match=error):
        _parsed_snapshot(exclusions=_EXCLUSION_HEADER, excluded_count=0, **overrides)


def test_exclusion_clock_without_an_independently_counted_capture_is_not_complete():
    with pytest.raises(ValueError, match="incomplete Rakuten buy restriction"):
        parse_rakuten_ordinary_snapshot(
            _CATALOG,
            catalog_mode=_CATALOG_ONLY,
            effective_session=_NY_SESSION,
            catalog_received_at=_CATALOG_RECEIVED,
            reported_count=4,
            exclusions_received_at=_EXCLUSIONS_RECEIVED,
        )
