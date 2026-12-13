"""Daily bars share persistence mechanics, not another source's scope or values."""

import json
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta

import pytest
from tests.helpers.r2_store import MemoryR2Store

from baibai_engine.data_collection.providers.jquants.contracts import JQuantsPage
from baibai_engine.data_collection.providers.jquants.financial_native import (
    FinancialAttempt,
    FinancialL1,
)
from baibai_engine.data_collection.providers.jquants.full_day_native import full_day_content_facts
from baibai_engine.data_collection.providers.jquants.price_native import (
    FixedPriceL1,
    PriceAttempt,
    PriceL1,
)

DAY = date(2026, 11, 2)
AT = datetime(2026, 11, 3, tzinfo=UTC)


def attempt(identity, close=100, *, at=AT, records=None):
    rows = [{"Code": "13010", "Date": DAY.isoformat(), "C": close}] if records is None else records
    return PriceAttempt(
        identity,
        DAY,
        at,
        (
            JQuantsPage(
                "daily_bars", {"date": DAY.isoformat()}, at, json.dumps({"data": rows}).encode()
            ),
        ),
    )


def test_prices_and_financials_keep_independent_namespaces_and_source_validation(tmp_path):
    store = MemoryR2Store()
    prices = PriceL1(store, tmp_path / "price")
    finance = FinancialL1(store, tmp_path / "finance")
    prices.initialize()
    finance.initialize()
    price = attempt("same-id")
    financial = FinancialAttempt(
        "same-id", DAY, AT, (replace(price.pages[0], source="financial_summaries"),)
    )
    prices.commit([price])
    finance.commit([financial])
    assert prices.fixed().content_id != finance.fixed().content_id
    assert next(prices.fixed().requests(store, days=[DAY])).request.source == "daily_bars"
    with pytest.raises(ValueError, match="unexpected source"):
        PriceAttempt("wrong", DAY, AT, financial.pages)
    with pytest.raises(ValueError, match="unfiltered"):
        prices.commit(
            [
                replace(
                    price,
                    request_id="filtered",
                    pages=(
                        replace(price.pages[0], query={"date": DAY.isoformat(), "code": "13010"}),
                    ),
                )
            ]
        )


def test_price_native_preserves_unknown_fields_and_pagination_equivalence():
    contract = FixedPriceL1.contract
    item = attempt("a")
    original = item.pages[0]
    rows = json.loads(original.body)["data"]
    paged = replace(
        item,
        pages=(
            replace(original, body=b'{"data": [], "pagination_key": "x"}'),
            replace(
                original,
                query={**original.query, "pagination_key": "x"},
                body=json.dumps({"data": rows}).encode(),
            ),
        ),
    )
    digest, row_count = full_day_content_facts(paged, contract)
    assert row_count == len(rows)
    assert full_day_content_facts(item, contract) == (digest, row_count)
    with_note = replace(original, body=json.dumps({"data": rows, "note": "revised"}).encode())
    assert full_day_content_facts(replace(item, pages=(with_note,)), contract)[0] != digest
    for value in (None, 0, False, ""):
        changed = replace(
            original, body=json.dumps({"data": [{**rows[0], "Unknown": value}]}).encode()
        )
        assert full_day_content_facts(replace(item, pages=(changed,)), contract)[0] != digest


def test_price_partial_is_retained_and_replanned_without_a_projection(tmp_path):
    store = MemoryR2Store()
    owner = PriceL1(store, tmp_path)
    owner.initialize()
    owner.commit([attempt("old")])
    partial = replace(
        attempt("partial", at=AT + timedelta(hours=1)),
        pages=(
            replace(
                attempt("x").pages[0],
                received_at=AT + timedelta(hours=1),
                body=b'{"data": [], "pagination_key": "next"}',
            ),
        ),
        failure="interrupted",
    )
    assert owner.commit([partial])["failed"] == ["partial"]
    fixed = owner.fixed()
    assert fixed.plan(start=DAY, end=DAY + timedelta(days=2), revision_overlap_days=0) == (
        DAY,
        DAY + timedelta(days=1),
        DAY + timedelta(days=2),
    )
    assert [
        (item.request_id, item.error is not None) for item in fixed.requests(store, days=[DAY])
    ] == [("old", False), ("partial", True)]


@pytest.mark.parametrize("middle_offset", [-1, 3], ids=["cross-close", "all-after-close"])
def test_new_price_receipt_checks_nonterminal_page_against_close(tmp_path, middle_offset):
    store = MemoryR2Store()
    owner = PriceL1(store, tmp_path)
    owner.initialize()
    close = datetime(2026, 11, 2, 6, 30, tzinfo=UTC)
    owner.commit([attempt("previous-close", at=close)])
    start = close + timedelta(minutes=1)
    middle = close + timedelta(minutes=middle_offset)
    finish = close + timedelta(minutes=2)
    query = {"date": DAY.isoformat()}
    row = {"Code": "13010", "Date": DAY.isoformat(), "C": 110}
    pages = (
        JQuantsPage("daily_bars", query, start, b'{"data":[],"pagination_key":"middle"}'),
        JQuantsPage(
            "daily_bars",
            {**query, "pagination_key": "middle"},
            middle,
            json.dumps({"data": [row], "pagination_key": "last"}).encode(),
        ),
        JQuantsPage("daily_bars", {**query, "pagination_key": "last"}, finish, b'{"data":[]}'),
    )
    result = owner.commit([PriceAttempt("three-pages", DAY, start, pages)])
    fixed = owner.fixed()
    retained = {item.request_id: item for item in fixed.requests(store, days=[DAY])}
    refreshed = retained["three-pages"]
    assert refreshed.last_received_at == max(middle, finish)
    if middle < close:
        assert result["failed"] == ["three-pages"]
        assert refreshed.request is None
        previous = retained["previous-close"].request
        assert previous is not None
        assert previous.records()[0]["C"] == 100
        tomorrow = DAY + timedelta(days=1)
        assert fixed.plan(start=DAY, end=tomorrow, revision_overlap_days=0) == (DAY, tomorrow)
        assert owner.commit([attempt("recovery", close=120, at=AT)])["changed"] == ["recovery"]
        assert owner.fixed().plan(start=DAY, end=tomorrow, revision_overlap_days=0) == (tomorrow,)
    else:
        # Out-of-order clocks on the same side do not invalidate a complete response.
        assert result["changed"] == ["three-pages"]
        assert refreshed.request is not None
        assert refreshed.request.records() == [row]
        assert refreshed.request.received_at == finish


@pytest.mark.parametrize(
    "records",
    [
        [],
        [{"Code": "13010"}],
        [{"Code": "13010", "Date": False}],
        [{"Code": "13010", "Date": "20261101"}],
        [{"Code": "13010", "Date": "2026-W44-7"}],
        [{"Code": "13010", "Date": "2026-02-30"}],
        [{"Code": "13010", "Date": "2026-11-02T00:00:00"}],
    ],
)
def test_fixed_price_plan_preserves_complete_receipts_and_rechecks_explicit_overlap(
    tmp_path, records
):
    owner = PriceL1(MemoryR2Store(), tmp_path)
    owner.initialize()
    owner.commit([attempt("received", records=records)])
    fixed = owner.fixed()
    end = DAY + timedelta(days=2)
    assert fixed.plan(start=DAY, end=end, revision_overlap_days=0) == (
        DAY + timedelta(days=1),
        end,
    )
    assert fixed.plan(start=DAY, end=end, revision_overlap_days=2) == (
        DAY,
        DAY + timedelta(days=1),
        end,
    )
