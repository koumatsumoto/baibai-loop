import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

import pytest

from baibai_engine.opportunities.model import OpportunityAssessment, ReviewedOpportunity
from baibai_engine.opportunities.store import initialize_store, read_current, save_reviewed


def _reviewed(
    market: str = "JP",
    ticker: str = "DEMO",
    share_class: str = "ordinary",
    as_of: str = "2026-12-09",
    reviewed_at: str = "2026-12-09T16:00:00Z",
    rationale: str = "The quoted price falls inside a wide valuation range.",
) -> ReviewedOpportunity:
    assessment = OpportunityAssessment.model_validate(
        {
            "author": "synthetic-analyst",
            "market": market,
            "ticker": ticker,
            "share_class": share_class,
            "currency": "JPY" if market == "JP" else "USD",
            "as_of": as_of,
            "quote_date": as_of,
            "quote_price": "100",
            "horizon_end": "2027-12-12",
            "conclusion": "undetermined",
            "rationale": rationale,
            "countercase": "Cash conversion could improve.",
            "revisit_when": "At the next quarterly filing.",
            "evidence": [{"label": "Synthetic quarterly filing"}],
        }
    )
    return ReviewedOpportunity.model_validate(
        {
            "assessment": assessment,
            "review": {
                "assessment_sha256": assessment.digest(),
                "reviewer": "synthetic-independent-reviewer",
                "reviewed_at": reviewed_at,
            },
        }
    )


def test_missing_is_not_empty_and_foreign_database_is_untouched(tmp_path: Path) -> None:
    store = tmp_path / "current editions.sqlite"
    with pytest.raises(FileNotFoundError):
        read_current(store)
    assert not store.exists()
    initialize_store(store)
    assert read_current(store) == ()
    initialize_store(store)
    foreign = tmp_path / "app.sqlite"
    with closing(sqlite3.connect(foreign)) as db:
        db.execute("CREATE TABLE ledger (id INTEGER PRIMARY KEY)")
    original = foreign.read_bytes()
    with pytest.raises(ValueError, match="not an opportunity store"):
        save_reviewed(foreign, _reviewed())
    assert foreign.read_bytes() == original


def test_market_ticker_class_are_independent_in_concurrent_first_saves(tmp_path: Path) -> None:
    store = tmp_path / "evaluations.sqlite"
    records = [
        _reviewed(market="US"),
        _reviewed(ticker="OTHER"),
        _reviewed(share_class="class-A"),
        _reviewed(),
    ]
    with ThreadPoolExecutor(max_workers=len(records)) as pool:
        assert list(pool.map(lambda row: save_reviewed(store, row), records)) == [
            row.assessment_id for row in records
        ]
    assert read_current(store) == (records[2], records[3], records[1], records[0])
    assert read_current(store, "US") == (records[0],)
    changed = _reviewed(as_of="2026-12-10", reviewed_at="2026-12-10T12:00:00Z")
    assert save_reviewed(store, changed) == changed.assessment_id
    assert read_current(store, "JP") == (records[2], changed, records[1])
    assert read_current(store, "US") == (records[0],)


def test_stale_conflict_and_retries_keep_one_canonical_review(tmp_path: Path) -> None:
    store = tmp_path / "evaluations.sqlite"
    first = _reviewed()
    corrected = _reviewed(
        reviewed_at="2026-12-09T18:30:00Z", rationale="The confirmed filing changes the range."
    )
    save_reviewed(store, first)
    save_reviewed(store, corrected)
    assert save_reviewed(store, corrected) == corrected.assessment_id
    # A late review of yesterday cannot supersede today's assessment.
    old = _reviewed(as_of="2026-12-08", reviewed_at="2026-12-11T16:00:00Z")
    with pytest.raises(ValueError, match="stale"):
        save_reviewed(store, old)
    with pytest.raises(ValueError, match="stale"):
        save_reviewed(store, first)
    conflict = _reviewed(
        reviewed_at="2026-12-09T13:30:00-05:00", rationale="Different view at the same instant."
    )
    with pytest.raises(ValueError, match="conflicting"):
        save_reviewed(store, conflict)
    assert read_current(store) == (corrected,)


def test_parallel_corrections_cannot_lose_the_newest_result(tmp_path: Path) -> None:
    store = tmp_path / "evaluations.sqlite"
    first = _reviewed()
    newer = _reviewed(as_of="2026-12-10", reviewed_at="2026-12-10T16:00:00Z")
    with ThreadPoolExecutor(max_workers=2) as pool:
        old_write = pool.submit(save_reviewed, store, first)
        new_write = pool.submit(save_reviewed, store, newer)
        assert new_write.result() == newer.assessment_id
        old_error = old_write.exception()
        assert old_error is None or (
            isinstance(old_error, ValueError) and "stale assessment" in str(old_error)
        )
    assert read_current(store) == (newer,)


def test_only_payload_bound_to_review_can_replace_a_result(tmp_path: Path) -> None:
    store = tmp_path / "evaluations.sqlite"
    first = _reviewed()
    save_reviewed(store, first)
    changed = _reviewed(rationale="Changed draft not covered by the original review.")
    mismatched = changed.model_copy(update={"review": first.review})
    with pytest.raises(ValueError, match="review does not match"):
        save_reviewed(store, mismatched)
    assert read_current(store) == (first,)
