"""Supported recovery may need price-basis research without a financial match."""

from datetime import UTC, date, datetime, timedelta

import pytest
from tests.helpers.model_generation import materialize_generation, publish_generation

from baibai_engine.investment_judgment.workflow.discovery import discovery_context
from baibai_engine.investment_judgment.workflow.selection import ResearchRequest
from baibai_engine.investment_judgment.workflow.selection_query import (
    load_generated_selection_context,
)
from baibai_engine.machine_analysis.generation.assembly import CompanyModelInputs, generate_models
from baibai_engine.machine_analysis.generation.contracts import InputSnapshot
from baibai_engine.machine_analysis.models.company_financials.metrics.models import (
    DEFAULT_TTM_RULES,
)
from baibai_engine.machine_analysis.models.company_growth.models import InputRelease
from baibai_engine.machine_analysis.models.technical_analysis.price_path import observe_price_path
from baibai_engine.machine_analysis.observations.financials.jquants_models import (
    JQuantsFinancialSummary,
)
from baibai_engine.machine_analysis.observations.prices.price_models import PriceBar
from baibai_engine.machine_analysis.observations.prices.price_observation import price_calendar
from baibai_engine.machine_analysis.screening.discovery_contract import discovery_publication_id
from baibai_engine.machine_analysis.screening.discovery_index import read_discovery_index
from baibai_engine.machine_analysis.screening.policies.discovery import (
    evaluate_discovery_rows,
    project_discovery_row,
)
from baibai_engine.machine_analysis.screening.selection_store import ScreeningSelectionStore

_AS_OF = date(2025, 8, 29)
_TICKER = "1001"
_RELEASE = InputRelease(release_id="native-recovery-review", manifest_sha256="b" * 64)


def _generation(
    *,
    quote="current",
    treasury_shares=None,
    sector="情報・通信業",
    common_stock=True,
    margin_improved=True,
    prior_standard="JP",
    growth_match=False,
    equity=-50.0,
    parent_profit_available=True,
):
    # Flat sales and narrowing losses support recovery independently of net assets.
    periods = (
        (
            2024,
            "1Q",
            250.0 if margin_improved else 1000.0,
            10.0 if growth_match else -30.0,
            15.0 if growth_match else -32.0,
        ),
        (2024, "FY", 1200.0, 100.0 if growth_match else -100.0, 100.0 if growth_match else -110.0),
        (
            2025,
            "1Q",
            400.0 if growth_match else 250.0,
            30.0 if growth_match else -10.0,
            25.0 if growth_match else -12.0,
        ),
    )
    docs = []
    for i, (year, fiscal_period, sales, operating_profit, profit) in enumerate(periods):
        if not i and prior_standard is None:
            continue
        end = date(year + 1, 3, 31) if fiscal_period == "FY" else date(year, 6, 30)
        standard = prior_standard if not i else "JP"
        docs.append(
            JQuantsFinancialSummary(
                ticker=_TICKER,
                disclosed_at=end + timedelta(days=40),
                fiscal_period=fiscal_period,
                fiscal_year_end=date(year + 1, 3, 31),
                period_start=date(year, 4, 1),
                period_end=end,
                sales=sales,
                operating_profit=operating_profit,
                profit=profit if parent_profit_available else None,
                shares_outstanding=100.0,
                treasury_shares=treasury_shares,
                equity=500.0 if growth_match else equity,
                disclosure_number=f"native-recovery-{year}-{fiscal_period}",
                document_type=f"{fiscal_period}FinancialStatements_Consolidated_{standard}",
            )
        )
    prior_day = _AS_OF - timedelta(days=1)
    calendar = price_calendar({prior_day: True, _AS_OF: True}, as_of=_AS_OF)
    quote_day = prior_day if quote == "stale" else _AS_OF
    bars = () if quote == "none" else (PriceBar(quote_day, 10.0, None),)
    return materialize_generation(
        generate_models(
            generation_id="native-recovery-review",
            as_of=_AS_OF,
            evaluation_time=datetime(2025, 8, 31, tzinfo=UTC),
            inputs={
                "market": InputSnapshot(
                    kind="lake_release",
                    reference=_RELEASE.release_id,
                    sha256=_RELEASE.manifest_sha256,
                )
            },
            financial_release=_RELEASE,
            subjects=(_TICKER,),
            companies=(
                CompanyModelInputs(
                    ticker=_TICKER,
                    financial_documents=docs,
                    adjusted_bars=bars,
                    price_path=observe_price_path(
                        bars,
                        calendar=calendar,
                        day_states={quote_day: "priced"} if bars else {},
                    ).payload,
                    adjustment_events=(),
                    sector=sector,
                    market_context={
                        "master": {"sector_33": sector, "is_common_stock": common_stock},
                        "price": {
                            "close": bars[0].price if bars else None,
                            "price_basis": "price_adjusted_close",
                            "resolved_date": quote_day.isoformat() if bars else None,
                        },
                    },
                ),
            ),
            trading_dates=calendar.trading_dates,
            expected_price_date=_AS_OF,
            ttm_rules=DEFAULT_TTM_RULES,
            external_observations={},
            market_context=None,
            market_context_revision="native-recovery-review-fixture",
        )
    )


@pytest.mark.parametrize(
    ("quote", "treasury_shares", "parent_profit_available", "earnings_reason", "review_reason"),
    [
        ("current", 20.0, True, None, None),
        ("current", None, True, "missing_capital_basis", "missing_capital_basis"),
        ("stale", 20.0, True, "stale_price", "stale_price"),
        ("current", 20.0, False, "unavailable_annual_profit", None),
        ("stale", 20.0, False, "unavailable_annual_profit", "stale_price"),
    ],
)
@pytest.mark.parametrize(("equity", "state"), [(-50.0, "not_selected"), (None, "input_unresolved")])
def test_native_recovery_reaches_input_gap_without_inventing_a_match(
    tmp_path,
    quote,
    treasury_shares,
    parent_profit_available,
    earnings_reason,
    review_reason,
    equity,
    state,
):
    fixed = _generation(
        quote=quote,
        treasury_shares=treasury_shares,
        equity=equity,
        parent_profit_available=parent_profit_available,
    )
    earnings = fixed.result("company_financials", _TICKER).payload["earnings_price"]
    assert earnings["unavailable_reason"] == earnings_reason
    if not parent_profit_available:
        assert earnings["profit_ttm_yen"] is None
        assert earnings["earnings_yield"] is None
    row = project_discovery_row(_TICKER, models=fixed.models, metadata=fixed)
    assert row["financial_state"] == state
    assert row["price_ready"] is (quote == "current")
    assert row["matched_paths"]["growth"] == []
    assert row["matched_paths"]["financial"] == ([] if review_reason else ["operating_recovery"])
    review = review_reason is not None or state == "input_unresolved"
    assert row["screening_lane"] == ("input_review" if review else "alternative_financial_research")
    financial = [f"financial:{review_reason}"] if review_reason else []
    growth = ["growth:positive_net_assets"] if equity is None else []
    assert row["missing"] == financial + growth
    if review_reason:
        assert row["coordinates"] == []

    path = tmp_path / "runs"
    publish_generation(fixed, path=path)
    selection = evaluate_discovery_rows(fixed, tickers=(_TICKER,), rows={_TICKER: row})
    identity = discovery_publication_id(fixed.generation_id)
    assert ScreeningSelectionStore(path).publish(identity, selection)
    known_at = datetime.now(UTC)
    index = read_discovery_index(path=path, selection_id=identity, as_of=_AS_OF, known_at=known_at)
    assert index.rows == (row,)
    result = discovery_context(
        index,
        request=ResearchRequest(scope="discover_new", text="test independent recovery"),
        as_of=_AS_OF,
        known_at=known_at,
        path=path,
        db_path=None,
        question="input_gap",
        page=0,
        comparisons=None,
        minimum=None,
    )
    # This fixture has no usable technical history even when its financial inputs are complete.
    assert row["technical_state"] == "unavailable"
    assert result["discovery"]["total"] == 1
    assert result["discovery"]["rows"] == [
        {
            "ticker": _TICKER,
            "observations": row,
            "detail_args": ["--compare-ticker", _TICKER],
        }
    ]
    detail = load_generated_selection_context(
        request=ResearchRequest(
            scope="specified_stocks", text="test independent recovery", requested_tickers=(_TICKER,)
        ),
        generation_id=fixed.generation_id,
        screening_selection_id=identity,
        research_as_of=_AS_OF,
        known_at=known_at,
        runs_path=path,
        db_path=tmp_path / "absent-app",
    )
    assert detail["discovery"]["rows"] == [row]
    security = detail["model_inputs"]["securities"][_TICKER]
    assert security["models"]["company_financials"]["earnings_price"] == earnings
    if quote == "stale":
        warning = security["valuation_price_warning"]
        assert warning["observed_price_date"] == earnings["price_date"]
        assert warning["expected_price_date"] == _AS_OF.isoformat()


@pytest.mark.parametrize(
    "overrides",
    [
        {"margin_improved": False},
        {"prior_standard": "IFRS"},
        {"sector": "その他"},
        {"common_stock": False},
        {"quote": "none"},
        {"quote": "none", "parent_profit_available": False, "treasury_shares": 20.0},
        {"quote": "stale", "parent_profit_available": False},
        {
            "quote": "stale",
            "parent_profit_available": False,
            "treasury_shares": 20.0,
            "margin_improved": False,
        },
        {"growth_match": True},
    ],
)
def test_recovery_gap_does_not_expand_scope_or_override_matched_growth(overrides):
    fixed = _generation(**overrides)
    row = project_discovery_row(_TICKER, models=fixed.models, metadata=fixed)
    assert not any(reason.startswith("financial:") for reason in row["missing"])
    assert row["coordinates"] == []
    assert row["matched_paths"]["financial"] == []
    assert row["screening_lane"] == (
        "growth_research" if overrides.get("growth_match") else "no_current_hypothesis"
    )


@pytest.mark.parametrize(
    ("sector", "prior_standard", "margin_unresolved"),
    [
        ("銀行業", None, False),
        ("銀行業", "IFRS", False),
        ("情報・通信業", None, True),
        ("その他", None, True),
    ],
)
def test_inapplicable_current_margin_is_not_a_missing_growth_comparison(
    tmp_path, sector, prior_standard, margin_unresolved
):
    fixed = _generation(
        sector=sector,
        prior_standard=prior_standard,
        growth_match=True,
        treasury_shares=20.0,
        equity=500.0,
    )
    row = project_discovery_row(_TICKER, models=fixed.models, metadata=fixed)
    assert row["price_ready"]
    assert row["financial_state"] == "input_unresolved"
    assert "growth:quarter_sales_increase" in row["missing"]
    assert "growth:quarter_operating_profit_increase" in row["missing"]
    assert ("growth:quarter_operating_margin_increase" in row["missing"]) is margin_unresolved
    assert not row["matched_paths"]["growth"]
    assert "operating_recovery" not in row["matched_paths"]["financial"]

    path = tmp_path / "runs"
    publish_generation(fixed, path=path)
    identity = discovery_publication_id(fixed.generation_id)
    selection = evaluate_discovery_rows(fixed, tickers=(_TICKER,), rows={_TICKER: row})
    assert ScreeningSelectionStore(path).publish(identity, selection)
    detail = load_generated_selection_context(
        request=ResearchRequest(
            scope="specified_stocks", text="test margin applicability", requested_tickers=(_TICKER,)
        ),
        generation_id=fixed.generation_id,
        screening_selection_id=identity,
        research_as_of=_AS_OF,
        known_at=datetime.now(UTC),
        runs_path=path,
        db_path=tmp_path / "absent-app",
    )
    assert detail["discovery"]["rows"] == [row]
    assert detail["model_inputs"]["securities"][_TICKER]["models"]["company_growth"] == (
        fixed.result("company_growth", _TICKER).payload
    )
