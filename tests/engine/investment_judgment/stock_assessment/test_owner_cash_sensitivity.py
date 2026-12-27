"""Synthetic valuation inputs isolate economic assumptions from the signed report."""

import json
from copy import deepcopy
from decimal import Decimal, localcontext

import pytest
from pydantic import ValidationError

from baibai_engine.cli import investment_judgment
from baibai_engine.investment_judgment.stock_assessment.owner_cash_sensitivity import (
    OwnerCashSensitivityInput,
    calculate_owner_cash_sensitivity,
)


def _fixture():
    return {
        "market": "JP",
        "ticker": "1234",
        "share_class": "ordinary",
        "currency": "JPY",
        "quote_date": "2026-12-30",
        "as_of": "2026-12-31",
        "horizon_end": "2027-12-31",
        "quote_price_per_original_share": "100",
        "quote_price_basis": "unadjusted_original_share",
        "quote_basis": "synthetic original-share price",
        "terminal_original_share_equivalent_count": "100",
        "share_basis": "synthetic unchanged share basis",
        "terms": {
            "next_annual_owner_cash": "1000",
            "cash_basis": "synthetic after tax, interest, and required reinvestment",
            "terminal_net_capital": "500",
            "capital_basis": "synthetic surplus after obligations and financing",
            "terminal_required_return_fraction": "0.10",
            "terminal_return_basis": "hypothetical business risk assumption",
            "perpetual_growth_fraction": "0.02",
            "growth_basis": "hypothetical post-horizon growth after reinvestment",
        },
        "buy_fee_bps": "30",
        "sell_fee_bps": "30",
        "target_period_d0_return_fraction": "0.10",
    }


def _calculate(raw):
    return calculate_owner_cash_sensitivity(OwnerCashSensitivityInput.model_validate(raw))


def _d(result, field):
    return Decimal(result[field])


def _alternative(parameter, amount):
    return {
        "label": parameter,
        "parameter": parameter,
        "amount": amount,
        "basis": "synthetic independently varied assumption",
    }


def test_forward_reverse_and_holding_discount_are_separate():
    inputs = _fixture()
    inputs["equity_discount"] = {"annual_fraction": "0.20", "basis": "synthetic equity discount"}
    inputs["conditional_distribution"] = {
        "amount_per_original_share": "6",
        "eligibility_basis": "synthetic eligible receipt by horizon, excluded from terminal capital",
    }
    result = _calculate(inputs)
    base = result["base"]
    with localcontext() as ctx:
        ctx.prec = 50
        terminal = Decimal(130)
        price = Decimal(100)
        outlay = price * Decimal("1.003")
        required_terminal = outlay * Decimal("1.10") / Decimal("0.997")
        required_business_value = required_terminal * 100 - 500
        assert _d(base, "terminal_value_per_original_share") == terminal
        assert _d(base, "d0_return_fraction_after_fees") == terminal * Decimal("0.997") / outlay - 1
        assert _d(base, "target_d0_entry_price_max") == terminal * Decimal("0.997") / (
            Decimal("1.003") * Decimal("1.10")
        )
        assert _d(base, "required_terminal_value_per_original_share") == required_terminal
        assert _d(
            base, "next_annual_owner_cash_required_at_target"
        ) == required_business_value * Decimal(".08")
        spread = Decimal(1000) / required_business_value
        assert _d(base, "terminal_spread_max_at_target") == spread
        assert _d(base, "terminal_return_max_at_target") == Decimal(".02") + spread
        assert _d(base, "perpetual_growth_required_at_target") == Decimal(".10") - spread
        assert _d(base, "current_d0_value_per_original_share") == terminal / Decimal("1.20")
        parity = base["current_price_parity_d0"]
        assert _d(parity, "required_terminal_value_per_original_share") == 120
        assert _d(parity, "required_business_value") == 11500
        assert _d(parity, "next_annual_owner_cash_required") == 920
        assert _d(parity, "terminal_net_capital_required") == -500
        assert _d(parity, "perpetual_growth_required") == (Decimal(".10") - Decimal(1000) / 11500)
        assert parity["reverse_spread_basis"] == "positive_required_business_value"
        # The same observed price can be matched by another pair of cash and capital.
        assert (920 / Decimal(".08") + 500) / 100 / Decimal("1.20") == price
        assert (1000 / Decimal(".08") - 500) / 100 / Decimal("1.20") == price
        assert (
            _d(base, "conditional_distribution_return_fraction_after_fees")
            == (terminal * Decimal(".997") + 6) / outlay - 1
        )
    # Eligible D, and the current-value discount d, do not alter the D0 hurdle or T.
    without = _calculate(_fixture())["base"]
    for key, v in without.items():
        assert base[key] == v
    assert "current_d0_value_per_original_share" not in without
    assert "current_price_parity_d0" not in without
    assert "conditional_distribution_return_fraction_after_fees" not in without


def test_current_price_parity_preserves_the_discount_and_ignores_fees_target_and_receipts():
    inputs = _fixture()
    inputs["equity_discount"] = {"annual_fraction": ".20", "basis": "fixed equity discount"}
    baseline = _calculate(inputs)["base"]
    inputs["target_period_d0_return_fraction"] = ".25"
    inputs["buy_fee_bps"] = "200"
    inputs["sell_fee_bps"] = "300"
    inputs["conditional_distribution"] = {
        "amount_per_original_share": "6",
        "eligibility_basis": "synthetic receipt, payment timing not used by D0",
    }
    changed = _calculate(inputs)["base"]
    assert changed["current_price_parity_d0"] == baseline["current_price_parity_d0"]
    assert (
        changed["next_annual_owner_cash_required_at_target"]
        != baseline["next_annual_owner_cash_required_at_target"]
    )
    inputs["alternatives"] = [_alternative("terminal_required_return_fraction", ".12")]
    alternative = _calculate(inputs)["alternatives"][0]["current_price_parity_d0"]
    assert _d(alternative, "required_business_value") == 11500
    assert _d(alternative, "next_annual_owner_cash_required") == 1150
    assert _d(alternative, "terminal_net_capital_required") == 2000


@pytest.mark.parametrize(("capital", "cash_hurdle"), [("12000", "0"), ("13000", "-80")])
def test_current_price_parity_asset_coverage_is_signed_without_inventing_growth(
    capital, cash_hurdle
):
    inputs = _fixture()
    inputs["equity_discount"] = {"annual_fraction": ".20", "basis": "fixed equity discount"}
    inputs["terms"]["terminal_net_capital"] = capital
    parity = _calculate(inputs)["base"]["current_price_parity_d0"]
    assert _d(parity, "next_annual_owner_cash_required") == Decimal(cash_hurdle)
    assert parity["perpetual_growth_required"] is None
    assert parity["reverse_spread_basis"] == (
        "assumed_net_capital_covers_current_price_before_business_value"
    )


@pytest.mark.parametrize(
    ("ticker", "price", "shares", "cash", "capital", "required", "growth", "terminal", "hurdle"),
    [
        ("7079", "2598", "2404852", "650000000", "2500000000", ".115", "0", "3389.89", "5.15"),
        ("4495", "1842", "4933729", "850000000", "650000000", ".105", ".02", "2158.61", "7.99"),
    ],
)
def test_published_cash_assumptions_round_trip_to_current_price(
    ticker, price, shares, cash, capital, required, growth, terminal, hurdle
):
    # Source: 2026-12-27 published reports 7079 (8b051bc2...) and 4495 (46f37f01...).
    # The same 2026-12-25 verified unadjusted closes and dated original-share
    # assumptions; 4495's count includes the author's explicit dilution sensitivity.
    inputs = _fixture()
    inputs.update(
        ticker=ticker,
        quote_date="2026-12-25",
        as_of="2026-12-27",
        quote_price_per_original_share=price,
        quote_basis="published evaluation's unadjusted 2026-12-25 original-share close",
        terminal_original_share_equivalent_count=shares,
        share_basis="published evaluation's ordinary share equivalent count",
        equity_discount={
            "annual_fraction": required,
            "basis": "published evaluation's explicit current discount assumption",
        },
    )
    inputs["terms"].update(
        next_annual_owner_cash=cash,
        terminal_net_capital=capital,
        terminal_required_return_fraction=required,
        perpetual_growth_fraction=growth,
    )
    base = _calculate(inputs)["base"]
    parity = base["current_price_parity_d0"]
    assert _d(base, "terminal_value_per_original_share").quantize(Decimal(".01")) == Decimal(
        terminal
    )
    assert (_d(parity, "next_annual_owner_cash_required") / 10**8).quantize(Decimal(".01")) == (
        Decimal(hurdle)
    )
    # Unrounded parity must recover the same quote, not the fee-inclusive target.
    with localcontext() as ctx:
        ctx.prec = 50
        years = Decimal(369) / 365
        spread = Decimal(required) - Decimal(growth)
        factor = (1 + Decimal(required)) ** years
        implied_cash = _d(parity, "next_annual_owner_cash_required")
        implied_capital = _d(parity, "terminal_net_capital_required")
        fixed_cash_price = (Decimal(cash) / spread + implied_capital) / Decimal(shares) / factor
        fixed_capital_price = (implied_cash / spread + Decimal(capital)) / Decimal(shares) / factor
        assert abs(fixed_cash_price - Decimal(price)) < Decimal("1e-40")
        assert abs(fixed_capital_price - Decimal(price)) < Decimal("1e-40")
        implied_growth = _d(parity, "perpetual_growth_required")
        fixed_capital_cash_price = (
            (Decimal(cash) / (Decimal(required) - implied_growth) + Decimal(capital))
            / Decimal(shares)
            / factor
        )
        assert abs(fixed_capital_cash_price - Decimal(price)) < Decimal("1e-40")


def test_each_alternative_changes_one_author_assumption_on_the_same_terminal_basis():
    inputs = _fixture()
    inputs["alternatives"] = [
        _alternative("terminal_required_return_fraction", "0.12"),
        _alternative("perpetual_growth_fraction", "0"),
        _alternative("next_annual_owner_cash", "900"),
        _alternative("terminal_net_capital", "0"),
        _alternative("additional_recurring_reinvestment", "200"),
    ]
    result = _calculate(inputs)
    base = result["base"]
    assert _d(base, "terminal_value_per_original_share") == 130
    assert [_d(case, "terminal_value_per_original_share") for case in result["alternatives"]] == [
        Decimal(105),
        Decimal(105),
        Decimal("117.5"),
        Decimal(125),
        Decimal(105),
    ]
    numeric_fields = {
        "next_annual_owner_cash",
        "terminal_net_capital",
        "terminal_required_return_fraction",
        "perpetual_growth_fraction",
    }
    for case in result["alternatives"]:
        changed = {f for f in numeric_fields if base["terms"][f] != case["terms"][f]}
        expected = (
            "next_annual_owner_cash"
            if case["parameter"] == "additional_recurring_reinvestment"
            else case["parameter"]
        )
        assert changed == {expected}


def test_assumed_capital_coverage_does_not_invent_a_rate_or_turn_into_buy_judgment():
    inputs = _fixture()
    inputs["terms"]["terminal_net_capital"] = "20000"
    base = _calculate(inputs)["base"]
    assert _d(base, "next_annual_owner_cash_required_at_target") < 0
    assert base["reverse_spread_basis"] == "assumed_net_capital_covers_target_before_business_value"
    assert base["terminal_spread_max_at_target"] is None
    assert base["terminal_return_max_at_target"] is None
    assert base["perpetual_growth_required_at_target"] is None
    assert "conclusion" not in base
    assert "eligible" not in base


def test_zero_residual_equity_is_a_complete_d0_loss_not_a_hidden_floor():
    inputs = _fixture()
    inputs["terms"]["terminal_net_capital"] = "-12500"
    base = _calculate(inputs)["base"]
    assert _d(base, "terminal_value_per_original_share") == 0
    assert _d(base, "d0_return_fraction_after_fees") == -1
    assert _d(base, "target_d0_entry_price_max") == 0
    inputs["terms"]["terminal_net_capital"] = "-12501"
    with pytest.raises(ValueError, match="negative residual equity"):
        _calculate(inputs)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("next_annual_owner_cash", "0"),
        ("next_annual_owner_cash", "NaN"),
        ("perpetual_growth_fraction", "0.10"),
        ("perpetual_growth_fraction", "-1"),
        ("terminal_required_return_fraction", "0"),
        ("cash_basis", " "),
        ("growth_basis", ""),
    ],
)
def test_invalid_terms_are_rejected(field, value):
    inputs = _fixture()
    inputs["terms"][field] = value
    with pytest.raises(ValidationError):
        _calculate(inputs)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("quote_price_per_original_share", "0"),
        ("quote_price_basis", "adjusted_close"),
        ("quote_date", "2027-01-01"),
        ("horizon_end", "2026-12-31"),
        ("terminal_original_share_equivalent_count", "0"),
        ("currency", "USD"),
        ("buy_fee_bps", "10000"),
        ("sell_fee_bps", "-1"),
        ("target_period_d0_return_fraction", "-1"),
    ],
)
def test_invalid_context_is_rejected(field, value):
    inputs = _fixture()
    inputs[field] = value
    with pytest.raises(ValidationError):
        _calculate(inputs)


def test_invalid_alternative_does_not_produce_a_partly_calculated_case():
    for parameter, amount, message in (
        ("terminal_required_return_fraction", "0.02", "terminal required return must exceed"),
        (
            "additional_recurring_reinvestment",
            "-1",
            "additional recurring reinvestment must be nonnegative",
        ),
        ("additional_recurring_reinvestment", "1000", "greater than 0"),
    ):
        inputs = _fixture()
        inputs["alternatives"] = [_alternative(parameter, amount)]
        with pytest.raises(ValueError, match=message):
            _calculate(inputs)


def _recovery_inputs(price="4", capital="0", depressed_cash="2", trial_years=(1, 2, 3, 4)):
    inputs = _fixture()
    inputs.update(
        quote_price_per_original_share=price,
        terminal_original_share_equivalent_count="1",
        buy_fee_bps="0",
        sell_fee_bps="0",
        target_period_d0_return_fraction="0",
        cash_recovery={
            "depressed_annual_owner_cash": depressed_cash,
            "depressed_cash_assumption": "temporary volume loss on the same owner-cash basis",
            "depressed_years": trial_years,
        },
    )
    inputs["terms"].update(
        next_annual_owner_cash="10",
        terminal_net_capital=capital,
        terminal_required_return_fraction="1",
        perpetual_growth_fraction="0",
        growth_basis="no growth before or after recovery",
    )
    return inputs


@pytest.mark.parametrize(
    ("price", "state", "complete_years"),
    [
        ("4", "finite_cash_duration_limit", 2),
        ("4.001", "finite_cash_duration_limit", 1),
        ("3.999", "finite_cash_duration_limit", 2),
        ("10", "finite_cash_duration_limit", 0),
        ("10.001", "even_immediate_recovery_misses_hurdle", None),
        ("2", "permanent_cash_meets_hurdle", None),
        ("1.999", "permanent_cash_meets_hurdle", None),
    ],
)
def test_recovery_duration_limit_exact_endpoints_and_adjacent_years(price, state, complete_years):
    inputs = _recovery_inputs(price)
    result = _calculate(inputs)
    recovery = result["cash_recovery"]
    assert "on_base_terms" in recovery["basis"]
    assert result["base"]["terms"]["cash_basis"] == inputs["terms"]["cash_basis"]
    assert result["base"]["terms"]["terminal_net_capital"] == "0"
    assert result["terminal_original_share_equivalent_count"] == "1"
    assert result["base"]["terms"]["terminal_required_return_fraction"] == "1"
    assert result["base"]["terms"]["perpetual_growth_fraction"] == "0"
    assert _d(recovery["immediate_recovery"], "terminal_value_per_original_share") == 10
    assert [
        _d(case, "terminal_value_per_original_share")
        for case in recovery["finite_depressed_cash_cases"]
    ] == [Decimal(6), Decimal(4), Decimal(3), Decimal("2.5")]
    assert _d(recovery["permanent_depressed_cash"], "terminal_value_per_original_share") == 2
    limit = recovery["target_d0_return_duration_limit"]
    assert limit["state"] == state
    assert limit["maximum_complete_depressed_years"] == complete_years
    if price == "4":
        assert Decimal(limit["algebraic_depressed_years_limit"]) == 2
    assert "current_price_parity_d0_duration_limit" not in recovery
    # Opting in does not change the base or any prior output fields.
    unchanged = deepcopy(inputs)
    del unchanged["cash_recovery"]
    assert {key: value for key, value in result.items() if key != "cash_recovery"} == _calculate(
        unchanged
    )


def test_recovery_keeps_negative_one_time_capital_and_zero_residual_distinct():
    recovery = _calculate(_recovery_inputs("1", "-3"))["cash_recovery"]
    assert _d(recovery["finite_depressed_cash_cases"][1], "terminal_value_per_original_share") == 1
    zero = recovery["finite_depressed_cash_cases"][2]
    assert _d(zero, "terminal_value_per_original_share") == 0
    assert _d(zero, "d0_return_fraction_after_fees") == -1
    for case in (recovery["finite_depressed_cash_cases"][3], recovery["permanent_depressed_cash"]):
        assert case["unavailable_reason"] == "negative_residual_equity"
        assert "terminal_value_per_original_share" not in case
    assert recovery["target_d0_return_duration_limit"]["maximum_complete_depressed_years"] == 2
    capital_only = _calculate(_recovery_inputs("3", "3", "0"))["cash_recovery"]
    assert _d(capital_only["permanent_depressed_cash"], "terminal_value_per_original_share") == 3
    assert capital_only["target_d0_return_duration_limit"]["state"] == "permanent_cash_meets_hurdle"


def test_recovery_inverse_near_permanent_endpoint_is_not_a_search_over_years():
    inputs = _recovery_inputs("2000.00001", trial_years=())
    inputs["terms"]["terminal_required_return_fraction"] = ".001"
    recovery = _calculate(inputs)["cash_recovery"]
    limit = recovery["target_d0_return_duration_limit"]["maximum_complete_depressed_years"]
    assert limit > 1000
    assert recovery["finite_depressed_cash_cases"] == []
    inputs["cash_recovery"]["depressed_years"] = [limit, limit + 1]
    cases = _calculate(inputs)["cash_recovery"]["finite_depressed_cash_cases"]
    assert _d(cases[0], "terminal_value_per_original_share") >= Decimal("2000.00001")
    assert _d(cases[1], "terminal_value_per_original_share") < Decimal("2000.00001")


def test_recovery_separates_current_parity_target_fees_and_conditional_distribution():
    inputs = _recovery_inputs()
    inputs["equity_discount"] = {"annual_fraction": "0.5", "basis": "independent present discount"}
    before = _calculate(inputs)["cash_recovery"]
    assert before["current_price_parity_d0_duration_limit"]["maximum_complete_depressed_years"] == 1
    assert _d(before["finite_depressed_cash_cases"][0], "current_d0_value_per_original_share") == 4
    inputs.update(
        buy_fee_bps="100",
        sell_fee_bps="200",
        target_period_d0_return_fraction="0.1",
        conditional_distribution={
            "amount_per_original_share": "1",
            "eligibility_basis": "synthetic eligible pre-horizon receipt excluded from capital",
        },
    )
    after = _calculate(inputs)["cash_recovery"]
    assert (
        after["current_price_parity_d0_duration_limit"]
        == before["current_price_parity_d0_duration_limit"]
    )
    assert after["target_d0_return_duration_limit"]["maximum_complete_depressed_years"] == 1
    case = after["finite_depressed_cash_cases"][0]
    with localcontext() as ctx:
        ctx.prec = 50
        assert (
            _d(case, "d0_return_fraction_after_fees")
            == Decimal(6) * Decimal(".98") / Decimal("4.04") - 1
        )
        assert (
            _d(case, "conditional_distribution_return_fraction_after_fees")
            == (Decimal(6) * Decimal(".98") + 1) / Decimal("4.04") - 1
        )


@pytest.mark.parametrize(
    (
        "ticker",
        "price",
        "shares",
        "normal",
        "weak",
        "capital",
        "rate",
        "center",
        "one",
        "five",
        "permanent",
        "parity",
        "target",
    ),
    [
        (
            "7079",
            "2598",
            "2404852",
            "650000000",
            "400000000",
            "2500000000",
            ".115",
            "3036.63",
            "2953.11",
            "2696.74",
            "2226.86",
            7,
            7,
        ),
        (
            "1381",
            "3215",
            "5615615",
            "1850000000",
            "1100000000",
            "3400000000",
            ".11",
            "3239.85",
            "3131.58",
            "2795.67",
            "2147.28",
            0,
            0,
        ),
    ],
)
def test_actual_report_assumptions_isolate_duration_without_assuming_recovery(
    ticker, price, shares, normal, weak, capital, rate, center, one, five, permanent, parity, target
):
    # Fixed 12/25 original-share closes and 12/27 reviewed reports 7079
    # (8b051bc2...) and 1381 (8d64a582...). Hold center K/r, lower C from
    # their adverse cash assumptions; 1381 explicitly removes center growth.
    inputs = _recovery_inputs(price, capital, weak, (1, 5))
    inputs.update(
        ticker=ticker,
        quote_date="2026-12-25",
        as_of="2026-12-27",
        terminal_original_share_equivalent_count=shares,
        buy_fee_bps="30",
        sell_fee_bps="30",
        target_period_d0_return_fraction=".1",
        equity_discount={"annual_fraction": rate, "basis": "reviewed discount assumption"},
    )
    inputs["terms"].update(next_annual_owner_cash=normal, terminal_required_return_fraction=rate)
    result = _calculate(inputs)
    recovery = result["cash_recovery"]
    cases = (
        recovery["immediate_recovery"],
        *recovery["finite_depressed_cash_cases"],
        recovery["permanent_depressed_cash"],
    )
    assert [
        _d(case, "current_d0_value_per_original_share").quantize(Decimal(".01")) for case in cases
    ] == [Decimal(value) for value in (center, one, five, permanent)]
    assert (
        recovery["current_price_parity_d0_duration_limit"]["maximum_complete_depressed_years"]
        == parity
    )
    assert recovery["target_d0_return_duration_limit"]["maximum_complete_depressed_years"] == target
    assert (
        recovery["immediate_recovery"]["terminal_value_per_original_share"]
        == result["base"]["terminal_value_per_original_share"]
    )


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("depressed_annual_owner_cash", "-1"),
        ("depressed_annual_owner_cash", "10"),
        ("depressed_annual_owner_cash", "NaN"),
        ("depressed_years", [1, 1]),
        ("depressed_years", [0]),
        ("depressed_years", ["2"]),
        ("depressed_cash_assumption", " "),
        ("cash_basis", "unrelated accounting cash basis"),
    ],
)
def test_recovery_only_accepts_lower_cash_in_the_existing_basis_and_full_years(field, value):
    inputs = _recovery_inputs()
    inputs["cash_recovery"][field] = value
    with pytest.raises(ValidationError):
        _calculate(inputs)


def test_recovery_requires_zero_perpetual_growth_and_omitting_it_preserves_wire():
    inputs = _recovery_inputs()
    inputs["terms"]["perpetual_growth_fraction"] = ".01"
    with pytest.raises(ValidationError, match="requires explicit zero perpetual growth"):
        _calculate(inputs)
    del inputs["cash_recovery"]
    assert "cash_recovery" not in OwnerCashSensitivityInput.model_validate(inputs).model_dump(
        mode="json"
    )
    assert "cash_recovery" not in _calculate(inputs)


def test_same_local_currency_arithmetic_for_us_and_no_private_report_mutation(tmp_path, capsys):
    raw = _fixture()
    usa = {**deepcopy(raw), "market": "US", "ticker": "DEMO", "currency": "USD"}
    path = tmp_path / "source.json"
    encoded = json.dumps(usa)
    path.write_text(encoded, encoding="utf-8")
    assert investment_judgment.main(["calculate", "--owner-cash-sensitivity", str(path)]) == 0
    got = json.loads(capsys.readouterr().out)
    assert got["currency"] == "USD"
    assert got["base"] == _calculate(raw)["base"]
    assert path.read_text(encoding="utf-8") == encoded
    assert (
        investment_judgment.main(
            [
                "calculate",
                "--owner-cash-sensitivity",
                str(path),
                "--opportunity-fees",
                "unknown.json",
                "30",
                "30",
            ]
        )
        == 2
    )
    assert "supply exactly one" in capsys.readouterr().err


def test_recovery_uses_existing_calculation_entry_point_without_changing_input(tmp_path, capsys):
    raw = _recovery_inputs()
    path = tmp_path / "recovery.json"
    encoded = json.dumps(raw)
    path.write_text(encoded, encoding="utf-8")
    assert investment_judgment.main(["calculate", "--owner-cash-sensitivity", str(path)]) == 0
    assert json.loads(capsys.readouterr().out) == _calculate(raw)
    assert path.read_text(encoding="utf-8") == encoded
