"""Source-specific fulfillment stays independent from L2 and fixed historical rules."""

import json
import sqlite3
from contextlib import closing
from datetime import date, timedelta

import pytest
from tests.helpers.jquants_receipts import body
from tests.helpers.margin_interest_native import AT, DAY, attempt, calendar, records
from tests.helpers.r2_store import MemoryR2Store

from baibai_engine.data_collection.providers.jquants.calendar_native import (
    HEAD_KEY as CALENDAR_HEAD,
)
from baibai_engine.data_collection.providers.jquants.calendar_native import (
    PREFIX as CALENDAR_PREFIX,
)
from baibai_engine.data_collection.providers.jquants.calendar_native import (
    CalendarAttempt,
    CalendarL1,
    FixedCalendarL1,
)
from baibai_engine.data_collection.providers.jquants.contracts import (
    JQuantsPage,
    JQuantsRateLimitError,
)
from baibai_engine.data_collection.providers.jquants.margin_interest_native import (
    HEAD_KEY,
    PREFIX,
    MarginInterestL1,
    balance_days,
    plan_margin_interest_days,
)
from baibai_engine.storage.objects.r2 import LakePublishError
from baibai_jobs.acquisition.jquants_margin_interest_native import acquire_margin_interest_native
from baibai_jobs.integration.margin_interest_native import fixed_input, materialize_saved_input


class Client:
    def __init__(self, *, at=AT, rows=None, partial=False, callback=None):
        self.at, self.rows, self.partial, self.callback = at, rows, partial, callback
        self.calls = []

    def close(self):
        pass

    def pages(self, source, query):
        self.calls.append((source, query))
        if self.callback:
            self.callback()
        yield JQuantsPage(
            source,
            query,
            self.at,
            body(
                records(date.fromisoformat(query["date"])) if self.rows is None else self.rows,
                cursor="next" if self.partial else None,
            ),
        )
        if self.partial:
            raise JQuantsRateLimitError("synthetic stop")


def setup(tmp_path, *, start=DAY, end=DAY, omit=(), closed=()):
    store = MemoryR2Store()
    owner = MarginInterestL1(store, tmp_path / "raw")
    owner.initialize()
    cal = calendar(store, tmp_path / "calendar", start, end, omit=omit, closed=closed)
    return store, owner, cal


def test_normal_plan_preserves_transition_lags_and_all_daily_history(tmp_path):
    start, end = date(2026, 2, 13), date(2026, 10, 1)
    _, owner, cal = setup(tmp_path, start=start, end=end)
    plan = plan_margin_interest_days(owner.fixed(), cal.index(), asof=end)
    assert date(2026, 9, 18) in plan.days
    assert not set(plan.days).intersection(date(2026, 9, d) for d in range(19, 25))
    assert [d for d in plan.days if d >= DAY] == [
        DAY,
        date(2026, 9, 28),
        date(2026, 9, 29),
        date(2026, 9, 30),
    ]
    # The weekly source uses a 230-calendar-day window, not a seven-day overlap.
    assert min(plan.days) == date(2026, 2, 13)
    assert not plan.unknown_calendar_days


def test_two_later_sessions_weekly_and_one_daily_including_holidays(tmp_path):
    start, end = date(2026, 9, 7), date(2026, 9, 29)
    _, owner, cal = setup(tmp_path, start=start, end=end, closed=(date(2026, 9, 14),))
    before = plan_margin_interest_days(
        owner.fixed(), cal.index(), asof=date(2026, 9, 15), start=start, end=date(2026, 9, 11)
    )
    # Historical backfill can deliberately acquire an endpoint before it is due.
    assert date(2026, 9, 11) in before.days
    normal = plan_margin_interest_days(owner.fixed(), cal.index(), asof=date(2026, 9, 15))
    assert date(2026, 9, 11) not in normal.days
    normal = plan_margin_interest_days(owner.fixed(), cal.index(), asof=date(2026, 9, 16))
    assert date(2026, 9, 11) in normal.days
    assert DAY not in plan_margin_interest_days(owner.fixed(), cal.index(), asof=DAY).days
    assert DAY in plan_margin_interest_days(owner.fixed(), cal.index(), asof=date(2026, 9, 28)).days


def test_unknown_calendar_never_becomes_closed_or_silent_smaller_scope(tmp_path):
    missing = date(2026, 9, 28)
    _, owner, cal = setup(tmp_path, start=DAY, end=date(2026, 9, 29), omit=(missing,))
    plan = plan_margin_interest_days(
        owner.fixed(), cal.index(), asof=date(2026, 9, 29), start=DAY, end=date(2026, 9, 29)
    )
    assert plan.unknown_calendar_days == (missing,)
    assert plan.days == (DAY, date(2026, 9, 29))


def test_early_weekly_empty_uses_real_equal_confirmation_and_final_week_exception(tmp_path):
    first, last = date(2026, 9, 7), date(2026, 9, 30)
    store, owner, cal = setup(tmp_path, start=first, end=last)
    week = date(2026, 9, 11)
    early = AT.replace(month=9, day=15, hour=1)
    owner.commit([attempt("empty", day=week, at=early, rows=[])])
    assert (
        week
        in plan_margin_interest_days(
            owner.fixed(), cal.index(), asof=last, start=first, end=week
        ).days
    )
    late = AT.replace(month=9, day=15, hour=15)  # Sept 16 in JST; publication day was Sept 15.
    owner.commit([attempt("confirm", day=week, at=late, rows=[])])
    assert (
        week
        not in plan_margin_interest_days(
            owner.fixed(), cal.index(), asof=last, start=first, end=week
        ).days
    )
    assert next(owner.fixed().requests(store, days=[week])).request.received_at == early
    assert owner.fixed().index().receipts[0].received_at == late
    final = date(2026, 9, 18)
    owner.commit([attempt("final-empty", day=final, at=AT, rows=[])])
    assert (
        final
        in plan_margin_interest_days(
            owner.fixed(), cal.index(), asof=last, start=final, end=final
        ).days
    )


def test_finite_final_week_empty_remains_pending_with_endpoint_only_calendar(tmp_path):
    final = date(2026, 9, 18)
    _, owner, cal = setup(tmp_path, start=final, end=final)
    owner.commit([attempt("final-empty", day=final, rows=[])])
    plan = plan_margin_interest_days(
        owner.fixed(), cal.index(), asof=AT.date(), start=final, end=final
    )
    assert plan.days == (final,)
    assert plan.unknown_calendar_days == ()  # Its final publication date is already known.


def test_finite_early_empty_does_not_hide_missing_publication_calendar(tmp_path):
    week = date(2026, 9, 11)
    _, owner, cal = setup(tmp_path, start=week, end=week)
    owner.commit([attempt("early-empty", day=week, at=AT.replace(day=14, month=9), rows=[])])
    plan = plan_margin_interest_days(
        owner.fixed(), cal.index(), asof=AT.date(), start=week, end=week
    )
    assert plan.days == (week,)
    assert plan.unknown_calendar_days == (date(2026, 9, 12), date(2026, 9, 13))


def test_finite_empty_needs_only_two_proven_sessions_before_jst_confirmation(tmp_path):
    week, publication = date(2017, 5, 5), date(2017, 5, 9)
    _, owner, cal = setup(
        tmp_path,
        start=week,
        end=publication,
        omit=(date(2017, 5, 6),),
    )
    # Two later known sessions prove publication before this check even though
    # an intervening day and the years after this finite backfill are absent.
    owner.commit(
        [
            attempt(
                "skipped-week", day=week, at=AT.replace(year=2017, month=5, day=9, hour=15), rows=[]
            )
        ]
    )
    plan = plan_margin_interest_days(
        owner.fixed(), cal.index(), asof=AT.date(), start=week, end=week
    )
    assert plan.days == plan.unknown_calendar_days == ()


def test_explicit_backfill_keeps_prepublication_empty_pending(tmp_path):
    week = date(2026, 9, 11)
    _, owner, cal = setup(tmp_path, start=week, end=date(2026, 9, 14))
    owner.commit([attempt("early-empty", day=week, at=AT.replace(day=14, month=9), rows=[])])
    plan = plan_margin_interest_days(
        owner.fixed(), cal.index(), asof=date(2026, 9, 14), start=week, end=week
    )
    assert plan.days == (week,)
    assert plan.unknown_calendar_days == ()


def test_daily_empty_retries_and_nonempty_malformed_l2_is_not_refetched(tmp_path):
    store, owner, cal = setup(tmp_path)
    owner.commit([attempt("empty", rows=[])])
    assert plan_margin_interest_days(
        owner.fixed(), cal.index(), asof=DAY, start=DAY, end=DAY
    ).days == (DAY,)
    owner.commit([attempt("raw", at=AT + timedelta(hours=1), rows=[{"Date": DAY.isoformat()}])])
    assert (
        plan_margin_interest_days(owner.fixed(), cal.index(), asof=DAY, start=DAY, end=DAY).days
        == ()
    )
    saved = fixed_input(
        store, owner.fixed(), cal, start=DAY, end=DAY, evaluated_at=AT + timedelta(hours=1)
    )
    result = materialize_saved_input(store, saved, output=tmp_path / "partial.sqlite")
    assert result["coverage_status"] == "partial"
    assert result["daily_rows"] == 0


def test_wrong_balance_date_does_not_settle_normal_daily_acquisition(tmp_path):
    published = date(2026, 9, 28)
    store, owner, cal = setup(tmp_path, end=published)
    wrong = Client(rows=records(published, publication=published + timedelta(days=1)))
    report = acquire_margin_interest_native(
        owner, cal, asof=published, client=wrong, clock=lambda: wrong.at
    )
    assert wrong.calls == [("margin_interest", {"date": DAY.strftime("%Y%m%d")})]
    assert report["failed"] == 1
    assert report["remaining"]["days"] == [DAY.isoformat()]
    (failed,) = owner.fixed().requests(store, days=(DAY,))
    assert failed.request is None
    assert failed.last_received_at == wrong.at

    retry = MarginInterestL1(store, tmp_path / "retry")
    correct = Client(at=AT + timedelta(hours=1), rows=records(DAY, publication=published))
    report = acquire_margin_interest_native(
        retry, cal, asof=published, client=correct, clock=lambda: correct.at
    )
    assert correct.calls == wrong.calls
    assert report["changed"] == 1
    assert report["incomplete"] == 0
    (received,) = retry.fixed().requests(store, days=(DAY,))
    assert received.request.records() == records(DAY, publication=published)


def test_force_backfill_is_finite_and_includes_last_day(tmp_path):
    _, owner, cal = setup(tmp_path)
    owner.commit([attempt("one")])
    assert balance_days(cal.index(), start=DAY, end=DAY)[0] == (DAY,)
    assert (
        plan_margin_interest_days(owner.fixed(), cal.index(), asof=DAY, start=DAY, end=DAY).days
        == ()
    )
    assert plan_margin_interest_days(
        owner.fixed(), cal.index(), asof=DAY, start=DAY, end=DAY, force=True
    ).days == (DAY,)
    for kwargs in ({"force": True}, {"start": DAY}, {"start": DAY, "end": DAY + timedelta(days=1)}):
        with pytest.raises(ValueError, match=r"backfill|interval"):
            plan_margin_interest_days(owner.fixed(), cal.index(), asof=DAY, **kwargs)


def test_weekly_backfill_does_not_treat_midweek_range_end_as_week_end(tmp_path):
    monday, friday = date(2026, 9, 14), date(2026, 9, 18)
    _, _, cal = setup(tmp_path, start=monday, end=friday)
    assert balance_days(cal.index(), start=monday, end=monday) == ((), (), ())
    assert balance_days(cal.index(), start=monday, end=friday)[0] == (friday,)


def test_weekly_backfill_reports_missing_later_calendar_days(tmp_path):
    thursday, friday = date(2026, 9, 17), date(2026, 9, 18)
    store, owner, cal = setup(tmp_path, start=thursday, end=thursday)
    expected, unknown, _ = balance_days(cal.index(), start=thursday, end=thursday)
    assert expected == ()
    assert unknown == (friday,)

    saved = fixed_input(store, owner.fixed(), cal, start=thursday, end=thursday, evaluated_at=AT)
    result = materialize_saved_input(store, saved, output=tmp_path / "unknown-friday.sqlite")
    assert result["weekly_coverage_status"] == "partial"


def test_weekly_backfill_reads_each_weeks_friday_in_one_calendar_window(tmp_path, monkeypatch):
    from baibai_engine.data_collection.providers.jquants import margin_interest_native as source

    first, thursday, friday = date(2026, 9, 7), date(2026, 9, 17), date(2026, 9, 18)
    other_friday = date(2026, 9, 11)
    _, _, cal = setup(tmp_path, start=first, end=friday, closed=(other_friday, friday))
    reads = []
    read_sessions = source.calendar_sessions

    def read(index, *, start, end):
        reads.append((start, end))
        return read_sessions(index, start=start, end=end)

    monkeypatch.setattr(source, "calendar_sessions", read)
    assert balance_days(cal.index(), start=first, end=thursday) == (
        (date(2026, 9, 10), thursday),
        (),
        (),
    )
    assert reads == [(first, friday)]


def test_fixed_input_retains_the_calendar_evidence_after_selection_end(tmp_path):
    thursday, friday = date(2026, 9, 17), date(2026, 9, 18)
    store, owner, cal = setup(tmp_path, start=thursday, end=friday, closed=(friday,))
    saved = fixed_input(store, owner.fixed(), cal, start=thursday, end=thursday, evaluated_at=AT)
    calendar_input = saved.descriptor["summary"]["calendar_input"]
    assert calendar_input["descriptor"]["summary"]["selection_end"] == friday.isoformat()


def test_weekly_expected_balance_uses_checked_later_day_not_the_head_claim(tmp_path):
    thursday, friday = date(2026, 9, 17), date(2026, 9, 18)
    store, owner, honest = setup(tmp_path, start=thursday, end=friday, closed=(friday,))
    head = honest.value()
    head["days"][friday.isoformat()]["division"] = "1"  # Not the stored closed response.
    disputed = FixedCalendarL1(json.dumps(head).encode(), honest.etag)

    def prepare(calendar):
        return fixed_input(
            store, owner.fixed(), calendar, start=thursday, end=thursday, evaluated_at=AT
        )

    control = prepare(honest)
    assert control.descriptor["summary"]["expected_days"] == [thursday.isoformat()]
    assert control.descriptor["summary"]["unknown_calendar_days"] == []

    saved = prepare(disputed)
    assert saved.descriptor["summary"]["expected_days"] == []
    assert saved.descriptor["summary"]["unknown_calendar_days"] == [friday.isoformat()]
    result = materialize_saved_input(store, saved, output=tmp_path / "unknown-friday.sqlite")
    assert result["weekly_coverage_status"] == "partial"
    assert result["calendar_unavailable_days"] == 1
    assert result["unresolved_days"] == []  # Unknown Friday does not claim Thursday was due.


def test_weekly_cold_read_verifies_friday_pack_outside_output(tmp_path):
    thursday, friday = date(2026, 9, 17), date(2026, 9, 18)
    store, owner, _ = setup(tmp_path, start=thursday, end=thursday)
    native = CalendarL1(store, tmp_path / "calendar")
    page = JQuantsPage(
        "market_calendar",
        {"from": friday.isoformat(), "to": friday.isoformat()},
        AT,
        body([{"Date": friday.isoformat(), "HolDiv": "0"}]),
    )
    native.commit([CalendarAttempt("friday", friday, friday, AT, (page,))])
    selected = native.fixed()
    saved = fixed_input(
        store, owner.fixed(), selected, start=thursday, end=thursday, evaluated_at=AT
    )
    healthy = tmp_path / "current-healthy.sqlite"
    materialize_saved_input(store, saved, output=healthy)
    with closing(sqlite3.connect(healthy)) as conn:
        assert conn.execute("SELECT day FROM jquants_market_calendar").fetchall() == [
            (thursday.isoformat(),)
        ]
    pack = selected.value()["receipts"]["friday"]["pack"]
    del store.values[CALENDAR_PREFIX + "packs/" + pack + ".json.gz"]
    del store.values[CALENDAR_HEAD]
    out = tmp_path / "current-missing-original.sqlite"
    with pytest.raises(LakePublishError, match="calendar pack"):
        materialize_saved_input(store, saved, output=out)
    assert not out.exists()


def test_fixed_input_rejects_later_calendar_evidence_from_the_future(tmp_path):
    thursday, friday = date(2026, 9, 17), date(2026, 9, 18)
    store, owner, _ = setup(tmp_path, start=thursday, end=thursday)
    calendar_owner = CalendarL1(store, tmp_path / "calendar")
    later = AT + timedelta(days=1)
    page = JQuantsPage(
        "market_calendar",
        {"from": friday.isoformat(), "to": friday.isoformat()},
        later,
        body([{"Date": friday.isoformat(), "HolDiv": "0"}]),
    )
    calendar_owner.commit([CalendarAttempt("future-friday", friday, friday, later, (page,))])
    with pytest.raises(ValueError, match="later than the evaluation clock"):
        fixed_input(
            store,
            owner.fixed(),
            calendar_owner.fixed(),
            start=thursday,
            end=thursday,
            evaluated_at=AT,
        )


@pytest.mark.parametrize("explicit", [False, True])
def test_acquire_uses_compact_dates_and_frozen_calendar_without_l2(tmp_path, monkeypatch, explicit):
    asof = date(2026, 9, 28)
    store, owner, cal = setup(tmp_path, end=asof)
    index_calls = []
    original = FixedCalendarL1.index

    def read_index(snapshot):
        index_calls.append(snapshot)
        return original(snapshot)

    monkeypatch.setattr(FixedCalendarL1, "index", read_index)
    scope = {"start": DAY, "end": DAY} if explicit else {}
    client = Client(callback=lambda: store.values.pop(CALENDAR_HEAD, None))
    report = acquire_margin_interest_native(
        owner, cal, asof=asof, client=client, clock=lambda: AT, **scope
    )
    assert len(index_calls) == 1
    assert bool(report["remaining"]["unknown_calendar_days"]) is (not explicit)
    assert client.calls == [("margin_interest", {"date": "20260925"})]
    assert report["changed"] == 1
    assert report["incomplete"] == 0
    assert (owner.directory / "calendar-fixed.json").read_bytes() == cal.payload
    assert (
        json.loads((owner.directory / "plan.json").read_bytes())["calendar_sha256"]
        == cal.content_id
    )


@pytest.mark.parametrize("force", [False, True])
def test_partial_stops_and_keeps_pending_dates_and_raw_pages(tmp_path, force):
    second = date(2026, 9, 28)
    _, owner, cal = setup(tmp_path, end=second)
    if force:
        owner.commit([attempt("old", day=second)])
    client = Client(partial=True)
    report = acquire_margin_interest_native(
        owner,
        cal,
        asof=date(2026, 9, 28),
        start=DAY,
        end=second,
        force=force,
        client=client,
        clock=lambda: AT,
    )
    assert report["failed"] == report["halted"] == 1
    assert report["incomplete"] == 2
    assert len(client.calls) == 1
    assert report["remaining"]["days"] == [DAY.isoformat(), second.isoformat()]
    scopes = owner.fixed().value()["scopes"]
    assert set(scopes) == ({DAY.isoformat(), second.isoformat()} if force else {DAY.isoformat()})
    assert next(owner.fixed().requests(owner.store, days=[DAY])).error is not None


def test_cold_rebuild_keeps_weekly_daily_fields_without_newest_heads_or_prices(tmp_path):
    week = date(2026, 9, 18)
    store, owner, cal = setup(tmp_path, start=week, end=DAY)
    owner.commit(
        [attempt("weekly", day=week), attempt("daily", rows=records(publication=date(2026, 9, 28)))]
    )
    saved = fixed_input(store, owner.fixed(), cal, start=week, end=DAY, evaluated_at=AT)
    store.values.pop(HEAD_KEY)
    store.values.pop(CALENDAR_HEAD)
    output = tmp_path / "cold.sqlite"
    result = materialize_saved_input(store, saved, output=output)
    assert result["weekly_rows"] == result["daily_rows"] == 1
    assert result["coverage_status"] == "complete"
    with closing(sqlite3.connect(output)) as con:
        assert (
            con.execute("SELECT publication_date FROM jquants_all_issues_daily_margin").fetchone()[
                0
            ]
            == "2026-09-28"
        )
        assert con.execute("SELECT COUNT(*) FROM jquants_daily_bars").fetchone()[0] == 0
    with pytest.raises(FileExistsError):
        materialize_saved_input(store, saved, output=output)


def test_cold_final_week_empty_keeps_native_fulfillment_separate_from_l2_coverage(tmp_path):
    week = date(2026, 9, 18)
    store, owner, cal = setup(tmp_path, start=week, end=AT.date())
    owner.commit([attempt("empty", day=week, rows=[])])
    saved = fixed_input(store, owner.fixed(), cal, start=week, end=week, evaluated_at=AT)
    store.values.pop(HEAD_KEY)
    store.values.pop(CALENDAR_HEAD)
    output = tmp_path / "cold-empty.sqlite"
    result = materialize_saved_input(store, saved, output=output)
    assert result["coverage_status"] == "partial"
    assert result["unresolved_days"] == [week.isoformat()]
    with closing(sqlite3.connect(output)) as conn:
        assert conn.execute(
            "SELECT status,record_count FROM source_coverage WHERE source='jquants_weekly_margin'"
        ).fetchone() == ("ok", 0)


def test_cold_subset_does_not_inherit_another_weeks_unresolved_empty(tmp_path):
    final = date(2026, 9, 18)
    store, owner, cal = setup(tmp_path, start=final, end=AT.date())
    owner.commit([attempt("final-empty", day=final, rows=[]), attempt("daily")])
    saved = fixed_input(store, owner.fixed(), cal, start=final, end=DAY, evaluated_at=AT)
    result = materialize_saved_input(
        store, saved, output=tmp_path / "subset.sqlite", start=DAY, end=DAY
    )
    assert result["coverage_status"] == "complete"
    assert result["unresolved_days"] == []


def test_saved_input_future_time_and_corrupt_pack_fail_closed(tmp_path):
    store, owner, cal = setup(tmp_path)
    owner.commit([attempt("one")])
    with pytest.raises(ValueError, match="evaluation clock"):
        fixed_input(
            store, owner.fixed(), cal, start=DAY, end=DAY, evaluated_at=AT - timedelta(seconds=1)
        )
    saved = fixed_input(store, owner.fixed(), cal, start=DAY, end=DAY, evaluated_at=AT)
    for key in list(store.values):
        if key.startswith(PREFIX + "packs/"):
            store.values[key].body = b"corrupt"
    from baibai_engine.storage.objects.r2 import LakePublishError

    with pytest.raises(LakePublishError, match="integrity"):
        materialize_saved_input(store, saved, output=tmp_path / "bad.sqlite")
    assert not (tmp_path / "bad.sqlite").exists()


def test_read_code_returns_only_adopted_original_without_provider_or_writes(
    tmp_path, monkeypatch, capsys
):
    from baibai_jobs.acquisition import jquants_margin_interest_native as module

    store = MemoryR2Store()
    owner = MarginInterestL1(store, tmp_path / "work")
    owner.initialize()
    other_day = DAY + timedelta(days=3)
    row = {**records()[0], "Code": "70790", "ShrtVol": 0, "LongVal": None}
    other_row = {**records()[0], "Code": "13010"}
    rows = [row, other_row]
    owner.commit([attempt("first", rows=rows)])
    owner.commit([attempt("other", day=other_day)])
    owner.commit([attempt("equal", rows=rows, at=AT + timedelta(hours=1))])
    fixed = owner.fixed()
    pack = fixed.value()["receipts"]["first"]["pack"]
    store.get_keys.clear()
    store.put_keys.clear()
    monkeypatch.setattr(module, "Boto3R2Store", lambda **_: store)
    monkeypatch.setattr(module, "CalendarL1", lambda *a, **kw: pytest.fail("calendar read"))
    monkeypatch.setattr(module, "JQuantsHTTP", lambda *a, **kw: pytest.fail("provider request"))
    args = ["read", "--directory", str(owner.directory), "--balance-date", DAY.isoformat()]
    assert module.main([*args, "--code", "70790"]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "status": "observed",
        "code": "70790",
        "balance_date": DAY.isoformat(),
        "head_sha256": fixed.content_id,
        "receipt_id": "first",
        "pack_sha256": pack,
        "received_at": AT.isoformat(),
        "confirmed_at": (AT + timedelta(hours=1)).isoformat(),
        "record_count": 2,
        "record": row,
    }
    assert store.get_keys == [HEAD_KEY, f"{PREFIX}packs/{pack}.json.gz"]
    assert not store.put_keys
    assert not store.delete_keys
    store.get_keys.clear()
    assert module.main([*args, "--code", "701A0"]) == 0
    absent = json.loads(capsys.readouterr().out)
    assert absent["status"] == "not_observed"
    assert absent["record"] is None
    assert absent["receipt_id"] == "first"
    assert absent["record_count"] == 2
    assert store.get_keys == [HEAD_KEY, f"{PREFIX}packs/{pack}.json.gz"]
    assert not store.put_keys
    assert not store.delete_keys


def test_read_code_distinguishes_unresolved_and_missing_without_reading_old_receipt(
    tmp_path, monkeypatch, capsys
):
    from baibai_jobs.acquisition import jquants_margin_interest_native as module

    store = MemoryR2Store()
    owner = MarginInterestL1(store, tmp_path / "work")
    owner.initialize()
    owner.commit([attempt("old"), attempt("failed", partial=True, at=AT + timedelta(hours=1))])
    empty_day = DAY + timedelta(days=3)
    owner.commit([attempt("empty", day=empty_day, rows=[])])
    monkeypatch.setattr(module, "Boto3R2Store", lambda **_: store)
    args = ["read", "--directory", str(owner.directory), "--code", "13010", "--balance-date"]
    store.get_keys.clear()
    store.put_keys.clear()
    assert module.main([*args, DAY.isoformat()]) == 1
    unresolved = json.loads(capsys.readouterr().out)
    assert unresolved["status"] == "unresolved"
    assert unresolved["record"] is None
    assert store.get_keys == [HEAD_KEY]
    store.get_keys.clear()
    assert module.main([*args, (DAY + timedelta(days=1)).isoformat()]) == 1
    missing = json.loads(capsys.readouterr().out)
    assert missing["status"] == "unavailable"
    assert missing["record"] is None
    assert missing["record_count"] is None
    assert store.get_keys == [HEAD_KEY]
    assert module.main([*args, empty_day.isoformat()]) == 0
    empty = json.loads(capsys.readouterr().out)
    assert empty["status"] == "not_observed"
    assert empty["record"] is None
    assert empty["record_count"] == 0
    assert empty["receipt_id"] == "empty"
    assert not store.put_keys
    assert not store.delete_keys
    with pytest.raises(ValueError, match="five-character"):
        owner.read_code(day=DAY, code="1301", evaluated_at=AT)


@pytest.mark.parametrize("day", [DAY, date(2026, 9, 18)])
def test_commit_work_never_calls_empty_balance_success_and_uses_saved_calendar(
    tmp_path, monkeypatch, capsys, day
):
    from baibai_jobs.acquisition import jquants_margin_interest_native as module

    store = MemoryR2Store()
    owner = MarginInterestL1(store, tmp_path / "work")
    owner.initialize()
    cal = calendar(store, tmp_path / "cal", day, day)
    report = acquire_margin_interest_native(
        owner, cal, asof=AT.date(), start=day, end=day, client=Client(rows=[]), clock=lambda: AT
    )
    assert report["incomplete"] == 1
    store.values.pop(CALENDAR_HEAD)
    monkeypatch.setattr(module, "Boto3R2Store", lambda **_: store)
    assert module.main(["commit-work", "--directory", str(owner.directory)]) == 1
    assert json.loads(capsys.readouterr().out)["remaining"]["days"] == [day.isoformat()]
    owner.commit([attempt("recovered", day=day, at=AT + timedelta(hours=1))])
    assert module.main(["commit-work", "--directory", str(owner.directory)]) == 0


@pytest.mark.parametrize("attempted", [0, 1, 2])
def test_commit_work_requires_every_forced_day_to_be_rechecked(
    tmp_path, monkeypatch, capsys, attempted
):
    from baibai_jobs.acquisition import jquants_margin_interest_native as module

    days = [DAY, date(2026, 9, 28)]
    store, owner, cal = setup(tmp_path, end=days[-1])
    owner.commit([attempt("old-" + day.isoformat(), day=day) for day in days])
    at = AT + timedelta(hours=1)
    client = Client(at=at)

    def clock():
        if len(client.calls) == attempted:
            raise KeyboardInterrupt
        return at

    def acquire():
        return acquire_margin_interest_native(
            owner,
            cal,
            asof=AT.date(),
            start=DAY,
            end=days[-1],
            force=True,
            client=client,
            clock=clock,
        )

    if attempted < len(days):
        with pytest.raises(KeyboardInterrupt):
            acquire()
    else:
        assert acquire()["equal"] == 2
    monkeypatch.setattr(module, "Boto3R2Store", lambda **_: store)
    result = module.main(["commit-work", "--directory", str(owner.directory)])
    assert result == int(attempted < len(days))
    assert json.loads(capsys.readouterr().out)["remaining"]["days"] == [
        day.isoformat() for day in days[attempted:]
    ]


@pytest.mark.parametrize("stale_partial", [False, True])
def test_forced_acquire_and_replay_use_the_runs_own_attempts(
    tmp_path, monkeypatch, capsys, stale_partial
):
    from baibai_jobs.acquisition import jquants_margin_interest_native as module

    second = date(2026, 9, 28)
    store, owner, cal = setup(tmp_path, end=second)
    owner.commit([attempt("old-first"), attempt("old-second", day=second)])
    at = AT + timedelta(hours=-1 if stale_partial else 1)
    other = MarginInterestL1(store, tmp_path / "other")

    def update_unattempted_day():
        # Another CLI invocation can confirm this day, but this run never gets to it.
        other.commit([attempt("concurrent", day=second, at=at)])

    client = Client(
        at=at,
        partial=True,
        callback=None if stale_partial else update_unattempted_day,
    )
    report = acquire_margin_interest_native(
        owner,
        cal,
        asof=AT.date(),
        start=DAY,
        end=second,
        force=True,
        client=client,
        clock=lambda: at,
    )
    assert len(client.calls) == report["halted"] == 1
    if stale_partial:
        # A newer durable receipt resolves the older attempt, but the next day was skipped.
        assert report["held"] == 1
        expected = [second.isoformat()]
    else:
        assert report["failed"] == 1
        assert (
            owner.fixed().value()["scopes"][second.isoformat()]["confirmation_id"] == "concurrent"
        )
        expected = [DAY.isoformat(), second.isoformat()]
    assert report["remaining"]["days"] == expected

    monkeypatch.setattr(module, "Boto3R2Store", lambda **_: store)
    assert module.main(["commit-work", "--directory", str(owner.directory)]) == 1
    assert json.loads(capsys.readouterr().out)["remaining"]["days"] == expected


@pytest.mark.parametrize("use_fixed_calendar", [False, True])
def test_cli_bounded_research_and_saved_input_without_current_heads(
    tmp_path, monkeypatch, use_fixed_calendar
):
    from baibai_engine.machine_analysis.generation.calendar_inputs import (
        INPUT_PREFIX as CALENDAR_INPUT,
    )
    from baibai_engine.machine_analysis.generation.trading_activity_inputs import (
        MARGIN_INTEREST_INPUT,
    )
    from baibai_jobs import cli
    from baibai_jobs.acquisition import jquants_margin_interest_native as acquisition
    from baibai_jobs.integration import margin_interest_native as integration

    store = MemoryR2Store()
    calendar(store, tmp_path / "calendar", DAY, DAY)
    monkeypatch.setattr(acquisition, "Boto3R2Store", lambda **_: store)
    monkeypatch.setattr(integration, "Boto3R2Store", lambda **_: store)
    monkeypatch.setattr(acquisition, "JQuantsHTTP", lambda _: Client())
    directory = tmp_path / "work"
    assert (
        cli.main(["jquants-margin-interest-native", "initialize", "--directory", str(directory)])
        == 0
    )
    args = [
        "--directory",
        str(directory),
        "--asof",
        DAY.isoformat(),
        "--start",
        DAY.isoformat(),
        "--end",
        DAY.isoformat(),
    ]
    assert cli.main(["jquants-margin-interest-native", "plan", *args]) == 0
    assert cli.main(["jquants-margin-interest-native", "acquire", *args]) == 0
    assert (
        cli.main(["jquants-margin-interest-native", "commit-work", "--directory", str(directory)])
        == 0
    )
    output = tmp_path / "out"
    store.put_keys.clear()
    calendar_args = (
        ["--calendar-head", str(directory / "calendar-fixed.json")] if use_fixed_calendar else []
    )
    args = [
        "--work-directory",
        str(directory),
        "--start",
        DAY.isoformat(),
        "--end",
        DAY.isoformat(),
    ]
    assert (
        cli.main(
            [
                "rebuild-margin-interest-native",
                *args,
                "--output",
                str(output),
                *calendar_args,
            ]
        )
        == 0
    )
    assert any(key.startswith(MARGIN_INTEREST_INPUT.prefix) for key in store.put_keys)
    assert all(
        key.startswith((CALENDAR_INPUT, MARGIN_INTEREST_INPUT.prefix)) for key in store.put_keys
    )
    store.put_keys.clear()
    store.values.pop(HEAD_KEY)
    store.values.pop(CALENDAR_HEAD)
    assert (
        cli.main(
            [
                "rebuild-margin-interest-native",
                *args,
                "--output",
                str(tmp_path / "cold"),
                "--saved-input",
                str(output / "input.json"),
            ]
        )
        == 0
    )
    assert store.put_keys == []
