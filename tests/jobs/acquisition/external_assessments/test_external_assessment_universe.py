"""外部評価の対象は現在一覧にある対象市場の国内普通株。"""

from dataclasses import replace

import pytest
from tests.helpers.external_assessment_universe import build_current_listings

from baibai_jobs.acquisition.external_assessments.universe import current_listing_universe
from baibai_jobs.integration.listing_master_current import read_current_listing_master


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


def test_incomplete_current_universe_cannot_widen_to_nonordinary_or_duplicate_rows():
    rows = current_rows()
    with pytest.raises(ValueError, match="complete distinct common-stock population"):
        current_listing_universe(rows[50:])
    with pytest.raises(ValueError, match="complete distinct common-stock population"):
        current_listing_universe([*rows, rows[0]])
