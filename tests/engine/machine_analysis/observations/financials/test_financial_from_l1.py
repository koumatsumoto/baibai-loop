from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta

import pytest

from baibai_engine.data_collection.providers.jquants.contracts import (
    JQuantsPage,
    RetainedRequest,
    complete_request,
)
from baibai_engine.machine_analysis.observations.financials.from_l1 import rebuild_financial_days

DAY = date(2026, 11, 2)


def receipt(identity: str, at: datetime, data: list[dict[str, object]]) -> RetainedRequest:
    page = JQuantsPage(
        "financial_summaries",
        {"date": "20261102"},
        at,
        json.dumps({"data": data}).encode(),
    )
    return RetainedRequest(identity, complete_request([page]), None)


def record(value: int) -> dict[str, object]:
    return {"Code": "13010", "DiscDate": "2026-11-02", "DiscNo": "a", "Sales": value}


def test_latest_native_receipt_rebuilds_without_old_l2() -> None:
    at = datetime(2026, 11, 2, tzinfo=UTC)
    old = receipt("old", at, [record(1)])
    latest = receipt("new", at + timedelta(hours=1), [record(2)])
    result = rebuild_financial_days([latest, old], days=(DAY,))[DAY]
    assert result.request_id == "new"
    assert result.status == "ok"
    assert len(result.rows) == 1
    assert json.loads(result.rows[0][3])["Sales"] == 2


def test_empty_receipt_is_distinct_from_unavailable_and_incomplete() -> None:
    at = datetime(2026, 11, 2, tzinfo=UTC)
    incomplete = RetainedRequest("broken", None, "incomplete")
    result = rebuild_financial_days([receipt("empty", at, []), incomplete], days=(DAY,))[DAY]
    assert result.request_id == "empty"
    assert result.rows == ()
    assert result.status == "ok"
    assert result.incomplete_requests == 1
    missing = rebuild_financial_days([incomplete], days=(DAY,))[DAY]
    assert missing.request_id is None
    assert missing.status == "unavailable"
    assert missing.incomplete_requests == 1


def test_equal_time_conflict_does_not_pick_a_winner() -> None:
    at = datetime(2026, 11, 2, tzinfo=UTC)
    with pytest.raises(ValueError, match="ambiguous"):
        rebuild_financial_days(
            [receipt("a", at, [record(1)]), receipt("b", at, [record(2)])], days=(DAY,)
        )[DAY]


@pytest.mark.parametrize("wrong_day", ["2026-11-01", "2026-11-03"])
def test_rejects_rows_outside_the_native_request_date(wrong_day: str) -> None:
    at = datetime(2026, 11, 2, tzinfo=UTC)
    row = {**record(1), "DiscDate": wrong_day}
    with pytest.raises(ValueError, match="outside"):
        rebuild_financial_days([receipt("a", at, [row])], days=(DAY,))[DAY]


def test_old_tie_does_not_mask_a_later_unambiguous_receipt() -> None:
    at = datetime(2026, 11, 2, tzinfo=UTC)
    result = rebuild_financial_days(
        [
            receipt("a", at, [record(1)]),
            receipt("b", at, [record(2)]),
            receipt("c", at + timedelta(hours=1), [record(3)]),
        ],
        days=(DAY,),
    )[DAY]
    assert result.request_id == "c"
    assert json.loads(result.rows[0][3])["Sales"] == 3


def test_duckdb_materialization_uses_only_the_rebuilt_day() -> None:
    import duckdb

    from baibai_engine.machine_analysis.observations.financials.from_l1 import (
        materialize_financial_days,
    )

    at = datetime(2026, 11, 2, tzinfo=UTC)
    result = rebuild_financial_days([receipt("new", at, [record(2)])], days=(DAY,))[DAY]
    with duckdb.connect(":memory:") as connection:
        materialize_financial_days(connection, [result], l1_coverage_status="partial")
        rows = connection.execute("SELECT * FROM financial_summaries").fetchall()
    assert rows == list(result.rows)


def test_incomplete_source_remains_visible_in_status() -> None:
    import duckdb

    from baibai_engine.machine_analysis.observations.financials.from_l1 import (
        materialize_financial_days,
    )

    at = datetime(2026, 11, 2, tzinfo=UTC)
    result = rebuild_financial_days(
        [receipt("new", at, [record(2)]), RetainedRequest("broken", None, "partial")], days=(DAY,)
    )[DAY]
    with duckdb.connect(":memory:") as connection:
        materialize_financial_days(connection, [result], l1_coverage_status="partial")
        assert connection.execute(
            "SELECT incomplete_requests FROM financial_receipt_status"
        ).fetchone() == (1,)


def test_incomplete_request_for_another_day_does_not_block_this_day() -> None:
    import duckdb

    from baibai_engine.machine_analysis.observations.financials.from_l1 import (
        materialize_financial_days,
    )

    at = datetime(2026, 11, 2, tzinfo=UTC)
    other = RetainedRequest("partial", None, "incomplete", {"date": "20261101"})
    result = rebuild_financial_days([receipt("new", at, [record(2)]), other], days=(DAY,))[DAY]
    assert result.incomplete_requests == 0
    with duckdb.connect(":memory:") as connection:
        materialize_financial_days(connection, [result], l1_coverage_status="partial")
        assert connection.execute("SELECT count(*) FROM financial_summaries").fetchone() == (1,)


@pytest.mark.parametrize(
    "malformed",
    [
        pytest.param({"Code": True}, id="boolean-code"),
        pytest.param({"Code": 13010}, id="integer-code"),
        pytest.param({"Code": 13010.0}, id="float-code"),
        pytest.param({"Code": ["13010"]}, id="array-code"),
        pytest.param({"Code": ""}, id="missing-code"),
        pytest.param({"DiscDate": "2026-11-02junk"}, id="date-suffix"),
        pytest.param({"DiscDate": "2026-02-30"}, id="impossible-date"),
        pytest.param({"DiscDate": "2026-11-02T00:00:00Z"}, id="timestamp-not-date"),
        pytest.param({"DiscDate": "20261102"}, id="query-format-not-response-date"),
        pytest.param({"DiscDate": 20261102}, id="nontext-date"),
    ],
)
def test_bad_native_identity_does_not_hide_good_disclosures(malformed) -> None:
    at = datetime(2026, 11, 2, tzinfo=UTC)
    genuine = {**record(1), "Code": "130A0", "DiscDate": "2026-11-02T00:00:00"}
    secondary = {**record(8), "Code": "130A1"}
    bad = {**record(9), "DiscNo": "bad", **malformed}
    day = rebuild_financial_days([receipt("one", at, [genuine, secondary, bad])], days=(DAY,))[DAY]
    assert day.status == "partial"
    assert day.rejected_count == day.excluded_count == 1
    assert [row[:3] for row in day.rows] == [("130A", DAY.isoformat(), "a")]
    assert json.loads(day.rows[0][3]) == genuine


def test_rejected_native_rows_remain_visible_as_partial() -> None:
    import duckdb

    from baibai_engine.machine_analysis.observations.financials.from_l1 import (
        materialize_financial_days,
    )

    at = datetime(2026, 11, 2, tzinfo=UTC)
    result = rebuild_financial_days(
        [receipt("bad", at, [{"Code": "", "DiscDate": "2026-11-02"}])], days=(DAY,)
    )[DAY]
    assert result.status == "partial"
    assert result.rejected_count == 1
    with duckdb.connect(":memory:") as connection:
        materialize_financial_days(connection, [result], l1_coverage_status="partial")
        assert connection.execute(
            "SELECT projection_status, rejected_count FROM financial_receipt_status"
        ).fetchone() == ("partial", 1)


def test_conflicting_financial_document_identity_still_stops_projection() -> None:
    at = datetime(2026, 11, 2, tzinfo=UTC)
    with pytest.raises(ValueError, match="conflicting financial document identity"):
        rebuild_financial_days([receipt("one", at, [record(1), record(2)])], days=(DAY,))


def test_duckdb_financial_projection_deduplicates_keys_without_rewriting_provider_fields() -> None:
    import duckdb

    from baibai_engine.machine_analysis.observations.financials.from_l1 import (
        materialize_financial_days,
    )

    at = datetime(2026, 11, 2, tzinfo=UTC)
    first = {**record(2), "FEPS": "", "NxFEPS": "0", "Uninterpreted": "provider value"}
    second = {"Code": "99990", "DiscDate": "2026-11-02", "DiscNo": "b"}
    native = [first, second, first.copy()]
    result = rebuild_financial_days([receipt("full", at, native)], days=(DAY,))[DAY]
    with duckdb.connect(":memory:") as new:
        materialize_financial_days(new, [result], l1_coverage_status="complete")
        rows = new.execute("SELECT * FROM financial_summaries ORDER BY ticker").fetchall()
    assert [
        (ticker, date, number, json.loads(payload)) for ticker, date, number, payload in rows
    ] == [
        ("1301", "2026-11-02", "a", first),
        ("9999", "2026-11-02", "b", second),
    ]


def test_multiple_days_are_built_in_one_pass_and_missing_is_not_empty() -> None:
    at = datetime(2026, 11, 2, tzinfo=UTC)
    other = date(2026, 11, 3)
    requests = iter(
        [
            receipt("new", at, [record(2)]),
            RetainedRequest("broken", None, "partial", {"date": "20261103"}),
        ]
    )
    result = rebuild_financial_days(requests, days=[DAY, other])
    assert result[DAY].request_id == "new"
    assert result[DAY].incomplete_requests == 0
    assert result[other].status == "unavailable"
    assert result[other].incomplete_requests == 1


def test_later_complete_receipt_resolves_prior_partial() -> None:
    at = datetime(2026, 11, 3, tzinfo=UTC)
    old_partial = RetainedRequest("old", None, "partial", {"date": "20261102"}, at)
    newer = receipt("new", at + timedelta(seconds=1), [record(2)])
    assert rebuild_financial_days([old_partial, newer], days=(DAY,))[DAY].incomplete_requests == 0


def test_verified_financial_rows_defer_rejected_receipt_errors_until_selection():
    from baibai_engine.data_collection.providers.jquants.contracts import (
        complete_request_with_records,
    )
    from baibai_engine.machine_analysis.observations.financials.jquants_normalization import (
        normalize_financial_summaries,
    )
    from baibai_engine.machine_analysis.observations.prepared_day_rows import PreparedDayRows

    at = datetime(2026, 11, 2, tzinfo=UTC)

    def checked(values, stamp):
        page = JQuantsPage(
            "financial_summaries",
            {"date": DAY.isoformat()},
            stamp,
            json.dumps({"data": [record(value) for value in values]}).encode(),
        )
        return complete_request_with_records((page,))

    early, early_rows = checked([1, 2], at)
    later, later_rows = checked([3], at + timedelta(minutes=1))
    prepared = PreparedDayRows("financial_summaries", normalize_financial_summaries)
    prepared.consume("old", early, early_rows)
    prepared.consume("new", later, later_rows)
    assert prepared.get("new", early) is None
    a, b = RetainedRequest("old", early, None), RetainedRequest("new", later, None)
    for ordered in ((a, b), (b, a)):
        assert rebuild_financial_days(
            ordered, days=(DAY,), prepared=prepared
        ) == rebuild_financial_days(ordered, days=(DAY,))
    with pytest.raises(ValueError, match="conflicting financial document identity"):
        rebuild_financial_days((a,), days=(DAY,), prepared=prepared)
