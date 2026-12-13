"""Full-day L1 shares receipt handling, not the all-issues margin schedule."""

from dataclasses import replace
from datetime import timedelta
from unittest.mock import call, patch

import pytest
from tests.helpers import margin_alerts_native as alerts
from tests.helpers import margin_interest_native as interest
from tests.helpers import short_sale_reports_native as reports
from tests.helpers.jquants_receipts import body
from tests.helpers.r2_store import MemoryR2Store

from baibai_engine.data_collection.providers.jquants import contracts
from baibai_engine.data_collection.providers.jquants.margin_alerts_native import (
    PREFIX as ALERTS_PREFIX,
)
from baibai_engine.data_collection.providers.jquants.margin_alerts_native import (
    MarginAlertsL1,
)
from baibai_engine.data_collection.providers.jquants.margin_interest_native import (
    PREFIX as INTEREST_PREFIX,
)
from baibai_engine.data_collection.providers.jquants.margin_interest_native import MarginInterestL1
from baibai_engine.data_collection.providers.jquants.market_rules import (
    MARKET_REVISION_OVERLAP_DAYS,
)
from baibai_engine.data_collection.providers.jquants.short_sale_reports_native import (
    PREFIX as REPORTS_PREFIX,
)
from baibai_engine.data_collection.providers.jquants.short_sale_reports_native import (
    ShortSaleReportsL1,
)

_publication_days = pytest.mark.parametrize(
    ("owner_type", "sample"),
    [
        pytest.param(MarginAlertsL1, alerts, id="margin_alerts"),
        pytest.param(ShortSaleReportsL1, reports, id="short_sale_reports"),
    ],
)


@_publication_days
def test_first_plan_is_eight_inclusive_calendar_days_without_calendar_or_l2(
    tmp_path, owner_type, sample
):
    owner = owner_type(MemoryR2Store(), tmp_path)
    owner.initialize()
    assert owner.fixed().plan(
        start=None, end=sample.DAY, revision_overlap_days=MARKET_REVISION_OVERLAP_DAYS
    ) == tuple(sample.DAY - timedelta(days=i) for i in range(7, -1, -1))
    with pytest.raises(ValueError, match="interval"):
        owner.fixed().plan(
            start=sample.DAY + timedelta(days=1),
            end=sample.DAY,
            revision_overlap_days=MARKET_REVISION_OVERLAP_DAYS,
        )


@_publication_days
def test_empty_history_anchor_gaps_failure_and_same_clock_remain_in_plan(
    tmp_path, owner_type, sample
):
    owner = owner_type(MemoryR2Store(), tmp_path)
    owner.initialize()
    first = sample.DAY - timedelta(days=20)
    owner.commit([sample.attempt("empty-anchor", day=first, rows=[])])
    owner.commit([sample.attempt("old", day=first + timedelta(days=2))])
    owner.commit(
        [
            sample.attempt(
                "partial",
                day=first + timedelta(days=2),
                at=sample.AT + timedelta(hours=1),
                partial=True,
            )
        ]
    )
    owner.commit([sample.attempt("ambiguous-a", day=first + timedelta(days=3))])
    owner.commit([sample.attempt("ambiguous-b", day=first + timedelta(days=3), rows=[])])
    planned = owner.fixed().plan(
        start=None, end=sample.DAY, revision_overlap_days=MARKET_REVISION_OVERLAP_DAYS
    )
    assert first not in planned
    assert first + timedelta(days=1) in planned
    assert first + timedelta(days=2) in planned
    assert first + timedelta(days=3) in planned
    assert sample.DAY - timedelta(days=7) in planned
    assert sample.DAY in planned


@pytest.mark.parametrize(
    ("owner_type", "sample", "prefix"),
    [
        pytest.param(MarginAlertsL1, alerts, ALERTS_PREFIX, id="margin_alerts"),
        pytest.param(MarginInterestL1, interest, INTEREST_PREFIX, id="margin_interest"),
        pytest.param(ShortSaleReportsL1, reports, REPORTS_PREFIX, id="short_sale_reports"),
    ],
)
def test_equal_pagination_no_body_copy_and_corrected_empty_replaces_day(
    tmp_path, owner_type, sample, prefix
):
    store = MemoryR2Store()
    owner = owner_type(store, tmp_path)
    owner.initialize()
    original = sample.attempt("original")
    owner.commit([original])
    fixed = owner.fixed()
    page = replace(original.pages[0], received_at=sample.AT + timedelta(hours=1))
    equal = replace(
        original,
        request_id="equal",
        attempted_at=page.received_at,
        pages=(
            replace(page, body=body([], cursor="next")),
            replace(page, query={**page.query, "pagination_key": "next"}),
        ),
    )
    with patch.object(contracts, "page_envelope", wraps=contracts.page_envelope) as decode:
        assert owner.commit([equal])["equal"] == ["equal"]
    assert decode.call_args_list == [call(page) for page in equal.pages]
    assert len([key for key in store.values if key.startswith(prefix + "packs/")]) == 1
    changed = sample.attempt(
        "unknown-field",
        at=sample.AT + timedelta(hours=2),
        rows=[{**sample.records()[0], "Unknown": None}],
    )
    assert owner.commit([changed])["changed"] == ["unknown-field"]
    zero = sample.attempt(
        "zero", at=sample.AT + timedelta(hours=3), rows=[{**sample.records()[0], "Unknown": 0}]
    )
    assert owner.commit([zero])["changed"] == ["zero"]
    empty = sample.attempt("empty", at=sample.AT + timedelta(hours=4), rows=[])
    assert owner.commit([empty])["changed"] == ["empty"]
    assert next(owner.fixed().requests(store, days=[sample.DAY])).request.records() == []
    assert next(fixed.requests(store, days=[sample.DAY])).request.records() == sample.records()


@pytest.mark.parametrize(
    ("owner_type", "sample"),
    [
        pytest.param(MarginAlertsL1, alerts, id="margin_alerts"),
        pytest.param(MarginInterestL1, interest, id="margin_interest"),
    ],
)
def test_filtered_complete_request_cannot_establish_unfiltered_margin_day(
    tmp_path, owner_type, sample
):
    owner = owner_type(MemoryR2Store(), tmp_path)
    owner.initialize()
    item = sample.attempt("filtered")
    filtered = replace(
        item,
        pages=(replace(item.pages[0], query={"date": sample.DAY.isoformat(), "code": "13010"}),),
    )
    with pytest.raises(ValueError, match="unfiltered"):
        owner.commit([filtered])
    assert not owner.fixed().value()["scopes"]


def test_margin_interest_count_survives_failure_and_clears_on_empty(tmp_path):
    owner = MarginInterestL1(MemoryR2Store(), tmp_path)
    owner.initialize()
    owner.commit([interest.attempt("duplicates", rows=interest.records() + interest.records())])
    assert owner.fixed().value()["scopes"][interest.DAY.isoformat()]["record_count"] == 2
    owner.commit([interest.attempt("partial", at=interest.AT + timedelta(hours=1), partial=True)])
    assert owner.fixed().value()["scopes"][interest.DAY.isoformat()]["record_count"] == 2
    assert owner.fixed().index().incomplete
    owner.commit([interest.attempt("empty", at=interest.AT + timedelta(hours=2), rows=[])])
    assert owner.fixed().value()["scopes"][interest.DAY.isoformat()]["record_count"] == 0


def test_margin_interest_same_clock_disagreement_and_later_recovery(tmp_path):
    owner = MarginInterestL1(MemoryR2Store(), tmp_path)
    owner.initialize()
    owner.commit([interest.attempt("a")])
    assert owner.commit([interest.attempt("b", rows=[])])["held"] == ["b"]
    assert owner.fixed().index().incomplete
    owner.commit([interest.attempt("c", at=interest.AT + timedelta(hours=1))])
    assert not owner.fixed().index().incomplete


@pytest.mark.parametrize(
    "query",
    [
        {"disc_date": reports.DAY.isoformat(), "code": "13010"},
        {"date": reports.DAY.isoformat()},
        {"calc_date": reports.DAY.isoformat()},
        {"disc_date_from": reports.DAY.isoformat(), "disc_date_to": reports.DAY.isoformat()},
    ],
    ids=["filtered", "date", "calc-date", "disc-date-range"],
)
def test_filtered_or_wrong_date_query_cannot_establish_full_disclosure_day(tmp_path, query):
    owner = ShortSaleReportsL1(MemoryR2Store(), tmp_path)
    owner.initialize()
    item = reports.attempt("filtered")
    filtered = replace(item, pages=(replace(item.pages[0], query=query),))
    with pytest.raises(ValueError, match="unfiltered"):
        owner.commit([filtered])
    assert not owner.fixed().value()["scopes"]


def test_raw_repeated_rows_and_order_are_part_of_short_sale_identity(tmp_path):
    owner = ShortSaleReportsL1(MemoryR2Store(), tmp_path)
    owner.initialize()
    first = reports.records()[0]
    second = {**first, "ShrtPosToSO": 0.008, "Unknown": {"PubDate": "not-an-alias"}}
    original = reports.attempt("original", rows=[first, first, second])
    owner.commit([original])
    fixed = owner.fixed()
    changed = reports.attempt(
        "reordered", at=reports.AT + timedelta(hours=1), rows=[second, first, first]
    )
    assert owner.commit([changed])["changed"] == ["reordered"]
    assert next(fixed.requests(owner.store, days=[reports.DAY])).request.records() == [
        first,
        first,
        second,
    ]
    assert next(owner.fixed().requests(owner.store, days=[reports.DAY])).request.records() == [
        second,
        first,
        first,
    ]
