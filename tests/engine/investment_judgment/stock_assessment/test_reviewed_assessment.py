"""価値算術と独立検証済みAssessmentの原子的な公開。"""

from contextlib import closing
from datetime import datetime
from decimal import Decimal

import pytest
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
    project_buy_capital,
    project_return,
    required_total_value,
    valuation_conditions,
)
from baibai_engine.investment_judgment.stock_assessment.store import (
    AssessmentStoreService,
    ResearchValidationError,
    load_reviewed_assessment,
)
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


@pytest.mark.parametrize("months", [12, 18, 36])
def test_buy_capital_compares_terminal_cash_not_annualized_returns(months):
    result = project_buy_capital(
        projection("1200.25", "33.75"),
        projection(0, 0),
        horizon_months=months,
        limit=Decimal("1000"),
        cash=Decimal("250000"),
        quantity=100,
        author_selected=True,
    )
    assert result["horizon_months"] == months
    assert result["unspent_cash_yen"] == "150000"
    assert result["base"] == {
        "investment_total_value_yen": "123400.00",
        "profit_loss_yen": "23400.00",
        "capital_total_value_yen": "273400.00",
    }
    assert result["downside"] == {
        "investment_total_value_yen": "0",
        "profit_loss_yen": "-100000",
        "capital_total_value_yen": "150000",
    }


@pytest.mark.parametrize(
    ("limit", "months", "message"),
    [(Decimal(0), 12, "price_yen must be positive"), (Decimal(1000), 0, "horizon_months")],
)
def test_buy_capital_keeps_positive_price_and_period(limit, months, message):
    with pytest.raises(ValueError, match=message):
        project_buy_capital(
            projection(),
            projection(),
            horizon_months=months,
            limit=limit,
            cash=Decimal(250000),
            quantity=100,
            author_selected=True,
        )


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
def test_invalid_pair_never_publishes(tmp_path, fault, message):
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
    db = tmp_path / "app.sqlite"
    with pytest.raises(ResearchValidationError, match=message):
        AssessmentStoreService(db, clock=lambda: NOW).publish_reviewed_assessment(
            assessment_id(), assessment, review
        )
    with closing(connect_read_only(db)) as connection, connection:
        assert connection.execute("SELECT count(*) FROM stock_assessment").fetchone()[0] == 0
        assert connection.execute("SELECT count(*) FROM stock_assessment_review").fetchone()[0] == 0


def test_precheck_assessment_can_be_read_retried_and_superseded(tmp_path):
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
    service = AssessmentStoreService(path, clock=lambda: NOW)
    assert service.publish_reviewed_assessment(identity, document, review) == stored
    successor, successor_review = pair_payload(review_number=4)
    fresh = service.publish_reviewed_assessment(
        assessment_id(3), successor, successor_review, supersedes_id=identity
    )
    assert (
        fresh.document.input_snapshot.sources[0].ref
        == successor["input_snapshot"]["sources"][0]["ref"]
    )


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
    tmp_path, terminal, cash, calculation, wrong, independent_terminal
):
    # Recalculate each fixture independently; publication checks agreement with the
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
    service = AssessmentStoreService(tmp_path / "app.sqlite", clock=lambda: NOW)
    service.publish_reviewed_assessment(assessment_id(), assessment, review)
    assessment["valuation"]["base"]["terminal_value_per_share_yen"] = wrong
    review["review_id"] = review_id(4)
    review["reviewed_assessment_sha256"] = assessment_core_hash(
        StockAssessmentDocument.model_validate(assessment)
    )
    # A current hash does not hide disagreement with the reviewer's recorded result.
    with pytest.raises(ResearchValidationError, match="terminal"):
        service.publish_reviewed_assessment(
            assessment_id(3), assessment, review, supersedes_id=assessment_id()
        )


@pytest.mark.parametrize(
    ("rate", "months", "terminal", "cash", "required", "minimum", "surplus", "annual", "delayed"),
    [
        ("8.5", 12, 1270, 30, 1085, 1055, 215, "30", "14.0175"),
        ("8.5", 12, 680, 20, 1085, 1065, -385, "-30", "-16.3340"),
        ("8.5", 12, 0, 0, 1085, 1085, -1085, "-100", "-100"),
        ("8.5", 12, 0, 1100, 1085, 0, 15, "10", "4.8809"),
        ("21", 6, 1200, 10, 1100, 1090, 110, "46.41", "13.5508"),
        ("10", 24, 1170, 40, 1210, 1170, 0, "10", "6.5602"),
    ],
)
def test_price_conditions_and_fixed_value_delay(
    rate, months, terminal, cash, required, minimum, surplus, annual, delayed
):
    scenario = projection(terminal, cash)
    before = scenario.model_dump()
    result = valuation_conditions(
        scenario,
        price_yen=Decimal(1000),
        horizon_months=months,
        required_annual_return_pct=Decimal(rate),
    )
    assert abs(result.required_total_value_yen - required) < Decimal("1e-40")
    assert abs(result.required_terminal_value_per_share_yen - minimum) < Decimal("1e-40")
    assert abs(result.total_value_surplus_yen - surplus) < Decimal("1e-40")
    assert abs(result.returns.annualized_return_pct - Decimal(annual)) < Decimal("1e-40")
    assert round(result.delayed_returns.annualized_return_pct, 4) == Decimal(delayed)
    assert (
        result.returns.total_value_yen == result.delayed_returns.total_value_yen == terminal + cash
    )
    assert result.returns.total_return_pct == result.delayed_returns.total_return_pct
    assert scenario.model_dump() == before


@pytest.mark.parametrize("field", ["price_yen", "required_annual_return_pct", "horizon_months"])
@pytest.mark.parametrize("bad", [True, False, 0, -1, float("nan"), float("inf"), Decimal("NaN")])
def test_conditions_keep_existing_input_rejection(field, bad):
    inputs = dict(
        price_yen=Decimal(1000), required_annual_return_pct=Decimal(12), horizon_months=12
    )
    inputs[field] = bad
    with pytest.raises(ValueError, match=r"finite|positive|integer"):
        valuation_conditions(projection(), **inputs)


def test_conditions_keep_valuation_precision_for_small_surplus():
    result = valuation_conditions(
        projection("1085.00000000000000000000000000000000000001", 0),
        price_yen=Decimal(1000),
        horizon_months=12,
        required_annual_return_pct=Decimal("8.5"),
    )
    assert result.total_value_surplus_yen == Decimal("1e-38")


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
