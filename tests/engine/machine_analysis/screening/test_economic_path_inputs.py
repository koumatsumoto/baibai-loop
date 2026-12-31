"""経済経路の値・時点・比較可能性を検証する。古い説明カードを再生成しない。"""

from copy import deepcopy
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256

import pytest
from pydantic import TypeAdapter
from tests.helpers.external_assessment_observations import valuation
from tests.helpers.listed_successor_plan import listed_successor_plan
from tests.helpers.model_generation import fixture_plan, materialize_generation, publish_generation

from baibai_engine.machine_analysis.generation.assembly import CompanyModelInputs, generate_models
from baibai_engine.machine_analysis.generation.contracts import (
    GeneratedModel,
    GenerationMetadata,
    GenerationSubject,
    InputSnapshot,
)
from baibai_engine.machine_analysis.models.company_financials.earnings import (
    EarningsPrice,
    ProfitComponent,
)
from baibai_engine.machine_analysis.models.company_financials.metrics.models import TTMRules
from baibai_engine.machine_analysis.models.company_growth.models import (
    COHORT_COMPARISON_REVISION,
    Change,
    CompanyGrowth,
    InputRelease,
    Observation,
    PeriodState,
    SourceDocument,
    Value,
)
from baibai_engine.machine_analysis.models.company_growth.reading import CompanyGrowthReader
from baibai_engine.machine_analysis.models.market_context.listed_successor_plan import (
    parse_listed_successor_plan,
)
from baibai_engine.machine_analysis.observations.financials.edinet_models import (
    CASH_MARGIN_SCOPE_UNCONFIRMED,
)
from baibai_engine.machine_analysis.observations.financials.jquants_models import (
    JQuantsFinancialSummary,
)
from baibai_engine.machine_analysis.observations.prices.price_models import PriceBar
from baibai_engine.machine_analysis.screening.contracts import ScreeningSelection
from baibai_engine.machine_analysis.screening.discovery_contract import discovery_publication_id
from baibai_engine.machine_analysis.screening.discovery_index import read_discovery_index
from baibai_engine.machine_analysis.screening.policies import economic_path_inputs
from baibai_engine.machine_analysis.screening.policies.discovery import (
    evaluate_discovery_rows,
    project_discovery_row,
)
from baibai_engine.machine_analysis.screening.selection_store import ScreeningSelectionStore
from baibai_engine.primitives.json import canonical_json


def metadata(stocks=("1234",)):
    return GenerationMetadata(
        schema_version=2,
        subject_plan=fixture_plan(stocks=stocks),
        generation_id="economic-fixed",
        as_of=date(2026, 1, 5),
        evaluation_time=datetime(2026, 1, 5, 12, tzinfo=UTC),
        inputs={"market": InputSnapshot(kind="lake_release", reference="fixed", sha256="a" * 64)},
    )


def profit_component(coefficient, amount, start, end):
    return ProfitComponent(
        coefficient=coefficient,
        amount_yen=amount,
        period_start=date.fromisoformat(start),
        period_end=date.fromisoformat(end),
        disclosed_at=date(2026, 1, 5),
        disclosed_time=None,
        disclosure_number="synthetic-profit",
        document_type="FinancialStatements_Consolidated_JP",
    )


def payloads(price=100.0):
    cap = price * 100

    prior_cohort = (date(2024, 12, 31), 1, date(2024, 12, 31), date(2024, 1, 1), 4)
    current_cohort = (date(2025, 12, 31), 1, date(2025, 12, 31), date(2025, 1, 1), 4)
    operands = {
        "sales": (1000.0 / 1.2, 1000.0, 0.2),
        "operating_profit": (90.0, 100.0, 0.1),
        "operating_margin": (0.08, 0.1, None),
    }

    def observation(kind, start, *, year):
        return Observation(
            measurement=kind,
            period_start=date.fromisoformat(start),
            period_end=date(year, 12, 31),
            statement_basis="consolidated",
            accounting_standard="JP",
            period_status="available",
            metrics={
                metric: Value(
                    value=before if year == 2024 else after,
                    documents=(
                        SourceDocument(
                            disclosure_number=f"synthetic-{year}",
                            disclosed_at=date(year + 1, 1, 5),
                            disclosed_time=None,
                            document_type="FYFinancialStatements_Consolidated_JP",
                        ),
                    ),
                )
                for metric, (before, after, _) in operands.items()
            },
        )

    changes = []
    for kind, start, prior in [
        ("quarter", "2025-10-01", "2024-10-01"),
        ("annual_ttm", "2025-01-01", "2024-01-01"),
    ]:
        for metric, (before, after, rate) in operands.items():
            changes.append(
                Change(
                    measurement=kind,
                    metric=metric,
                    comparison="year_over_year",
                    target_cohort=current_cohort,
                    native_prior_cohorts=(prior_cohort,),
                    from_start=date.fromisoformat(prior),
                    from_end=date(2024, 12, 31),
                    to_start=date.fromisoformat(start),
                    to_end=date(2025, 12, 31),
                    from_value=before,
                    to_value=after,
                    difference=0.02 if metric == "operating_margin" else after - before,
                    rate=rate,
                )
            )
    return {
        "company_financials": {
            "expected_price_date": "2026-01-05",
            "earnings_price": TypeAdapter(EarningsPrice).dump_python(
                EarningsPrice(
                    as_of=date(2026, 1, 5),
                    earnings_yield=1000.0 / cap,
                    price_date=date(2026, 1, 5),
                    price_yen=price,
                    shares_ex_treasury=100.0,
                    market_cap_yen=cap,
                    profit_ttm_yen=1000.0,
                    statement_basis="consolidated",
                    accounting_standard="JP",
                    profit_components=(profit_component(1, 1000.0, "2025-01-01", "2025-12-31"),),
                    unavailable_reason=None,
                ),
                mode="json",
            ),
            "financial": {"market_cap": cap, "pbr": cap / 20000.0, "fcf_ttm": -200.0},
        },
        "company_growth": CompanyGrowth(
            ticker="1234",
            calculation_method=COHORT_COMPARISON_REVISION,
            status="available",
            requested_start=None,
            requested_end=date(2026, 1, 5),
            periods=(
                PeriodState(
                    cohort=prior_cohort,
                    fiscal_period="FY",
                    fiscal_year_end=date(2024, 12, 31),
                    period_start=date(2024, 1, 1),
                    period_end=date(2024, 12, 31),
                    observations=(
                        observation("annual_ttm", "2024-01-01", year=2024),
                        observation("quarter", "2024-10-01", year=2024),
                    ),
                ),
                PeriodState(
                    cohort=current_cohort,
                    fiscal_period="FY",
                    fiscal_year_end=date(2025, 12, 31),
                    period_start=date(2025, 1, 1),
                    period_end=date(2025, 12, 31),
                    observations=(
                        observation("annual_ttm", "2025-01-01", year=2025),
                        observation("quarter", "2025-10-01", year=2025),
                    ),
                ),
            ),
            changes=tuple(changes),
        ).model_dump(mode="json"),
        "market_context": {"master": {"sector_33": "情報・通信業", "name": "合成企業"}},
    }


def comparison_observation(data, measurement, *, prior=False):
    return next(
        item
        for item in data["company_growth"]["periods"][0 if prior else -1]["observations"]
        if item["measurement"] == measurement
    )


def models(data):
    return tuple(
        GeneratedModel(model_id=key, subject="1234", calculation_revision="v1", payload=value)
        for key, value in data.items()
    )


def project(data):
    return project_discovery_row("1234", models=models(data), metadata=metadata())


def active(row, name):
    return next((path for path in row["coordinates"] if path["path_id"] == name), None)


def test_valid_paths_use_fixed_observations_and_periods():
    result = project(payloads())
    expected = {
        "earning_power": (0.1, 0.1),
        "business_expansion": (0.1, 0.2),
        "operating_recovery": (0.001, 0.02),
        "capital_productivity": (2.0, 0.05),
    }
    observed = {
        p["path_id"]: (p["price_value"], p["business_value"]) for p in result["coordinates"]
    }
    assert observed == expected
    assert active(result, "business_expansion")["variant"] == "quarter"


def test_growth_policy_bounds_history_without_changing_coordinates_or_saved_payload(monkeypatch):
    generation = owner_generation(alternate_quarter_profit=50.0)
    growth = generation.result("company_growth", "1001").payload
    prior, fy, other, latest = growth["periods"]
    assert other["period_end"] == latest["period_end"]
    assert other["cohort"] != latest["cohort"]
    quarter_profit = next(
        item
        for item in growth["changes"]
        if item["target_cohort"] == latest["cohort"]
        and item["measurement"] == "quarter"
        and item["metric"] == "operating_profit"
    )
    duplicate = {**quarter_profit, "difference": 999.0}
    growth["changes"].append(duplicate)
    before = canonical_json(growth)

    bounded = economic_path_inputs._growth_policy_inputs(growth)
    assert bounded["periods"] == [prior, fy, latest]
    assert all(item["target_cohort"] != other["cohort"] for item in bounded["changes"])
    assert quarter_profit in bounded["changes"]
    assert bounded["changes"][-1] is duplicate
    assert all(
        bounded[key] is value for key, value in growth.items() if key not in {"periods", "changes"}
    )
    row = project_discovery_row("1001", models=generation.models, metadata=generation)
    assert active(row, "business_expansion")["variant"] == "quarter"
    assert not any(
        (p["path_id"], p["variant"]) == ("operating_recovery", "quarter")
        for p in row["coordinates"]
    )
    monkeypatch.setattr(economic_path_inputs, "_growth_policy_inputs", lambda payload: payload)
    assert project_discovery_row("1001", models=generation.models, metadata=generation) == row
    assert canonical_json(growth) == before


def test_price_change_moves_price_axes_not_business_axes():
    before, after = project(payloads()), project(payloads(price=200.0))
    for name in {path["path_id"] for path in before["coordinates"]}:
        a, b = active(before, name), active(after, name)
        assert b["price_value"] == pytest.approx(a["price_value"] / 2)
        assert b["business_value"] == pytest.approx(a["business_value"])


def test_missing_earnings_and_negative_cash_do_not_remove_growth_or_recovery():
    data = payloads()
    data["company_financials"]["earnings_price"]["earnings_yield"] = None
    data["company_financials"]["earnings_price"]["unavailable_reason"] = "unavailable_annual_profit"
    result = project(data)
    assert active(result, "earning_power") is None
    assert active(result, "capital_productivity") is None
    assert active(result, "business_expansion") is not None
    assert active(result, "operating_recovery") is not None


def test_stale_price_disables_price_coordinates_but_preserves_business_data():
    data = payloads()
    data["company_financials"]["expected_price_date"] = "2026-01-06"
    result = project(data)
    assert result["coordinates"] == []
    # The observations remain in the L2 owner, not discarded partial Discovery coordinates.
    growth = CompanyGrowthReader(data["company_growth"])
    annual = growth.observation(growth.latest_period, "annual_ttm")
    assert annual.metrics["operating_margin"].value == 0.1


@pytest.mark.parametrize(("difference", "rate"), [(-1.0, -0.1), (0.0, 0.0)])
def test_latest_nonpositive_quarter_does_not_choose_positive_annual(difference, rate):
    data = payloads()
    for change in data["company_growth"]["changes"]:
        if change["measurement"] == "quarter":
            metric = change["metric"]
            before = change["to_value"] - difference
            comparison_observation(data, "quarter", prior=True)["metrics"][metric]["value"] = before
            change.update(
                from_value=before, difference=difference, rate=rate if metric == "sales" else None
            )
    result = project(data)
    assert active(result, "business_expansion") is None
    assert active(result, "operating_recovery") is None


def test_zero_quarter_sales_comparison_does_not_use_positive_annual():
    data = payloads()
    for observation in data["company_growth"]["periods"][-1]["observations"]:
        if observation["measurement"] == "quarter":
            observation["metrics"]["sales"]["value"] = 0.0
    for change in data["company_growth"]["changes"]:
        if change["measurement"] == "quarter" and change["metric"] == "sales":
            comparison_observation(data, "quarter", prior=True)["metrics"]["sales"]["value"] = 0.0
            change.update(
                from_value=0.0, to_value=0.0, difference=0.0, rate=None, reason="nonpositive_base"
            )
    result = project(data)
    assert active(result, "business_expansion") is None
    assert active(result, "operating_recovery") is not None


def test_missing_quarter_uses_same_anchor_annual_not_old_good_quarter():
    data = payloads()
    for change in data["company_growth"]["changes"]:
        if change["measurement"] == "quarter":
            change["difference"] = None
            change["rate"] = None
    old = deepcopy(data["company_growth"]["changes"][0])
    old.update(to_end="2025-09-30", to_start="2025-07-01", rate=100.0)
    data["company_growth"]["changes"].append(old)
    result = project(data)
    assert active(result, "business_expansion")["variant"] == "annual_ttm"
    assert active(result, "business_expansion")["business_value"] == 0.2
    assert active(result, "operating_recovery")["variant"] == "annual_ttm"


def test_loss_narrowing_difference_remains_valid_with_nonpositive_base():
    data = payloads()
    for observation in data["company_growth"]["periods"][-1]["observations"]:
        observation["metrics"]["operating_profit"]["value"] = -40.0
        observation["metrics"]["operating_margin"]["value"] = -0.04
    for change in data["company_growth"]["changes"]:
        if change["metric"] != "sales":
            before, after = (
                (-50.0, -40.0) if change["metric"] == "operating_profit" else (-0.06, -0.04)
            )
            comparison_observation(data, change["measurement"], prior=True)["metrics"][
                change["metric"]
            ]["value"] = before
            change.update(from_value=before, to_value=after, reason="nonpositive_base")
    result = project(data)
    assert active(result, "earning_power") is None
    assert active(result, "operating_recovery") is not None
    assert active(result, "business_expansion") is not None


def test_financial_margin_inapplicability_is_not_recomputed_from_raw_amounts():
    data = payloads()
    data["market_context"]["master"]["sector_33"] = "銀行業"
    for observation in data["company_growth"]["periods"][-1]["observations"]:
        observation["metrics"]["operating_margin"] = {
            "value": None,
            "reason": "not_applicable_to_financial_sector",
        }
    for change in data["company_growth"]["changes"]:
        if change["metric"] == "operating_margin":
            change["difference"] = None
    result = project(data)
    assert active(result, "earning_power") is None
    assert active(result, "operating_recovery") is None
    assert active(result, "capital_productivity") is not None


@pytest.mark.parametrize("sector", [None, "0", "", "その他"])
def test_unknown_sector_is_not_an_industry_peer_group(sector):
    data = payloads()
    data["market_context"]["master"]["sector_33"] = sector
    result = project(data)
    assert result["sector"] is None
    assert result["coordinates"] == []
    assert data["company_financials"]["earnings_price"]["earnings_yield"] == 0.1
    # 業種比較を作らない場合、単独の成長・価格の観測に業績構成の完全性を要求しない。
    del data["company_financials"]["earnings_price"]["profit_components"]
    assert project(data) == result


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("price_yen", 0.0),
        ("price_yen", -1.0),
        ("price_yen", None),
        ("shares_ex_treasury", 0.0),
        ("shares_ex_treasury", -1.0),
        ("shares_ex_treasury", None),
        ("market_cap_yen", 0.0),
        ("market_cap_yen", -1.0),
        ("market_cap_yen", None),
        ("price_date", None),
    ],
)
def test_price_gate_requires_all_positive_price_inputs_on_expected_date(field, value):
    data = payloads()
    data["company_financials"]["earnings_price"][field] = value
    result = project(data)
    assert result["coordinates"] == []
    growth = CompanyGrowthReader(data["company_growth"])
    annual = growth.observation(growth.latest_period, "annual_ttm")
    assert annual.metrics["operating_margin"].value == 0.1


def test_income_uses_actual_composite_ttm_interval_not_earliest_component_start():
    data = payloads()
    data["company_financials"]["earnings_price"]["profit_components"] = TypeAdapter(
        tuple[ProfitComponent, ...]
    ).dump_python(
        (
            profit_component(1, 500.0, "2025-04-01", "2025-09-30"),
            profit_component(1, 900.0, "2024-04-01", "2025-03-31"),
            profit_component(-1, 400.0, "2024-04-01", "2024-09-30"),
        ),
        mode="json",
    )
    data["company_growth"]["periods"][-1]["period_end"] = "2025-09-30"
    annual = data["company_growth"]["periods"][-1]["observations"][0]
    annual.update(period_start="2024-10-01", period_end="2025-09-30")
    data["company_growth"]["periods"][-1]["observations"][1].update(
        period_start="2025-07-01",
        period_end="2025-09-30",
    )
    income = active(project(data), "earning_power")
    assert (income["price_value"], income["business_value"]) == (0.1, 0.1)
    annual["period_start"] = "2024-04-01"
    result = project(data)
    assert active(result, "earning_power") is None
    assert data["company_financials"]["earnings_price"]["earnings_yield"] == 0.1


@pytest.mark.parametrize(
    ("field", "profit_basis", "growth_basis"),
    [
        ("statement_basis", None, "unknown"),
        ("statement_basis", "unknown", "unknown"),
        ("statement_basis", "nonconsolidated", "consolidated"),
        ("accounting_standard", "IFRS", "JP"),
        ("accounting_standard", None, None),
    ],
)
def test_income_requires_known_matching_financial_bases(field, profit_basis, growth_basis):
    data = payloads()
    data["company_financials"]["earnings_price"][field] = profit_basis
    data["company_growth"]["periods"][-1]["observations"][0][field] = growth_basis
    result = project(data)
    assert active(result, "earning_power") is None
    assert active(result, "business_expansion") is not None
    assert active(result, "capital_productivity") is not None


def test_each_comparison_publishes_only_its_selected_variant_in_saved_order():
    result = project(payloads())
    assert [(p["path_id"], p["variant"]) for p in result["coordinates"]] == [
        ("earning_power", "annual_ttm"),
        ("business_expansion", "quarter"),
        ("operating_recovery", "quarter"),
        ("capital_productivity", "reported_profit_latest_book"),
    ]
    expansion = active(result, "business_expansion")
    assert expansion["price_group"] == "情報・通信業:annual_ttm_sales_price"
    assert expansion["business_group"] == "情報・通信業:quarter:sales_growth"


def test_current_selection_id_and_digest_preserve_published_rows():
    meta = metadata(("1234", "9999"))
    row = project(payloads())
    selection = evaluate_discovery_rows(meta, tickers=("1234", "9999"), rows={"1234": row})
    assert (
        discovery_publication_id(meta.generation_id)
        == "selection-economic-fixed-opportunity-discovery-v6"
    )
    payload = TypeAdapter(ScreeningSelection).dump_python(selection, mode="json")
    assert payload["result"]["policy"] == {"method": "opportunity-discovery-v6"}
    assert (
        sha256(canonical_json(payload).encode()).hexdigest()
        == "9ce244052cf5f891524e4e30429f43eed6edeac7132c8a45fda6cbee99c40300"
    )
    # 後継予定の原本なしなら旧v4との違いは方法の版だけ。
    previous_shape = deepcopy(payload)
    previous_shape["result"]["policy"]["method"] = "opportunity-discovery-v4"
    assert (
        sha256(canonical_json(previous_shape).encode()).hexdigest()
        == "92ee305321bf36cccdea7f97a86601ffcff8f62a906244491d7b67ea4174ed0f"
    )


def test_newest_anchor_does_not_search_older_complete_observations():
    data = payloads()
    data["company_growth"]["periods"].append(
        PeriodState(
            fiscal_period="1Q",
            fiscal_year_end=date(2026, 12, 31),
            period_start=date(2026, 1, 1),
            period_end=date(2026, 3, 31),
            observations=(),
        ).model_dump(mode="json")
    )
    result = project(data)
    assert active(result, "earning_power") is None
    assert active(result, "business_expansion") is None
    assert active(result, "operating_recovery") is None
    assert active(result, "capital_productivity") is not None


def test_recovery_requires_both_changes_from_same_comparison_interval():
    data = payloads()
    for change in data["company_growth"]["changes"]:
        if change["metric"] == "operating_margin":
            change["from_start"] = "2024-07-01"
    result = project(data)
    assert active(result, "operating_recovery") is None
    assert active(result, "business_expansion") is not None


def test_negative_reported_profit_does_not_create_a_capital_productivity_coordinate():
    data = payloads()
    data["company_financials"]["earnings_price"]["earnings_yield"] = -0.1
    data["company_financials"]["earnings_price"]["profit_components"][0]["amount_yen"] = -1000.0
    result = project(data)
    assert active(result, "earning_power") is None
    assert active(result, "capital_productivity") is None
    assert data["company_financials"]["earnings_price"]["earnings_yield"] == -0.1
    assert active(result, "business_expansion") is not None


def test_overflowing_derived_coordinates_are_missing_not_nonfinite():
    data = payloads()
    earnings = data["company_financials"]["earnings_price"]
    earnings.update(
        price_yen=1e-308, shares_ex_treasury=1.0, market_cap_yen=1e-308, earnings_yield=1e308
    )
    data["company_financials"]["financial"].update(market_cap=1e-308, pbr=1e308)
    for observation in data["company_growth"]["periods"][-1]["observations"]:
        observation["metrics"]["sales"]["value"] = 1e308
        observation["metrics"]["operating_profit"]["value"] = 1e308
    for change in data["company_growth"]["changes"]:
        if change["metric"] == "sales":
            change.update(to_value=1e308, difference=1e308)
        if change["metric"] == "operating_profit":
            change.update(to_value=1e308, difference=1e308)
    result = project(data)
    assert active(result, "business_expansion") is None
    assert active(result, "operating_recovery") is None
    assert active(result, "capital_productivity") is None
    # The surviving row remains valid for publication.
    evaluate_discovery_rows(metadata(), tickers=("1234",), rows={"1234": result})


def test_new_or_unbuilt_models_do_not_cast_votes_or_create_coordinates():
    data = payloads()
    before = project(data)
    data["new_company_model"] = {"discovery": "detail_only", "score": 100.0}
    planned = metadata().model_copy(
        update={
            "schema_version": 2,
            "subject_plan": {
                "1234": GenerationSubject(
                    scope="stock",
                    model_ids=(*data, "not_generated_model"),
                )
            },
        }
    )
    after = project_discovery_row("1234", models=models(data), metadata=planned)
    assert after["coordinates"] == before["coordinates"]


@pytest.mark.parametrize("missing_shares", [False, True])
def test_foreign_provider_or_later_forecast_does_not_change_yen_coordinates(missing_shares):
    data = payloads()
    if missing_shares:
        data["company_financials"]["earnings_price"].update(
            shares_ex_treasury=None, market_cap_yen=None
        )
    before = project(data)
    later = metadata().evaluation_time + timedelta(microseconds=1)
    foreign = valuation(later, currency="USD", consensus_target=999999.0)
    data["external_assessment"] = {
        "model_valuations": [
            {
                "inputs": {"latest": foreign.model_dump(mode="json"), "previous": None},
                "comparisons": [{"metric": "consensus_target", "state": "first_observation"}],
            }
        ]
    }
    data["company_financials"].update(
        provider_capital_observation={
            "currency": "USD",
            "price_date": "2026-05-08",
            "close_yen": 1e8,
            "market_cap_million_yen": 1e8,
        },
        holder_capital_evidence={"observations": [{"total_stocks": 2500000}]},
    )
    data["company_financials"]["financial"].update(
        forecast_eps_yen=999999.0, forecast_profit_yen=1e12
    )
    source = canonical_json(data)
    after = project(data)
    assert after["coordinates"] == before["coordinates"]
    assert canonical_json(data) == source
    if missing_shares:
        assert after["coordinates"] == []


def test_capital_proxy_uses_pbr_not_unselected_equity_or_edinet_scope():
    data = payloads()
    data["company_financials"]["financial"].update(
        same_state_equity_yen=999999.0, consolidation_basis="standalone"
    )
    capital = active(project(data), "capital_productivity")
    assert capital["business_value"] == pytest.approx(0.05)
    data["company_financials"]["financial"]["market_cap"] = 999.0
    assert active(project(data), "capital_productivity") is None


def test_identical_growth_date_matches_collapse_without_duplicate_votes():
    data = payloads()
    before = project(data)
    data["company_growth"]["changes"] += deepcopy(data["company_growth"]["changes"])
    assert project(data)["coordinates"] == before["coordinates"]


def test_conflicting_growth_date_matches_only_make_that_metric_unavailable():
    data = payloads()
    duplicate = deepcopy(data["company_growth"]["changes"][1])
    duplicate["difference"] = 999.0
    data["company_growth"]["changes"].append(duplicate)
    result = project(data)
    assert active(result, "operating_recovery")["variant"] == "annual_ttm"
    assert active(result, "business_expansion") is not None
    assert active(result, "earning_power") is not None


def test_different_saved_comparison_shapes_remain_ambiguous_even_when_typed_values_match():
    data = payloads()
    duplicate = deepcopy(data["company_growth"]["changes"][1])
    duplicate.pop("margin_points")
    data["company_growth"]["changes"].append(duplicate)
    result = project(data)
    assert active(result, "operating_recovery")["variant"] == "annual_ttm"
    assert active(result, "business_expansion") is not None


def test_missing_comparison_field_does_not_create_a_match_from_the_owner_default():
    data = payloads()
    before = project(data)
    duplicate = deepcopy(data["company_growth"]["changes"][1])
    duplicate.pop("comparison")
    data["company_growth"]["changes"].append(duplicate)
    after = project(data)
    assert after == before
    data["company_growth"]["changes"][1].pop("comparison")
    result = project(data)
    assert active(result, "operating_recovery")["variant"] == "annual_ttm"
    assert active(result, "business_expansion")["variant"] == "quarter"


@pytest.mark.parametrize("metric", ["operating_profit", "operating_margin"])
@pytest.mark.parametrize("bad_value", [-1.0, 0.0])
def test_bad_quarter_with_missing_companion_cannot_escape_to_annual(metric, bad_value):
    data = payloads()
    for change in data["company_growth"]["changes"]:
        if change["measurement"] == "quarter" and change["metric"] != "sales":
            change["difference"] = bad_value if change["metric"] == metric else None
            if change["metric"] == metric:
                before = change["to_value"] - bad_value
                comparison_observation(data, "quarter", prior=True)["metrics"][metric]["value"] = (
                    before
                )
                change["from_value"] = before
    result = project(data)
    assert active(result, "operating_recovery") is None


def test_positive_quarter_with_missing_companion_uses_only_available_annual_comparison():
    data = payloads()
    for change in data["company_growth"]["changes"]:
        if change["measurement"] == "quarter" and change["metric"] == "operating_margin":
            change["difference"] = None
    result = project(data)
    assert active(result, "operating_recovery")["variant"] == "annual_ttm"
    assert active(result, "operating_recovery")["business_value"] == 0.02


def owner_generation(
    *,
    alternate_quarter_profit=None,
    alternate_prior_quarter_profit=None,
    prior_fiscal_year_unrecorded=False,
    reverse_documents=False,
):
    as_of = date(2026, 8, 31)
    release = InputRelease(release_id="owner-economic-fixture", manifest_sha256="b" * 64)

    def document(*, year, fiscal_period, end, sales, op, profit, disclosed):
        return JQuantsFinancialSummary(
            ticker="1001",
            disclosed_at=disclosed,
            fiscal_period=fiscal_period,
            fiscal_year_end=date(year + 1, 3, 31),
            period_start=date(year, 4, 1),
            period_end=end,
            sales=sales,
            operating_profit=op,
            profit=profit,
            shares_outstanding=100.0,
            treasury_shares=20.0,
            bps=10.0,
            disclosure_number=f"owner-{year}-{fiscal_period}",
            document_type=f"{fiscal_period}FinancialStatements_Consolidated_JP",
        )

    documents = [
        document(
            year=2025,
            fiscal_period="1Q",
            end=date(2025, 6, 30),
            sales=250.0,
            op=10.0,
            profit=15.0,
            disclosed=date(2025, 8, 10),
        ),
        document(
            year=2025,
            fiscal_period="FY",
            end=date(2026, 3, 31),
            sales=1200.0,
            op=100.0,
            profit=100.0,
            disclosed=date(2026, 5, 15),
        ),
        document(
            year=2026,
            fiscal_period="1Q",
            end=date(2026, 6, 30),
            sales=400.0,
            op=30.0,
            profit=25.0,
            disclosed=date(2026, 8, 10),
        ),
    ]
    if alternate_quarter_profit is not None:
        documents.append(
            replace(
                documents[-1],
                fiscal_year_end=date(2027, 6, 30),
                operating_profit=alternate_quarter_profit,
                disclosure_number="owner-fy-end-change",
            )
        )
    if alternate_prior_quarter_profit is not None:
        documents.append(
            replace(
                documents[0],
                fiscal_year_end=date(2026, 6, 30),
                operating_profit=alternate_prior_quarter_profit,
                disclosure_number="owner-prior-fy-end-change",
            )
        )
    if prior_fiscal_year_unrecorded:
        documents[0] = replace(documents[0], fiscal_year_end=None)
    if reverse_documents:
        documents.reverse()
    stream = generate_models(
        generation_id="owner-economic-generation",
        as_of=as_of,
        evaluation_time=datetime(2026, 9, 1, tzinfo=UTC),
        inputs={
            "market": InputSnapshot(
                kind="lake_release", reference=release.release_id, sha256=release.manifest_sha256
            )
        },
        financial_release=release,
        subjects=("1001",),
        companies=(
            CompanyModelInputs(
                ticker="1001",
                financial_documents=documents,
                adjusted_bars=(PriceBar(as_of, 10.0, None),),
                adjustment_events=(),
                sector="情報・通信業",
                market_context={"master": {"sector_33": "情報・通信業", "name": "owner fixture"}},
            ),
        ),
        trading_dates=tuple(as_of - timedelta(days=252 - i) for i in range(253)),
        expected_price_date=as_of,
        ttm_rules=TTMRules(
            full_year_min_days=330,
            full_year_max_days=370,
            period_length_tolerance_ratio=0.1,
            period_end_tolerance_days=45,
        ),
        external_observations={},
        market_context=None,
        market_context_revision="owner-fixture-v1",
    )
    return materialize_generation(stream)


def test_owner_fy_and_cumulative_quarter_reach_economic_coordinates(monkeypatch):
    generation = owner_generation()
    comparisons_for = CompanyGrowthReader.comparisons_for
    quarter_scans = 0

    def counted(reader, observations):
        nonlocal quarter_scans
        quarter_scans += sum(item.measurement == "quarter" for item in observations)
        return comparisons_for(reader, observations)

    monkeypatch.setattr(CompanyGrowthReader, "comparisons_for", counted)
    row = project_discovery_row("1001", models=generation.models, metadata=generation)
    assert quarter_scans == 1
    paths = {item["path_id"]: item for item in row["coordinates"]}
    assert set(paths) >= {"earning_power", "business_expansion", "operating_recovery"}
    income = paths["earning_power"]
    assert income["price_value"] == pytest.approx(110.0 / 800.0)
    assert income["business_value"] == pytest.approx(120.0 / 1350.0)
    expansion = paths["business_expansion"]
    assert expansion["variant"] == "quarter"
    assert expansion["price_value"] == pytest.approx(1350.0 / 800.0)
    assert expansion["business_value"] == pytest.approx(0.6)
    recovery = paths["operating_recovery"]
    assert recovery["price_value"] == pytest.approx(20.0 / 800.0)
    assert recovery["business_value"] == pytest.approx(30.0 / 400.0 - 10.0 / 250.0)


def test_published_annual_coordinate_keeps_the_selected_fiscal_year(tmp_path):
    generation = owner_generation(alternate_prior_quarter_profit=50.0)
    financial = generation.result("company_financials", "1001").payload["financial"]
    assert financial["operating_profit_ttm"] == 120.0
    row = project_discovery_row("1001", models=generation.models, metadata=generation)
    control = owner_generation()
    control_row = project_discovery_row("1001", models=control.models, metadata=control)
    comparison = active(row, "earning_power")
    assert comparison is not None
    assert comparison == active(control_row, "earning_power")
    assert active(row, "operating_recovery") is None  # 独立した四半期比較の曖昧さは残す。

    path = tmp_path / "runs"
    publish_generation(generation, path=path)
    identity = discovery_publication_id(generation.generation_id)
    selection = evaluate_discovery_rows(generation, tickers=("1001",), rows={"1001": row})
    store = ScreeningSelectionStore(path)
    assert store.publish(identity, selection)
    assert read_discovery_index(path=path, selection_id=identity).rows == (row,)
    assert not store.publish(identity, selection)


def test_unrecorded_fiscal_year_cannot_supply_a_published_coordinate_when_its_period_conflicts(
    tmp_path,
):
    kwargs = dict(prior_fiscal_year_unrecorded=True, alternate_prior_quarter_profit=50.0)
    generation = owner_generation(**kwargs)
    assert generation == owner_generation(**kwargs, reverse_documents=True)
    path = tmp_path / "runs"
    publish_generation(generation, path=path)

    row = project_discovery_row("1001", models=generation.models, metadata=generation)
    identity = discovery_publication_id(generation.generation_id)
    selection = evaluate_discovery_rows(generation, tickers=("1001",), rows={"1001": row})
    assert ScreeningSelectionStore(path).publish(identity, selection)
    saved = read_discovery_index(path=path, selection_id=identity).rows[0]
    assert saved == row
    assert active(saved, "earning_power") is None

    control = owner_generation(prior_fiscal_year_unrecorded=True)
    assert (
        active(
            project_discovery_row("1001", models=control.models, metadata=control), "earning_power"
        )
        is not None
    )


def test_native_fiscal_year_end_tie_reads_only_the_owner_last_anchor_comparison():
    generation = owner_generation(alternate_quarter_profit=50.0)
    growth = generation.result("company_growth", "1001").payload
    assert growth["periods"][-1]["fiscal_year_end"] == "2027-06-30"
    row = project_discovery_row("1001", models=generation.models, metadata=generation)
    recovery = active(row, "operating_recovery")
    assert recovery["variant"] == "quarter"
    assert recovery["price_value"] == pytest.approx(40.0 / 800.0)
    assert recovery["business_value"] == pytest.approx(50.0 / 400.0 - 10.0 / 250.0)
    assert active(row, "business_expansion")["business_value"] == pytest.approx(0.6)
    fixed_quarter = next(
        x for x in growth["periods"][-1]["observations"] if x["measurement"] == "quarter"
    )
    assert fixed_quarter["metrics"]["operating_profit"]["value"] == 50.0


@pytest.mark.parametrize("alternate_prior_profit", [10.0, 50.0])
def test_distinct_prior_native_period_tie_cannot_invent_growth_even_at_same_values(
    alternate_prior_profit,
):
    generation = owner_generation(alternate_prior_quarter_profit=alternate_prior_profit)
    reversed_generation = owner_generation(
        alternate_prior_quarter_profit=alternate_prior_profit, reverse_documents=True
    )
    growth_model = generation.result("company_growth", "1001")
    assert growth_model == reversed_generation.result("company_growth", "1001")
    assert growth_model.calculation_revision == "company_growth_retrospective_v26"
    growth = growth_model.payload
    before = canonical_json(growth)
    priors = [state for state in growth["periods"] if state["period_end"] == "2025-06-30"]
    assert [state["fiscal_year_end"] for state in priors] == ["2026-03-31", "2026-06-30"]
    quarters = [
        next(item for item in state["observations"] if item["measurement"] == "quarter")
        for state in priors
    ]
    assert [item["metrics"]["operating_profit"]["value"] for item in quarters] == [
        10.0,
        alternate_prior_profit,
    ]
    assert [
        item["metrics"]["operating_profit"]["documents"][0]["disclosure_number"]
        for item in quarters
    ] == ["owner-2025-1Q", "owner-prior-fy-end-change"]
    row = project_discovery_row("1001", models=generation.models, metadata=generation)
    reversed_row = project_discovery_row(
        "1001", models=reversed_generation.models, metadata=reversed_generation
    )
    assert row == reversed_row
    # Even equal figures do not establish which accounting period owned the prior.
    assert active(row, "business_expansion") is None
    assert active(row, "operating_recovery") is None
    assert canonical_json(growth) == before


def test_nonpublic_event_is_separate_research_without_changing_observations():
    data = payloads()
    before = project(data)
    event = {
        "flag": "監理銘柄（確認中）",
        "reason_kind": "nonpublic_related",
        "observed_on": "2026-01-05",
        "observed_at": "2026-01-05T10:00:00+00:00",
        "designated_on": "2025-12-30",
        "list_bundle_id": "source-list",
        "list_resource_name": "整理銘柄",
        "reason_bundle_id": "source-reason",
        "reason_resource_name": "reason:1234",
    }
    data["market_context"]["nonpublic_event"] = event
    current = project(data)
    assert current == {
        **before,
        "screening_lane": "conditional_event_research",
        "nonpublic_event": event,
    }
    assert current["coordinates"] == before["coordinates"]
    selection = evaluate_discovery_rows(metadata(), tickers=("1234",), rows={"1234": current})
    codec = TypeAdapter(ScreeningSelection)
    assert codec.validate_python(codec.dump_python(selection, mode="json")) == selection
    assert selection.universe_tickers == ("1234",)
    # Generic supervisory designation, unresolved/nonpositive reason and future evidence
    # do not exclude an otherwise ordinary discovery candidate.
    for changed in (
        {"flag": "監理銘柄（審査中）"},
        {"reason_kind": "other"},
        {"reason_kind": "unknown"},
        {"reason_bundle_id": None},
        {"observed_at": "2026-01-05T13:00:00+00:00"},
    ):
        data["market_context"]["nonpublic_event"] = {**event, **changed}
        assert project(data) == before


def test_listing_exit_designation_is_distinct_and_keeps_all_stock_observations():
    data = payloads()
    before = project(data)
    assertion = {
        "flag": "整理銘柄",
        "observed_on": "2026-01-05",
        "observed_at": "2026-01-05T10:00:00+00:00",
    }
    data["market_context"]["listing_exit_designation"] = assertion
    new = project(data)
    assert new == {
        **before,
        "screening_lane": "conditional_event_research",
        "listing_exit_designation": assertion,
    }
    selection = evaluate_discovery_rows(metadata(), tickers=("1234",), rows={"1234": new})
    codec = TypeAdapter(ScreeningSelection)
    assert codec.validate_python(codec.dump_python(selection, mode="json")) == selection
    assert selection.universe_tickers == ("1234",)
    assert "nonpublic_event" not in new
    successor = listed_successor_plan("1234")
    data["market_context"]["listed_successor_plan"] = successor
    assert project(data) == {**new, "listed_successor_plan": successor}
    # A planned transfer, by itself, keeps ordinary routes as before.
    del data["market_context"]["listing_exit_designation"]
    assert project(data) == {**before, "listed_successor_plan": successor}
    del data["market_context"]["listed_successor_plan"]
    for altered in (
        {"flag": "監理銘柄（確認中）"},
        {"flag": "上場廃止警告"},
        {"observed_on": "2026-01-06"},
        {"observed_at": "2026-01-05T13:00:00+00:00"},
        {"observed_at": "2026-01-05T10:00:00"},
        {"delisted_on": "2026-01-09"},
        {"amount_yen": 1200},
    ):
        data["market_context"]["listing_exit_designation"] = {**assertion, **altered}
        assert project(data) == before


def _reported_cash_payload():
    data = payloads()
    data["market_context"]["master"].update({"snapshot_date": "2026-01-05", "ticker": "1234"})
    financial = data["company_financials"]["financial"]
    financial.update(
        {
            "fcf_yield": 0.08,
            "ttm_quality_fcf_yield": "exact",
            "consolidation_basis": "consolidated",
            "edinet_source_doc_id": "synthetic-annual-cash",
            "edinet_source_submit_datetime": "2026-01-05 09:00",
            "edinet_source_period_start": "2025-01-01",
            "edinet_source_period_end": "2025-12-31",
            "edinet_reported_flows": {
                "period_kind": "annual",
                "amount_unit": "JPY",
                "filing_fiscal_period": {"start": "2025-01-01", "end": "2025-12-31"},
                "measurement_period": {"start": None, "end": None},
                "consolidation_basis": "consolidated",
                "source_doc_id": "synthetic-annual-cash",
                "annual_quality": {
                    "free_cash_flow": "exact",
                    "operating_cash_flow": "exact",
                    "sales": "exact",
                },
                "amounts": {
                    "operating_cash_flow": 1000,
                    "capex": 200,
                    "free_cash_flow": 800,
                    "sales": 4000,
                },
            },
        }
    )
    return data


def test_reported_cash_generation_keeps_existing_paths_and_is_separate_from_profit():
    original = project(payloads())
    data = _reported_cash_payload()
    projected = project(data)
    coordinate = active(projected, "reported_cash_generation")
    assert coordinate == {
        "path_id": "reported_cash_generation",
        "variant": "reported_annual_consolidated",
        "price_value": 0.08,
        "business_value": 0.2,
        "price_group": "market:reported_annual_fcf:consolidated",
        "business_group": "情報・通信業:reported_annual_fcf_margin:consolidated",
    }
    assert projected["coordinates"][:-1] == original["coordinates"]
    assert set(projected["matched_paths"]["financial"]) == {
        *original["matched_paths"]["financial"],
        "reported_cash_generation",
    }
    # 正の利益や成長、借入の完全な額を独立経路の条件にしない。
    data.pop("company_growth")
    data["company_financials"]["earnings_price"].update(
        {
            "earnings_yield": None,
            "profit_ttm_yen": None,
            "profit_components": [],
            "unavailable_reason": "unavailable_annual_profit",
        }
    )
    data["company_financials"]["financial"]["debt"] = None
    result = project(data)
    assert result["matched_paths"]["financial"] == ["reported_cash_generation"]
    assert result["coordinates"] == [coordinate]


def _missing_annual_sales(data):
    financial = data["company_financials"]["financial"]
    flows = financial["edinet_reported_flows"]
    flows["amounts"]["sales"] = None
    flows["annual_quality"]["sales"] = "unavailable"
    financial["edinet_failure_reasons"] = "metric_unavailable:sales"
    return financial


@pytest.mark.parametrize("cash_only", [False, True])
def test_missing_reported_annual_sales_keeps_exact_cash_price_without_margin(cash_only):
    data = _reported_cash_payload()
    if cash_only:
        data.pop("company_growth")
        data["company_financials"]["earnings_price"].update(
            earnings_yield=None,
            profit_ttm_yen=None,
            profit_components=[],
            unavailable_reason="unavailable_annual_profit",
        )
    before = project(data)
    _missing_annual_sales(data)
    after = project(data)
    old_cash = active(before, "reported_cash_generation")
    cash = {
        **old_cash,
        "business_value": None,
        "business_value_reason": "reported_annual_sales_unavailable",
    }
    assert after == {
        **before,
        "coordinates": [cash if item == old_cash else item for item in before["coordinates"]],
    }
    meta = metadata()
    selection = evaluate_discovery_rows(meta, tickers=("1234",), rows={"1234": after})
    codec = TypeAdapter(ScreeningSelection)
    assert codec.validate_python(codec.dump_python(selection, mode="json")) == selection


@pytest.mark.parametrize(
    ("change", "value"),
    [
        ("sales_omitted", None),
        ("sales", 0),
        ("sales", -1),
        ("sales", 4000),
        ("sales_quality", "exact"),
        ("reason", None),
        ("reason", "entity_scale_mismatch,metric_unavailable:sales"),
        ("source_doc_id", "other"),
        ("consolidation", "non_consolidated"),
        ("market_cap", 12500),
    ],
)
def test_cash_price_only_requires_explicit_missing_sales_and_retains_source_gates(change, value):
    data = _reported_cash_payload()
    financial = _missing_annual_sales(data)
    flows = financial["edinet_reported_flows"]
    if change == "sales_omitted":
        del flows["amounts"]["sales"]
    elif change == "sales":
        flows["amounts"]["sales"] = value
    elif change == "sales_quality":
        flows["annual_quality"]["sales"] = value
    elif change == "reason":
        financial["edinet_failure_reasons"] = value
    elif change == "source_doc_id":
        flows["source_doc_id"] = value
    elif change == "consolidation":
        flows["consolidation_basis"] = value
    elif change == "market_cap":
        financial["market_cap"] = value
    result = project(data)
    assert active(result, "reported_cash_generation") is None


def test_cash_price_only_does_not_add_an_independent_price_review_without_exact_price():
    data = _reported_cash_price_gap_payload()
    _missing_annual_sales(data)
    result = project(data)
    assert result["coordinates"] == []
    assert result["screening_lane"] == "no_current_hypothesis"
    assert not any(reason.startswith("financial:") for reason in result["missing"])


@pytest.mark.parametrize("cash_only", [False, True])
def test_discontinued_operations_cash_margin_is_unavailable_without_losing_price(cash_only):
    data = _reported_cash_payload()
    financial = data["company_financials"]["financial"]
    earnings = data["company_financials"]["earnings_price"]
    # Reported consolidated S100ZP7S amounts, with synthetic price basis and dates.
    cap = 1_000_000_000_000
    financial["market_cap"] = cap
    financial["fcf_yield"] = 52_721_000_000 / cap
    earnings.update(
        shares_ex_treasury=cap / earnings["price_yen"],
        market_cap_yen=cap,
        earnings_yield=1000.0 / cap,
    )
    financial["edinet_reported_flows"]["amounts"] = {
        "sales": 515_334_000_000,
        "operating_cash_flow": 87_474_000_000,
        "capex": 34_753_000_000,
        "free_cash_flow": 52_721_000_000,
    }
    if cash_only:
        data.pop("company_growth")
        earnings.update(
            earnings_yield=None,
            profit_ttm_yen=None,
            profit_components=[],
            unavailable_reason="unavailable_annual_profit",
        )

    before = project(data)
    old_cash = active(before, "reported_cash_generation")
    assert old_cash["business_value"] == pytest.approx(52_721 / 515_334)
    assert old_cash["price_value"] == pytest.approx(52_721_000_000 / cap)
    financial["edinet_failure_reasons"] = CASH_MARGIN_SCOPE_UNCONFIRMED
    after = project(data)
    new_cash = {
        **old_cash,
        "business_value": None,
        "business_value_reason": CASH_MARGIN_SCOPE_UNCONFIRMED,
    }
    assert after == {
        **before,
        "coordinates": [new_cash if item == old_cash else item for item in before["coordinates"]],
    }
    assert "reported_cash_generation" in after["matched_paths"]["financial"]
    meta = metadata()
    old_selection = evaluate_discovery_rows(meta, tickers=("1234",), rows={"1234": before})
    new_selection = evaluate_discovery_rows(meta, tickers=("1234",), rows={"1234": after})
    assert new_selection.result.summary == old_selection.result.summary
    assert new_selection.price_inputs == old_selection.price_inputs
    codec = TypeAdapter(ScreeningSelection)
    assert codec.validate_python(codec.dump_python(new_selection, mode="json")) == new_selection


@pytest.mark.parametrize("stamp", ["2026-01-05 21:00", "2026-01-05T12:00:00Z"])
def test_reported_cash_generation_accepts_same_instant_as_the_generation_cutoff(stamp):
    data = _reported_cash_payload()
    data["company_financials"]["financial"]["edinet_source_submit_datetime"] = stamp
    assert active(project(data), "reported_cash_generation") is not None


def test_reported_cash_generation_separates_standalone_group():
    data = _reported_cash_payload()
    financial = data["company_financials"]["financial"]
    financial["consolidation_basis"] = "non_consolidated"
    financial["edinet_reported_flows"]["consolidation_basis"] = "non_consolidated"
    coordinate = active(project(data), "reported_cash_generation")
    assert coordinate["variant"] == "reported_annual_non_consolidated"
    assert coordinate["price_group"] == "market:reported_annual_fcf:non_consolidated"
    assert coordinate["business_group"].endswith(":non_consolidated")


@pytest.mark.parametrize(
    ("section", "field", "value"),
    [
        ("master", "snapshot_date", "2026-01-06"),
        ("master", "sector_33", "銀行業"),
        ("master", "sector_33", "証券・商品先物取引業"),
        ("master", "sector_33", "その他"),
        ("master", "ticker", "9876"),
        ("financial", "ttm_quality_fcf_yield", "approximated"),
        ("financial", "edinet_source_doc_id", "another-doc"),
        ("financial", "edinet_source_submit_datetime", "2026-01-06 09:00"),
        ("financial", "edinet_source_submit_datetime", "2026-01-05 21:01"),
        ("financial", "edinet_source_submit_datetime", "2026-01-05T12:01:00Z"),
        ("financial", "edinet_source_period_start", "2025-04-01"),
        ("financial", "edinet_failure_reasons", "entity_scale_mismatch"),
        ("financial", "fcf_yield", 0.07),
        ("financial", "consolidation_basis", "non_consolidated"),
        ("flows", "period_kind", "interim"),
        ("flows", "amount_unit", "USD"),
        ("amounts", "capex", None),
        ("amounts", "capex", 300),
        ("amounts", "sales", 0),
        ("amounts", "free_cash_flow", 0),
        ("quality", "free_cash_flow", "approximated"),
        ("quality", "sales", "unavailable"),
    ],
)
def test_reported_cash_generation_unavailable_does_not_erase_other_paths(section, field, value):
    data = _reported_cash_payload()
    financial = data["company_financials"]["financial"]
    flows = financial["edinet_reported_flows"]
    sections = {
        "master": data["market_context"]["master"],
        "financial": financial,
        "flows": flows,
        "amounts": flows["amounts"],
        "quality": flows["annual_quality"],
    }
    sections[section][field] = value
    result = project(data)
    assert active(result, "reported_cash_generation") is None
    # 既存の経路を金融業/未分類等の従来の意味で評価し、cashの不足だけで消さない。
    if section != "master":
        assert active(result, "earning_power") is not None


def _reported_cash_price_gap_payload(*, reason="missing_capital_basis"):
    data = _reported_cash_payload()
    data.pop("company_growth")
    data["market_context"]["master"]["is_common_stock"] = True
    financial = data["company_financials"]["financial"]
    earnings = data["company_financials"]["earnings_price"]
    earnings.update(
        earnings_yield=None,
        profit_ttm_yen=None,
        profit_components=[],
        unavailable_reason=reason,
    )
    financial.update(fcf_yield=None, ttm_quality_fcf_yield="unavailable")
    if reason in {"stale_price", "unavailable_annual_profit"}:
        earnings["price_date"] = "2026-01-04"
    else:
        earnings.update(shares_ex_treasury=None, market_cap_yen=None)
        financial["market_cap"] = None
    return data


@pytest.mark.parametrize(
    ("reason", "review"),
    [
        ("missing_capital_basis", "missing_capital_basis"),
        (
            "indeterminate_treasury_after_later_issued_observation",
            "indeterminate_treasury_after_later_issued_observation",
        ),
        (
            "indeterminate_treasury_after_capital_action",
            "indeterminate_treasury_after_capital_action",
        ),
        ("stale_price", "stale_price"),
        ("unavailable_annual_profit", "stale_price"),
    ],
)
def test_reported_cash_price_gap_is_input_review_without_coordinate(reason, review):
    data = _reported_cash_price_gap_payload(reason=reason)
    before = deepcopy(data)
    result = project(data)
    assert data == before
    assert result["financial_state"] == "input_unresolved"
    assert result["screening_lane"] == "input_review"
    assert f"financial:{review}" in result["missing"]
    assert result["matched_paths"] == {"financial": [], "growth": []}
    assert result["coordinates"] == []


@pytest.mark.parametrize(
    ("section", "field", "value"),
    [
        ("master", "is_common_stock", None),
        ("master", "sector_33", "銀行業"),
        ("master", "snapshot_date", "2026-01-06"),
        ("financial", "edinet_source_doc_id", "another-doc"),
        ("financial", "edinet_source_submit_datetime", "2026-01-05 21:01"),
        ("financial", "edinet_failure_reasons", "entity_scale_mismatch"),
        ("financial", "consolidation_basis", "non_consolidated"),
        ("flows", "period_kind", "interim"),
        ("flows", "amount_unit", "USD"),
        ("amounts", "capex", None),
        ("amounts", "capex", 300),
        ("amounts", "sales", 0),
        ("amounts", "free_cash_flow", 0),
        ("quality", "free_cash_flow", "approximated"),
        ("earnings", "unavailable_reason", "unknown_price_gap"),
        ("earnings", "price_date", "2026-01-04"),
        ("earnings", "shares_ex_treasury", 0.0),
        ("earnings", "price_yen", 0.0),
    ],
)
def test_reported_cash_gap_requires_same_exact_source_and_explicit_price_reason(
    section, field, value
):
    data = _reported_cash_price_gap_payload()
    financial = data["company_financials"]["financial"]
    flows = financial["edinet_reported_flows"]
    sections = {
        "master": data["market_context"]["master"],
        "financial": financial,
        "flows": flows,
        "amounts": flows["amounts"],
        "quality": flows["annual_quality"],
        "earnings": data["company_financials"]["earnings_price"],
    }
    sections[section][field] = value
    result = project(data)
    assert result["screening_lane"] == "no_current_hypothesis"
    assert result["coordinates"] == []
    assert not any(reason.startswith("financial:") for reason in result["missing"])


def test_listed_successor_plan_preserves_economic_rows_and_source_identity():
    tickers = ("1234", "2345", "9999")
    meta = metadata(tickers)
    before = {}
    after = {}
    for ticker in tickers:
        data = payloads()
        data["company_growth"]["ticker"] = ticker

        def projected(data, ticker=ticker):
            return project_discovery_row(
                ticker,
                models=tuple(
                    GeneratedModel(model_id=k, subject=ticker, calculation_revision="v1", payload=v)
                    for k, v in data.items()
                ),
                metadata=meta,
            )

        before[ticker] = projected(data)
        evidence = listed_successor_plan(ticker if ticker != "9999" else "1234")
        data["market_context"]["listed_successor_plan"] = evidence
        after[ticker] = projected(data)
        if ticker in {"1234", "2345"}:
            assert after[ticker] == {**before[ticker], "listed_successor_plan": evidence}
        else:
            assert after[ticker] == before[ticker]
    saved = evaluate_discovery_rows(meta, tickers=tickers, rows=after)
    predecessor = evaluate_discovery_rows(meta, tickers=tickers, rows=before)
    assert saved.result.summary == predecessor.result.summary
    assert saved.price_inputs == predecessor.price_inputs
    codec = TypeAdapter(ScreeningSelection)
    assert codec.validate_python(codec.dump_python(saved, mode="json")) == saved


def test_listed_successor_plan_uses_source_cutoff_not_planned_effectiveness():
    evidence = listed_successor_plan()
    meta = metadata()

    def selected(value, *, ticker="1234", as_of=meta.as_of, cutoff=meta.evaluation_time):
        return parse_listed_successor_plan(value, ticker=ticker, as_of=as_of, cutoff=cutoff)

    assert selected(evidence) == evidence
    assert selected(evidence, ticker="2345") == evidence
    assert (
        selected(evidence, as_of=date(2027, 1, 5), cutoff=datetime(2027, 1, 5, 12, tzinfo=UTC))
        == evidence
    )
    assert selected(evidence, ticker="9999") is None
    assert selected(evidence, cutoff=datetime(2026, 1, 5, 9, tzinfo=UTC)) is None
    for changed in (
        {"source_ticker": "2345"},
        {"participants": [evidence["participants"][0]] * 2},
        {
            "participants": [
                evidence["participants"][0],
                {**evidence["participants"][1], "legal_name": "合成甲株式会社"},
            ]
        },
        {"successor_legal_name": evidence["participants"][0]["legal_name"]},
        {
            "participants": [
                {**evidence["participants"][0], "successor_shares_per_old_ordinary_share": "0"},
                evidence["participants"][1],
            ]
        },
        {"received_at": "2026-01-05T10:00:00"},
        {"published_on": "2026-01-06"},
        {"planned_effective_date": "2026-06-27"},
        {"conditions": ["shareholder_approval"] * 2},
    ):
        assert selected({**evidence, **changed}) is None


def test_special_caution_is_financial_research_evidence_not_a_route_or_score():
    from baibai_engine.investment_judgment.workflow.discovery import _members

    data = payloads()
    before = project(data)
    assertion = {
        "flag": "特別注意銘柄",
        "observed_on": "2026-01-05",
        "observed_at": "2026-01-05T10:00:00+00:00",
    }
    data["market_context"]["special_caution_designation"] = assertion
    new = project(data)
    assert new == {**before, "special_caution_designation": assertion}
    assert _members(new) == _members(before)
    selection = evaluate_discovery_rows(metadata(), tickers=("1234",), rows={"1234": new})
    codec = TypeAdapter(ScreeningSelection)
    assert codec.validate_python(codec.dump_python(selection, mode="json")) == selection
    for altered in (
        {"flag": "整理銘柄"},
        {"flag": "監理銘柄（確認中）"},
        {"observed_on": "2026-01-06"},
        {"observed_at": "2026-01-05T13:00:00+00:00"},
        {"observed_at": "2026-01-05T10:00:00"},
        {"fraud": True},
    ):
        data["market_context"]["special_caution_designation"] = {**assertion, **altered}
        assert project(data) == before


@pytest.mark.parametrize(
    ("sales_rows", "coordinate_kind", "boundary"),
    [
        (("4000", "4000"), "full", None),
        ((), "price_only", None),
        (("4000", "4001"), "none", None),
        (("0",), "none", None),
        (("4000",), "full", "2025-01-01"),
        ((), "price_only", "2025-01-01"),
        (("4000", "4001"), "none", "2025-01-01"),
        (("4000",), "full", "2025-01-02"),
        ((), "price_only", "2025-01-02"),
    ],
)
def test_native_sales_conflict_must_not_use_missing_annual_sales_exception(
    tmp_path, sales_rows, coordinate_kind, boundary
):
    import json

    from tests.helpers.edinet_csv_zip import csv_archive
    from tests.helpers.financial_metrics import _summary

    from baibai_engine.machine_analysis.models.company_financials.metrics.financial_snapshot import (
        build_financial_snapshot,
    )
    from baibai_engine.machine_analysis.models.company_financials.metrics.models import (
        DEFAULT_TTM_RULES,
    )
    from baibai_engine.machine_analysis.models.company_financials.reported_flows import (
        financial_observation_payload,
    )
    from baibai_engine.machine_analysis.observations.financials.edinet_metrics.csv import (
        parse_csv_zip_metric_record,
    )

    ctx = "CurrentYearDuration"
    rows = [
        ("jpdei_cor:AccountingStandardsDEI", "FilingDateInstant", "－", "Japan GAAP"),
        (
            "jpdei_cor:WhetherConsolidatedFinancialStatementsArePreparedDEI",
            "FilingDateInstant",
            "－",
            "true",
        ),
        *(("jppfs_cor:NetSales", ctx, "JPY", value) for value in sales_rows),
        ("jppfs_cor:NetCashProvidedByUsedInOperatingActivities", ctx, "JPY", "1000"),
        ("jppfs_cor:PurchaseOfPropertyPlantAndEquipmentInvCF", ctx, "JPY", "-150"),
        ("jppfs_cor:PurchaseOfIntangibleAssetsInvCF", ctx, "JPY", "-50"),
    ]
    raw = csv_archive(
        "要素ID\tコンテキストID\tユニットID\t値\n" + "\n".join("\t".join(row) for row in rows)
    )
    start, end, asof = date(2025, 1, 1), date(2025, 12, 31), date(2026, 1, 5)
    record = parse_csv_zip_metric_record(
        ticker="1234",
        doc_id="S100TEST",
        doc_type_code="120",
        content=raw,
        period_start=start,
        period_end=end,
        submit_datetime="2026-01-05 09:00",
    )
    if sales_rows == ("4000", "4001") and boundary is None:
        from baibai_engine.machine_analysis.observations.financials.edinet_metrics.revision import (
            EDINET_METRIC_REVISION,
        )
        from baibai_engine.machine_analysis.observations.financials.edinet_metrics.service import (
            _metric_record_payload,
        )
        from baibai_engine.machine_analysis.observations.financials.edinet_metrics.store import (
            read_edinet_metric_baseline,
        )
        from baibai_engine.machine_analysis.observations.financials.edinet_metrics.write import (
            store_edinet_metrics,
        )

        path = tmp_path / "market.sqlite"
        payload = _metric_record_payload(
            record, extractor_revision=EDINET_METRIC_REVISION, source_document_revision="a" * 64
        )
        assert store_edinet_metrics(path, asof, [payload]) == 1
        stored = read_edinet_metric_baseline(path, asof).rows["1234"].record
        assert stored == record
        record = stored
    snapshot = build_financial_snapshot(
        100.0,
        [
            _summary(
                "1234",
                asof,
                fiscal_period="FY",
                fiscal_year_end=end,
                period_start=start,
                period_end=end,
                shares_outstanding=100,
                treasury_shares=0,
                sales=4000,
            )
        ],
        record,
        DEFAULT_TTM_RULES,
        adjustment_events=(),
        asof_date=asof,
    )
    data = _reported_cash_payload()
    financial = json.loads(canonical_json(financial_observation_payload(snapshot, record)))
    assert financial["fcf_yield"] == 0.08
    assert financial["edinet_reported_flows"]["amounts"]["free_cash_flow"] == 800
    data["company_financials"]["financial"] = financial
    if boundary is not None:
        # Force the actual early independent cash route after a reporting
        # scope boundary; no synthetic prior sales is allowed in that route.
        data["company_financials"]["earnings_price"].update(
            consolidation_scope_boundary_on=boundary,
            consolidation_scope_reason="scope_boundary_fixture",
            unavailable_reason="scope_boundary_fixture",
        )
    result = project(data)
    coordinate = active(result, "reported_cash_generation")
    if boundary == "2025-01-02" or coordinate_kind == "none":
        assert coordinate is None
    else:
        assert coordinate["price_value"] == 0.08
        assert coordinate["business_value"] == (0.2 if coordinate_kind == "full" else None)
        if coordinate_kind == "price_only":
            assert coordinate["business_value_reason"] == "reported_annual_sales_unavailable"
    if boundary is None:
        # Independent price/profit/growth coordinates were built from the same
        # other observations, not withheld by an EDINET sales defect.
        assert {"earning_power", "operating_recovery", "capital_productivity"} <= {
            x["path_id"] for x in result["coordinates"]
        }
