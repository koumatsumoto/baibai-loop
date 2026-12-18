"""外部評価の対象は現在一覧にある対象市場の国内普通株。"""

from dataclasses import replace

from tests.helpers.external_assessment_universe import build_current_listings
from tests.jobs.integration.test_listing_master_current import read_current_listing_master

from baibai_jobs.acquisition.external_assessments.daily import initialize
from baibai_jobs.acquisition.external_assessments.universe import current_listing_universe
from baibai_jobs.integration.listing_master_current import (
    LISTING_MASTER_CURRENT_KEY,
)


def current_rows():
    return read_current_listing_master(build_current_listings())["JP"].slice.rows


def test_current_universe_keeps_banks_and_alpha_tickers_but_excludes_other_products():
    result = current_listing_universe(current_rows())
    assert result == tuple(sorted((*map(str, range(1000, 3500)), "130A", "8306")))


def test_current_universe_excludes_inactive_and_parallel_issue_lines():
    rows = current_rows()
    first = rows[0]
    result = current_listing_universe(
        [
            replace(first, listing_state="unverified"),
            replace(first, key=("XTKS", "83065"), issue_type="preferred_stock"),
            *rows[1:],
        ]
    )
    assert result == tuple(sorted((*map(str, range(1001, 3500)), "130A", "8306")))


def test_only_eligible_rows_count_in_the_frozen_plan_not_every_domestic_issue():
    # The native response meets its 2,500 common-share floor including PRO/other
    # markets. Exactly 2,499 of those names are eligible for this acquisition.
    store = build_current_listings(count=2497)
    fixed = initialize(store, run_id="eligible-jp", source="monex")
    assert fixed.tickers == tuple(sorted((*map(str, range(1000, 3497)), "130A", "8306")))
    assert sum(len(cohort.pairs) for cohort in fixed.cohorts) == 2499
    del store.values[LISTING_MASTER_CURRENT_KEY]
    assert initialize(store, run_id="eligible-jp", source="monex", require_existing=True) == fixed


def test_unclassified_listing_is_not_a_target_and_does_not_stop_known_common_shares():
    rows = current_rows()
    assert current_listing_universe([replace(rows[0], japan=None), rows[1]]) == ("1001",)
