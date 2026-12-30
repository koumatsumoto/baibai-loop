from datetime import date

import pytest

from baibai_jobs.integration.us_sec_intake_plan import plan_us_sec_intake

MONDAY = date(2026, 11, 23)
TUESDAY = date(2026, 11, 24)
WEDNESDAY = date(2026, 11, 25)
FRIDAY = date(2026, 11, 27)
ISSUER = "0000021344"
OTHER = "0000320193"
OUTSIDE = "0001045810"
OLD = (ISSUER, "0000021344-26-000001")
NEW = (ISSUER, "0000021344-26-000002")
LATER = (OTHER, "0000320193-26-000003")
INELIGIBLE = (OUTSIDE, "0001045810-26-000004")


def test_stops_before_an_unpublished_day_even_if_a_later_day_arrived():
    plan = plan_us_sec_intake(
        scanned_through=MONDAY,
        filings_by_index_day={WEDNESDAY: (LATER,), TUESDAY: None},
        usable_ciks={ISSUER, OTHER},
        completed=set(),
        previous_pending=(OLD,),
        max_filings=4,
    )

    assert plan.scanned_through == MONDAY
    assert plan.requested == (OLD,)
    assert plan.pending_after(attempted=set(), completed=set()) == (OLD,)


def test_records_a_received_empty_index_and_skips_non_index_days():
    plan = plan_us_sec_intake(
        scanned_through=TUESDAY,
        filings_by_index_day={WEDNESDAY: (), FRIDAY: ()},
        usable_ciks=set(),
        completed=set(),
        previous_pending=(),
        max_filings=4,
    )

    assert plan.scanned_through == FRIDAY
    assert plan.requested == plan.deferred == ()


def test_removes_complete_and_out_of_scope_filings_and_combines_issuer_requests():
    plan = plan_us_sec_intake(
        scanned_through=MONDAY,
        filings_by_index_day={
            WEDNESDAY: (LATER, NEW),
            TUESDAY: (INELIGIBLE, NEW, OLD, NEW),
            MONDAY: ((ISSUER, "0000021344-26-000000"),),
        },
        usable_ciks={ISSUER, OTHER},
        completed={OLD},
        previous_pending=(OLD, INELIGIBLE, NEW, NEW),
        max_filings=4,
    )

    assert plan.scanned_through == WEDNESDAY
    assert plan.requested == (NEW, LATER)
    assert plan.by_issuer == {ISSUER: (NEW[1],), OTHER: (LATER[1],)}

    both = plan_us_sec_intake(
        scanned_through=WEDNESDAY,
        filings_by_index_day={},
        usable_ciks={ISSUER, OTHER},
        completed=set(),
        previous_pending=(OLD, LATER, NEW),
        max_filings=4,
    )
    assert both.by_issuer == {ISSUER: (OLD[1], NEW[1]), OTHER: (LATER[1],)}


def test_resumes_after_a_partial_run_without_discarding_failed_requests():
    plan = plan_us_sec_intake(
        scanned_through=MONDAY,
        filings_by_index_day={TUESDAY: (LATER, NEW)},
        usable_ciks={ISSUER, OTHER},
        completed=set(),
        previous_pending=(OLD,),
        max_filings=1,
    )

    assert plan.scanned_through == TUESDAY
    assert plan.requested == (OLD,)
    assert plan.deferred == (NEW, LATER)
    assert plan.pending_after(attempted={OLD}, completed={OLD}) == (NEW, LATER)
    # The failed request is still queued without starving the deferred filings.
    resumed = plan_us_sec_intake(
        scanned_through=plan.scanned_through,
        filings_by_index_day={TUESDAY: (LATER, NEW)},
        usable_ciks={ISSUER, OTHER},
        completed=set(),
        previous_pending=plan.pending_after(attempted={OLD}, completed=set()),
        max_filings=2,
    )

    assert resumed.requested == (NEW, LATER)
    assert resumed.pending_after(attempted={NEW, LATER}, completed={LATER}) == (OLD, NEW)


def test_unavailable_roster_does_not_advance_or_discard_previous_work():
    plan = plan_us_sec_intake(
        scanned_through=MONDAY,
        filings_by_index_day={TUESDAY: (LATER,)},
        usable_ciks=None,
        completed=set(),
        previous_pending=(OLD, OLD, NEW),
        max_filings=4,
    )

    assert plan.scanned_through == MONDAY
    assert plan.requested == ()
    assert plan.pending_after(attempted=set(), completed=set()) == (OLD, NEW)


def test_zero_budget_records_all_new_work_without_attempting_any():
    plan = plan_us_sec_intake(
        scanned_through=None,
        filings_by_index_day={MONDAY: (LATER, OLD)},
        usable_ciks={ISSUER, OTHER},
        completed=set(),
        previous_pending=(),
        max_filings=0,
    )

    assert plan.scanned_through == MONDAY
    assert plan.requested == ()
    assert plan.pending_after(attempted=set(), completed=set()) == (OLD, LATER)


@pytest.mark.parametrize("limit", [-1, True])
def test_rejects_invalid_filing_budget(limit):
    with pytest.raises(ValueError, match="nonnegative filing limit"):
        plan_us_sec_intake(
            scanned_through=None,
            filings_by_index_day={},
            usable_ciks=None,
            completed=set(),
            previous_pending=(),
            max_filings=limit,
        )


@pytest.mark.parametrize(
    ("limit", "cold_count", "pending_count", "daily_count"),
    [
        (64, 100, 75, 32),
        (64, 1, 75, 63),
        (64, 0, 75, 64),
        (64, 100, 9, 9),
        (1, 100, 75, 1),
        (0, 100, 75, 0),
    ],
)
def test_share_slots_preserves_fifo_and_uses_capacity_of_both_queues(
    limit, cold_count, pending_count, daily_count
):
    pending = tuple((ISSUER, f"{ISSUER}-26-{i:06d}") for i in range(pending_count))
    plan = plan_us_sec_intake(
        scanned_through=MONDAY,
        filings_by_index_day={},
        usable_ciks={ISSUER},
        completed=set(),
        previous_pending=pending,
        max_filings=limit,
    )
    shared = plan.share_with_cold(max_filings=limit, cold_count=cold_count)
    assert shared.scanned_through == plan.scanned_through
    assert shared.requested == pending[:daily_count]
    assert shared.deferred == pending[daily_count:]
    assert len(shared.requested) + min(cold_count, limit - daily_count) == min(
        limit, pending_count + cold_count
    )


def test_newly_inspected_accession_does_not_overtake_unattempted_existing_queue():
    plan = plan_us_sec_intake(
        scanned_through=MONDAY,
        filings_by_index_day={},
        usable_ciks={ISSUER, OTHER},
        completed=set(),
        previous_pending=(OLD, NEW, LATER),
        max_filings=2,
    ).share_with_cold(max_filings=2, cold_count=1)
    cold = (OUTSIDE, "0001045810-26-000011")
    assert plan.requested == (OLD,)
    assert plan.deferred == (NEW, LATER)
    assert plan.pending_after(attempted={OLD}, completed=set(), additional=(cold,)) == (
        NEW,
        LATER,
        cold,
        OLD,
    )
    assert plan.pending_after(attempted={OLD, cold}, completed=set(), additional=(cold,)) == (
        NEW,
        LATER,
        OLD,
        cold,
    )
