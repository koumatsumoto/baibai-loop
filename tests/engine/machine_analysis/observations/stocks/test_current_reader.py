from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace

import pytest
from tests.helpers.screening_sqlite import make_master_records

from baibai_engine.data_collection.providers.jquants.contracts import JQuantsPage
from baibai_engine.machine_analysis.observations.jquants_decode import JQuantsProviderError
from baibai_engine.machine_analysis.observations.stocks.contracts import MasterSnapshot
from baibai_engine.machine_analysis.observations.stocks.current_reader import read_current_jp_master
from baibai_engine.machine_analysis.observations.stocks.jquants_listing import normalize_jp_listings
from baibai_engine.machine_analysis.observations.stocks.listing_master import (
    JapanListingAttributes,
    ListingMasterRow,
    ListingSlice,
    refresh_listing_slice,
)
from baibai_engine.machine_analysis.observations.stocks.listing_master_file import (
    CurrentListingMarket,
    decode_current_listing_master,
    encode_current_listing_master,
)
from baibai_engine.primitives.time import JST

_THU = date(2026, 11, 26)
_FRI = date(2026, 11, 27)
_SUN = date(2026, 11, 29)
_MON = date(2026, 11, 30)
_RECEIVED = datetime(2026, 11, 27, 8, 30, tzinfo=UTC)
_AFTER = datetime(2026, 11, 30, 8, 30, tzinfo=UTC)
_DOMESTIC = JapanListingAttributes("011", "プライム", "情報･通信業")
_ETF = JapanListingAttributes("014", "ETF・ETN", "その他")


def _current(session=_FRI, received_at=_RECEIVED):
    return CurrentListingMarket(
        ListingSlice(
            market="JP",
            session=session,
            rows=(
                ListingMasterRow(("XTKS", "55550"), None, None, "scheduled"),
                ListingMasterRow(
                    ("XTKS", "56785"),
                    "別の株式クラス",
                    "preferred_stock",
                    "listed",
                    japan=_DOMESTIC,
                ),
                ListingMasterRow(("XTKS", "90000"), "比較ETF", "etf", "listed", japan=_ETF),
                ListingMasterRow(
                    ("XTKS", "12A40"), "本銘柄", "common_stock", "listed", japan=_DOMESTIC
                ),
                ListingMasterRow(
                    ("XTKS", "44440"), "旧銘柄", "common_stock", "unverified", japan=_DOMESTIC
                ),
                ListingMasterRow(("XNGO", "12A40"), "同コード別市場", None, "listed"),
            ),
        ),
        source="jquants",
        received_at=received_at,
        received_count=4,
    )


def test_projection_filters_native_primary_code_and_listing_states(caplog):
    snapshot = read_current_jp_master(_current(), as_of=_FRI, evaluation_time=_AFTER)
    assert snapshot is not None
    assert snapshot.as_of == _FRI
    assert list(snapshot.securities) == ["12A4", "9000"]
    primary = snapshot.securities["12A4"]
    assert (primary.name, primary.market_segment, primary.sector_33, primary.is_common_stock) == (
        "本銘柄",
        "プライム",
        "情報・通信業",
        True,
    )
    assert not snapshot.securities["9000"].is_common_stock
    assert not caplog.records


@pytest.mark.parametrize("tickers", [(), ("5678", "4444", "5555", "9999")])
def test_valid_list_and_empty_ticker_selection_preserves_source_date(tickers):
    snapshot = read_current_jp_master(
        _current(), as_of=_FRI, evaluation_time=_AFTER, tickers=tickers
    )
    assert snapshot == MasterSnapshot(_FRI, {})


def test_ticker_selection_normalizes_requested_tickers_but_not_different_issue_codes():
    snapshot = read_current_jp_master(
        _current(),
        as_of=_FRI,
        evaluation_time=_AFTER,
        tickers=(" 12a4 ", "12A4", "5678"),
    )
    assert snapshot is not None
    assert list(snapshot.securities) == ["12A4"]


def test_latest_listing_is_independent_of_the_latest_price_day():
    result = read_current_jp_master(
        _current(_MON, received_at=_AFTER), as_of=_FRI, evaluation_time=_AFTER
    )
    assert result is not None
    assert result.as_of == _MON
    assert set(result.securities) == {"12A4", "9000"}


@pytest.mark.parametrize(
    ("session", "as_of", "target"),
    [(_THU, _FRI, _FRI), (_FRI, _MON, _MON), (_THU, _SUN, _SUN)],
)
def test_visible_older_section_keeps_its_date_and_warns(caplog, session, as_of, target):
    snapshot = read_current_jp_master(_current(session), as_of=as_of, evaluation_time=_AFTER)
    assert snapshot is not None
    assert snapshot.as_of == session
    assert list(snapshot.securities) == ["12A4", "9000"]
    assert len(caplog.records) == 1
    notice = caplog.records[0]
    assert notice.levelname == "WARNING"
    assert notice.message == (
        f"WARNING: older JP listing master used: master_session={session} reference_date={target}"
    )


def test_older_section_received_after_evaluation_time_is_unavailable(caplog):
    assert (
        read_current_jp_master(
            _current(_FRI, received_at=_AFTER + timedelta(seconds=1)),
            as_of=_MON,
            evaluation_time=_AFTER,
        )
        is None
    )
    assert not caplog.records


def test_missing_jp_section_is_not_an_empty_valid_market():
    current = _current()
    us_only = SimpleNamespace(
        slice=replace(current.slice, market="US"), received_at=current.received_at
    )
    for entry in (None, us_only):
        assert read_current_jp_master(entry, as_of=_FRI, evaluation_time=_AFTER) is None


def test_receipt_view_is_pinned_even_when_a_newer_same_day_correction_exists():
    initial = _current()
    later = replace(
        initial,
        received_at=_RECEIVED + timedelta(seconds=1),
        slice=replace(
            initial.slice,
            rows=tuple(
                replace(row, security_name="訂正後") if row.key == ("XTKS", "12A40") else row
                for row in initial.slice.rows
            ),
        ),
    )
    kwargs = {"as_of": _FRI, "tickers": ("12A4",)}
    pinned = read_current_jp_master(initial, evaluation_time=_RECEIVED.astimezone(JST), **kwargs)
    assert pinned is not None
    assert pinned.securities["12A4"].name == "本銘柄"
    assert read_current_jp_master(later, evaluation_time=_RECEIVED, **kwargs) is None
    current = read_current_jp_master(later, evaluation_time=_AFTER, **kwargs)
    assert current is not None
    assert current.securities["12A4"].name == "訂正後"
    assert pinned.securities["12A4"].name == "本銘柄"


def test_current_list_is_not_used_before_its_effective_day():
    available = _current(received_at=datetime(2026, 11, 26, 8, 30, tzinfo=UTC))
    jst_midnight = datetime(2026, 11, 26, 15, tzinfo=UTC)
    assert (
        read_current_jp_master(
            available,
            as_of=_FRI,
            evaluation_time=jst_midnight - timedelta(microseconds=1),
        )
        is None
    )
    assert read_current_jp_master(available, as_of=_FRI, evaluation_time=jst_midnight) is not None


def test_timezone_naive_cutoff_is_a_caller_error():
    with pytest.raises(ValueError, match="aware evaluation time"):
        read_current_jp_master(
            _current(),
            as_of=_FRI,
            evaluation_time=_RECEIVED.replace(tzinfo=None),
        )


@pytest.mark.parametrize("code", ["13A4", "13A4 ", "13a40", "13A4٠"])
@pytest.mark.parametrize("tickers", [None, ("13A4",)])
def test_invalid_primary_code_cannot_become_a_verified_absence(code, tickers):
    good = _current()
    bad = ListingMasterRow(
        ("XTKS", code), "誤ったコード", "common_stock", "listed", japan=_DOMESTIC
    )
    invalid = replace(good, slice=replace(good.slice, rows=(*good.slice.rows, bad)))
    with pytest.raises(JQuantsProviderError, match="exact five-character Code"):
        read_current_jp_master(invalid, as_of=_FRI, evaluation_time=_AFTER, tickers=tickers)


@pytest.mark.parametrize(
    ("key", "attrs", "name"),
    [
        (("XTKS", "22220"), None, "分類不明"),
        (("XTKS", "22220"), replace(_DOMESTIC, product_category=" "), "商品区分不明"),
        (("XTKS", "22220"), _DOMESTIC, None),
    ],
)
def test_malformed_active_jp_data_never_silently_supplies_classification(key, attrs, name):
    good = _current()
    bad_row = ListingMasterRow(key, name, "common_stock", "listed", japan=attrs)
    invalid = replace(good, slice=replace(good.slice, rows=(bad_row, *good.slice.rows)))
    with pytest.raises(JQuantsProviderError, match="current JP master"):
        read_current_jp_master(invalid, as_of=_FRI, evaluation_time=_AFTER)


def test_current_jp_master_reads_the_published_section_with_its_actual_product_types():
    records = make_master_records(_FRI)
    records[0].update(Code="12a40", S33Nm="情報･通信業")
    records.extend(
        (
            dict(records[0], Code="12A45", CoName="優先"),
            dict(records[0], Code="90000", CoName="比較ETF", ProdCat="014"),
            dict(records[0], Code="90010", CoName="比較REIT", ProdCat="013"),
        )
    )
    capture = normalize_jp_listings(
        [
            JQuantsPage(
                "master",
                {"date": _FRI.isoformat()},
                _RECEIVED,
                json.dumps({"data": records}).encode(),
            )
        ],
        session=_FRI,
    )
    new = refresh_listing_slice(
        None, market="JP", session=_FRI, observations=capture.observations, complete=True
    ).slice
    entry = CurrentListingMarket(new, "jquants", capture.received_at, len(capture.observations))
    pinned = decode_current_listing_master(encode_current_listing_master({"JP": entry}))
    actual = read_current_jp_master(pinned["JP"], as_of=_FRI, evaluation_time=_RECEIVED)
    assert actual is not None
    assert actual.as_of == _FRI
    assert len(actual.securities) == 2502
    assert actual.securities["12A4"].name == "Company 0"
    assert actual.securities["12A4"].sector_33 == "情報・通信業"
    assert {code for code, row in actual.securities.items() if not row.is_common_stock} == {
        "9000",
        "9001",
    }
