"""現在の銘柄調査の依頼・時点・有効な日本株コードを検証する。"""

from datetime import datetime, timedelta

import pytest

from baibai_engine.investment_judgment.workflow.selection import (
    ResearchRequest,
    validate_input_known_at,
    validate_japanese_research_codes,
)
from baibai_engine.investment_judgment.workflow.selection_policy import research_capacity
from baibai_engine.investment_judgment.workflow.selection_query import (
    load_generated_selection_context,
)

NOW = datetime.fromisoformat("2026-10-14T18:00:00+09:00")


@pytest.mark.parametrize(
    ("text", "scope", "tickers"),
    [
        (" ", "discover_new", ()),
        ("調査", "specified_stocks", ()),
        ("調査", "discover_new", ("1234",)),
        ("調査", "specified_stocks", ("285a", "285A")),
    ],
)
def test_request_rejects_missing_or_inconsistent_input(text, scope, tickers):
    with pytest.raises(ValueError, match="validation error"):
        ResearchRequest(text=text, scope=scope, requested_tickers=tickers)


@pytest.mark.parametrize("ticker", ["AAPL", "NVDA", "86A7", "8B97", "869E"])
def test_japanese_research_rejects_non_japanese_codes(ticker):
    with pytest.raises(ValueError, match="not a Japanese stock code"):
        validate_japanese_research_codes((ticker,))


@pytest.mark.parametrize(
    ("raw", "expected"), [("8697", "8697"), (" 285a ", "285A"), ("9a76", "9A76"), ("9a7a", "9A7A")]
)
def test_holding_request_normalizes_standard_japanese_codes(raw, expected):
    request = ResearchRequest(text="保有を確認", scope="review_positions", requested_tickers=(raw,))
    assert request.requested_tickers == (expected,)
    validate_japanese_research_codes(request.requested_tickers)


def test_execution_cutoff_is_aware_and_cannot_be_in_the_future():
    validate_input_known_at(NOW, now=NOW)
    with pytest.raises(ValueError, match="timezone"):
        validate_input_known_at(NOW.replace(tzinfo=None), now=NOW)
    with pytest.raises(ValueError, match="after execution"):
        validate_input_known_at(NOW + timedelta(seconds=1), now=NOW)


def test_reviewing_existing_holdings_does_not_truncate_them_to_the_new_research_budget():
    assert research_capacity("discover_new", 4).max_deep_research_targets == 3
    assert research_capacity("review_positions", 4).max_deep_research_targets == 4


def test_requested_research_date_cannot_be_after_the_information_cutoff(tmp_path):
    with pytest.raises(ValueError, match="Research date/cutoff is invalid"):
        load_generated_selection_context(
            request=ResearchRequest(
                text="指定銘柄", scope="specified_stocks", requested_tickers=("1234",)
            ),
            generation_id="current",
            screening_selection_id=None,
            research_as_of=NOW.date() + timedelta(days=1),
            known_at=NOW,
            runs_path=tmp_path / "runs",
            db_path=tmp_path / "app",
        )
    assert not any(tmp_path.iterdir())
