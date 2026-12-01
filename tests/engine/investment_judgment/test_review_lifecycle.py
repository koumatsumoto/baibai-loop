"""Shared authoring chronology keeps UTC instants distinct in a repeated local hour."""

from datetime import datetime
from zoneinfo import ZoneInfo

from baibai_engine.investment_judgment.independent_review.lifecycle import review_is_in_order


def test_review_can_follow_its_draft_across_the_repeated_ny_hour() -> None:
    ny = ZoneInfo("America/New_York")
    draft = datetime(2026, 11, 1, 1, 50, tzinfo=ny, fold=0)
    review = datetime(2026, 11, 1, 1, 5, tzinfo=ny, fold=1)
    assert review_is_in_order(draft, review)
    assert review_is_in_order(draft, review, by=review)
    assert not review_is_in_order(draft, review, by=draft)
    assert not review_is_in_order(review, draft)
