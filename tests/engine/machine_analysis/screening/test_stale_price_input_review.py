"""古い価格で事業仮説を消さず、価格・財務合格へも置き換えない。"""

from copy import deepcopy

import pytest
from tests.engine.machine_analysis.screening.test_financial_input_review import (
    case,
    current,
    project_unchanged,
)
from tests.helpers.financial_growth import payloads
from tests.helpers.technical_discovery import _metadata

from baibai_engine.investment_judgment.workflow.discovery import _members
from baibai_engine.machine_analysis.screening.policies.discovery import evaluate_discovery_rows


def stale_case(*, expansion=False, technical=False):
    data = case(reason="stale_price", expansion=expansion, technical=technical)
    data["company_financials"]["earnings_price"].update(
        price_date="2026-11-12", shares_ex_treasury=100.0, market_cap_yen=10000.0
    )
    return data


@pytest.mark.parametrize("technical", [False, True])
@pytest.mark.parametrize(
    ("expansion", "path"), [(False, "earning_power"), (True, "business_expansion")]
)
def test_stale_price_keeps_selected_nonprice_support_without_financial_clearance(
    expansion, path, technical
):
    data = stale_case(expansion=expansion, technical=technical)
    row = project_unchanged(data)
    baseline = project_unchanged(case(expansion=expansion, technical=technical))
    assert row["financial_state"] == baseline["financial_state"] == "not_selected"
    assert row["technical_state"] == baseline["technical_state"]
    assert row["screening_lane"] == "input_review"
    assert row["matched_paths"]["financial"] == row["coordinates"] == []
    assert "financial:stale_price" in row["missing"]
    assert baseline["matched_paths"]["financial"] == [path]
    assert {p["path_id"] for p in baseline["coordinates"]} == {path}


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("price_yen", None),
        ("price_yen", 0),
        ("price_yen", -1),
        ("price_date", None),
        ("price_date", "2026-11-13"),
        ("price_date", "2026-11-14"),
        ("shares_ex_treasury", None),
        ("shares_ex_treasury", 0),
        ("market_cap_yen", None),
        ("unavailable_reason", "unavailable_annual_profit"),
        ("unavailable_reason", "missing_capital_basis"),
    ],
)
def test_stale_reason_does_not_rescue_other_missing_or_invalid_price_inputs(field, value):
    data = stale_case()
    data["company_financials"]["earnings_price"][field] = value
    row = project_unchanged(data)
    assert row["screening_lane"] == "no_current_hypothesis"
    assert "financial:stale_price" not in row["missing"]


@pytest.mark.parametrize("expected", [None, "invalid-date", "2026-11-31", "2026-11-15"])
def test_stale_price_needs_a_known_expected_date_no_later_than_as_of(expected):
    data = stale_case()
    data["company_financials"]["expected_price_date"] = expected
    row = project_unchanged(data)
    assert row["screening_lane"] == "no_current_hypothesis"
    assert "financial:stale_price" not in row["missing"]


@pytest.mark.parametrize(
    "problem", ["missing_margin", "basis", "nonpositive_profit", "future_profit"]
)
def test_stale_price_does_not_supply_missing_earning_power(problem):
    data = stale_case()
    earnings = data["company_financials"]["earnings_price"]
    if problem == "missing_margin":
        current(data, "annual_ttm")["metrics"]["operating_margin"].update(
            value=None, reason="not_observed"
        )
    elif problem == "basis":
        earnings["statement_basis"] = "nonconsolidated"
    elif problem == "nonpositive_profit":
        earnings["profit_ttm_yen"] = 0.0
        earnings["profit_components"][0]["amount_yen"] = 0.0
    else:
        earnings["profit_components"][0]["disclosed_at"] = "2026-11-15"
    assert project_unchanged(data)["screening_lane"] == "no_current_hypothesis"


@pytest.mark.parametrize("reason", ["stale_price", "missing_capital_basis"])
def test_price_or_share_review_does_not_clear_losses_or_negative_equity(reason):
    from baibai_engine.machine_analysis.models.company_growth.reading import CompanyGrowthReader

    data = (
        stale_case(expansion=True)
        if reason == "stale_price"
        else case(expansion=True, reason=reason, technical=False)
    )
    current(data, "balance")["metrics"]["net_assets"]["value"] = -22.0
    without_review = deepcopy(data)
    without_review["company_financials"]["earnings_price"]["unavailable_reason"] = "other"
    row = project_unchanged(data)
    assert (
        row["financial_state"]
        == project_unchanged(without_review)["financial_state"]
        == "not_selected"
    )
    assert row["matched_paths"]["growth"] == []
    assert row["screening_lane"] == "input_review"
    assert f"financial:{reason}" in row["missing"]
    # The amounts belong to the company model, not to an all-market audit card.
    reader = CompanyGrowthReader(data["company_growth"])
    quarter = reader.observation(reader.latest_period, "quarter")
    balance = reader.observation(reader.latest_period, "balance")
    assert balance.metrics["net_assets"].value == -22.0
    assert reader.year_over_year(quarter, "operating_profit")[0].difference == -10.0


@pytest.mark.parametrize(
    ("state", "basis", "price", "expected", "noted"),
    [
        ("no_trade", "canonical_daily_ohlcv_all_six", None, "2026-11-13", True),
        ("absent", "canonical_daily_ohlcv_all_six", None, "2026-11-13", False),
        ("priced", "canonical_daily_ohlcv_all_six", None, "2026-11-13", False),
        ("no_trade", None, None, "2026-11-13", False),
        ("no_trade", "canonical_daily_ohlcv_all_six", 640.0, "2026-11-13", False),
        ("no_trade", "canonical_daily_ohlcv_all_six", None, "2026-11-15", False),
    ],
)
def test_no_trade_remains_a_price_fact_not_a_growth_or_eligibility_change(
    state, basis, price, expected, noted
):
    data = stale_case(technical=True)
    data["company_growth"] = payloads()["company_growth"]
    data["market_context"]["price"].update(
        close=640.0, resolved_date="2026-11-12", price_basis="price_adjusted_close"
    )
    path = data["technical_analysis"]["price_path"]
    path.update(
        expected_price_date=expected,
        latest_observed_price_date="2026-11-12",
        current_row_state="absent",
        current_price=price,
        freshness="missing_expected_close",
        row_state_basis=basis,
    )
    before = project_unchanged(data)
    path["current_row_state"] = state
    after = project_unchanged(data)
    assert before["missing"] == []
    assert after == {**before, "missing": ["price:no_trade"] if noted else []}
    assert after["screening_lane"] == "growth_research"
    assert after["price_ready"] is False
    assert after["technical_state"] == "unavailable"
    assert _members(after) == _members(before)
    assert "input_gap" in _members(after)
    old = evaluate_discovery_rows(_metadata(), tickers=("5678", "1234"), rows={"1234": before})
    new = evaluate_discovery_rows(_metadata(), tickers=("5678", "1234"), rows={"1234": after})
    assert old.result.tickers == new.result.tickers
    assert old.result.summary == new.result.summary
    assert old.price_inputs == new.price_inputs


def test_fresh_observed_price_is_not_labelled_no_trade():
    data = case()
    data["market_context"]["price"].update(
        close=110.0, resolved_date="2026-11-13", price_basis="price_adjusted_close"
    )
    row = project_unchanged(data)
    assert row["price_ready"] is True
    assert "price:no_trade" not in row["missing"]
