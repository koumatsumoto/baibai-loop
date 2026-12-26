"""価値算術の独立検算。"""

from decimal import Decimal

import pytest

from baibai_engine.investment_judgment.stock_assessment.scenario import (
    Projection,
    maximum_entry_price,
    project_return,
    required_total_value,
)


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
    assert Decimal(terminal) == independent_terminal
    case = projection(terminal, cash).model_copy(update={"calculation": calculation})
    actual = project_return(case, price_yen=Decimal(1000), horizon_months=12)
    assert actual.total_value_yen == independent_terminal + cash
    assert actual.total_value_yen != Decimal(wrong) + cash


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
