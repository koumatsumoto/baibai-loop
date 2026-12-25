"""価値算術、独立Reviewの数値照合、保存済み評価の読取。"""

import re
from contextlib import closing
from datetime import datetime
from decimal import Decimal

import pytest
from tests.engine.investment_judgment.stock_assessment.test_stock_assessment import evaluation
from tests.helpers.assessment_v1 import (
    assessment_id,
    pair_payload,
    review_id,
    update_review_hash,
)
from tests.helpers.db_seed import seed_historical_assessment

from baibai_engine.investment_judgment.stock_assessment.document import (
    StockAssessmentDocument,
    assessment_core_hash,
)
from baibai_engine.investment_judgment.stock_assessment.scenario import (
    Projection,
    maximum_entry_price,
    project_return,
    required_total_value,
)
from baibai_engine.investment_judgment.stock_assessment.store import load_reviewed_assessment
from baibai_engine.storage.sqlite.application.read import connect_read_only

NOW = datetime.fromisoformat("2026-10-14T18:00:00+09:00")


def projection(terminal=1204, cash=30):
    return Projection.model_validate(
        {
            "terminal_value_per_share_yen": terminal,
            "cash_distribution_per_share_yen": cash,
            "calculation": "独立した財務検算",
            "source_ids": ["ir"],
        }
    )


@pytest.mark.parametrize(
    ("terminal", "cash", "price", "months", "total", "annual"),
    [
        (1204, 30, 1000, 12, "23.4", "23.4"),
        (1210, 0, 1000, 24, "21", "10"),
        (0, 0, 1000, 12, "-100", "-100"),
        (800, 200, 1000, 12, "0", "0"),
        (1000, 0, 1000, 12, "0", "0"),
        (1204, 30, 1250, 12, "-1.28", "-1.28"),
        (1450, 30, 1250, 12, "18.4", "18.4"),
    ],
)
def test_conditional_financial_examples(terminal, cash, price, months, total, annual):
    result = project_return(
        projection(terminal, cash), price_yen=Decimal(price), horizon_months=months
    )
    assert result.total_return_pct == Decimal(total)
    assert abs(result.annualized_return_pct - Decimal(annual)) < Decimal("1e-40")


def test_raw_price_boundary_and_inverse():
    ceiling = maximum_entry_price(
        projection(), horizon_months=12, required_annual_return_pct=Decimal(12)
    )
    assert Decimal(1101) < ceiling < Decimal(1102)
    assert abs(
        required_total_value(
            price_yen=ceiling, horizon_months=12, required_annual_return_pct=Decimal(12)
        )
        - 1234
    ) < Decimal("1e-40")


@pytest.mark.parametrize("bad", [True, False, float("nan"), float("inf"), "NaN", "Infinity", -1])
def test_projection_rejects_invalid_numbers(bad):
    with pytest.raises(ValueError, match=r"finite|positive|integer|greater"):
        projection(bad)


@pytest.mark.parametrize("bad", [True, 0, -1, float("inf"), Decimal("NaN")])
def test_price_and_rate_reject_invalid_numbers(bad):
    with pytest.raises(ValueError, match=r"finite|positive|integer|greater"):
        project_return(projection(), price_yen=bad, horizon_months=12)
    with pytest.raises(ValueError, match=r"finite|positive|integer|greater"):
        maximum_entry_price(projection(), horizon_months=12, required_annual_return_pct=bad)


@pytest.mark.parametrize("bad", [True, 0, -1, 1.5, float("nan")])
def test_horizon_rejects_invalid_numbers(bad):
    with pytest.raises(ValueError, match=r"finite|positive|integer|greater"):
        project_return(projection(), price_yen=Decimal(1000), horizon_months=bad)


@pytest.mark.parametrize(
    ("fault", "message"),
    [
        ("hash", "Assessment Review hash does not match assessment"),
        ("terminal", "terminal_value_per_share_yen mismatch"),
        ("cash", "cash_distribution_per_share_yen mismatch"),
        ("source", "projection references unknown source"),
        ("source_host", r"external source annual requires an HTTP\(S\) host"),
        ("unit", "market_price requires unadjusted JPY_per_share basis"),
    ],
)
def test_invalid_pair_fails_the_independent_review(fault, message):
    assessment, review = pair_payload()
    if fault == "hash":
        review["reviewed_assessment_sha256"] = "0" * 64
    elif fault in {"terminal", "cash"}:
        key = (
            "terminal_value_per_share_yen"
            if fault == "terminal"
            else "cash_distribution_per_share_yen"
        )
        review["recalculated_projections"][0][key] = str(
            Decimal(review["recalculated_projections"][0][key]) + 1
        )
    elif fault == "source":
        assessment["valuation"]["base"]["source_ids"] = ["missing"]
    elif fault == "source_host":
        assessment["input_snapshot"]["sources"][0]["ref"] = "https://"
    else:
        assessment["input_snapshot"]["facts"][0]["unit"] = "JPY"
    if fault != "hash":
        # Isolate semantic rejection from a stale Review hash.
        update_review_hash(assessment, review)
    errors = evaluation(assessment, review, now=NOW, refresh_hash=False).errors
    assert any(re.search(message, error) for error in errors)


def test_precheck_assessment_can_be_read_without_mutation(tmp_path):
    path = tmp_path / "app"
    document, review = pair_payload()
    document["input_snapshot"]["sources"][0]["ref"] = "https://"
    update_review_hash(document, review)
    identity = assessment_id()
    seed_historical_assessment(
        path, {"assessment_id": identity, "document": document, "review": review}, NOW
    )
    with closing(connect_read_only(path)) as connection:
        stored = load_reviewed_assessment(connection, identity)
    assert stored.core_sha256 == review["reviewed_assessment_sha256"]
    assert stored.document.input_snapshot.sources[0].ref == "https://"
    before = path.read_bytes()
    with closing(connect_read_only(path)) as connection:
        assert load_reviewed_assessment(connection, identity) == stored
    assert path.read_bytes() == before


@pytest.mark.parametrize(
    ("terminal", "cash", "calculation", "wrong", "independent_terminal"),
    [
        (
            1204,
            30,
            "赤字回復: 売上30億×営業利益率6%、金利800万、税30%、100万株、PER10 = 1204円",
            1260,
            (Decimal(3_000_000_000) * Decimal("0.06") - 8_000_000)
            * Decimal("0.7")
            / 1_000_000
            * 10,
        ),
        (
            1200,
            0,
            "株主利益1.2億円×PER10÷100万株 = 1200円。負債は再控除しない",
            900,
            Decimal(120_000_000) * 10 / 1_000_000,
        ),
        (
            800,
            200,
            "資産価値1000円のうち200円分配、分配後terminal800円",
            1000,
            Decimal(1000) - 200,
        ),
        (1000, 0, "2分割後500円×起点1株の権利2株 = 1000円", 500, Decimal(500) * 2),
        (
            1000,
            0,
            "利益9000万円×PER10÷自己株10万を除く90万株 = 1000円",
            900,
            Decimal(90_000_000) * 10 / (1_000_000 - 100_000),
        ),
        (750, 0, "株主価値9億円÷希薄化後120万株 = 750円", 900, Decimal(900_000_000) / 1_200_000),
    ],
)
def test_independently_checked_financial_golden_cases(
    terminal, cash, calculation, wrong, independent_terminal
):
    # Recalculate each fixture independently; evaluation checks agreement with the
    # reviewed number, not the arithmetic written in the calculation prose.
    assert Decimal(terminal) == independent_terminal
    assessment, review = pair_payload()
    assessment["valuation"]["base"].update(
        terminal_value_per_share_yen=terminal,
        cash_distribution_per_share_yen=cash,
        calculation=calculation,
    )
    review["recalculated_projections"][0].update(
        terminal_value_per_share_yen=terminal, cash_distribution_per_share_yen=cash
    )
    review["reviewed_assessment_sha256"] = assessment_core_hash(
        StockAssessmentDocument.model_validate(assessment)
    )
    assert evaluation(assessment, review, now=NOW, refresh_hash=False).errors == ()
    assessment["valuation"]["base"]["terminal_value_per_share_yen"] = wrong
    review["review_id"] = review_id(4)
    review["reviewed_assessment_sha256"] = assessment_core_hash(
        StockAssessmentDocument.model_validate(assessment)
    )
    # A current hash does not hide disagreement with the reviewer's recorded result.
    errors = evaluation(assessment, review, now=NOW, refresh_hash=False).errors
    assert any("terminal" in error for error in errors)


@pytest.mark.parametrize(
    ("rate", "months", "terminal", "cash", "required", "surplus", "annual"),
    [
        ("8.5", 12, 1270, 30, 1085, 215, "30"),
        ("8.5", 12, 680, 20, 1085, -385, "-30"),
        ("8.5", 12, 0, 0, 1085, -1085, "-100"),
        ("8.5", 12, 0, 1100, 1085, 15, "10"),
        ("21", 6, 1200, 10, 1100, 110, "46.41"),
        ("10", 24, 1170, 40, 1210, 0, "10"),
    ],
)
def test_required_wealth_and_reported_distribution(
    rate, months, terminal, cash, required, surplus, annual
):
    scenario = projection(terminal, cash)
    before = scenario.model_dump()
    target = required_total_value(
        price_yen=Decimal(1000), horizon_months=months, required_annual_return_pct=Decimal(rate)
    )
    returns = project_return(scenario, price_yen=Decimal(1000), horizon_months=months)
    assert abs(target - required) < Decimal("1e-40")
    assert abs(returns.total_value_yen - target - surplus) < Decimal("1e-40")
    assert abs(returns.annualized_return_pct - Decimal(annual)) < Decimal("1e-40")
    assert returns.total_value_yen == terminal + cash
    assert scenario.model_dump() == before


def test_required_wealth_keeps_valuation_precision_for_small_surplus():
    target = required_total_value(
        price_yen=Decimal(1000), horizon_months=12, required_annual_return_pct=Decimal("8.5")
    )
    result = project_return(
        projection("1085.00000000000000000000000000000000000001", 0),
        price_yen=Decimal(1000),
        horizon_months=12,
    )
    assert result.total_value_yen - target == Decimal("1e-38")


def test_valuation_owner_has_typed_canonical_assessment_identity():
    import json

    from baibai_engine.investment_judgment.stock_assessment.valuation import Valuation

    assessment, review = pair_payload()
    document = StockAssessmentDocument.model_validate(assessment)
    assert isinstance(document.valuation, Valuation)
    assert assessment_core_hash(document) == review["reviewed_assessment_sha256"]
    encoded = document.model_dump(mode="json")
    assert encoded["valuation"]["base"]["terminal_value_per_share_yen"] == "1100"
    assert (
        StockAssessmentDocument.model_validate_json(json.dumps(encoded)).model_dump(mode="json")
        == encoded
    )
