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
        assert _d(base, "terminal_net_capital_required_at_target") == (
            required_terminal * 100 - Decimal(1000) / Decimal(".08")
        )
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


@pytest.mark.parametrize(
    ("market", "currency", "distribution", "target", "expected_minimum", "expected_net_proceeds"),
    [
        ("JP", "JPY", None, ".006", "1.2018", None),
        ("US", "USD", "0", ".006", "1.2018", "100.9018"),
        ("JP", "JPY", "1.2018", ".006", "1.2018", "99.7"),
        ("US", "USD", "200", ".006", "1.2018", "0"),
        ("JP", "JPY", "0", "-.1", "0", "90.27"),
    ],
)
def test_unchanged_price_target_distinguishes_unknown_zero_and_price_floor(
    market, currency, distribution, target, expected_minimum, expected_net_proceeds
):
    inputs = _fixture()
    inputs.update(market=market, currency=currency)
    inputs["target_period_d0_return_fraction"] = target
    d0 = _calculate(inputs)["base"]
    if distribution is not None:
        inputs["conditional_distribution"] = {
            "amount_per_original_share": distribution,
            "eligibility_basis": "explicit receipt assumption, by the same terminal date",
        }
    calculated = _calculate(inputs)
    result = calculated["unchanged_price_target"]
    assert calculated["currency"] == currency
    assert all(calculated["base"][key] == val for key, val in d0.items())
    with localcontext() as ctx:
        ctx.prec = 50
        outlay, sale = Decimal("100.3"), Decimal("99.7")
        assert _d(result, "d0_return_fraction_after_fees") == sale / outlay - 1
        assert _d(result, "minimum_distribution_per_original_share_at_target") == Decimal(
            expected_minimum
        )
        if distribution is None:
            assert "conditional_distribution_return_fraction_after_fees" not in result
            assert "conditional_minimum_terminal_price_per_original_share_at_target" not in result
            assert "conditional_maximum_terminal_price_decline_fraction_at_target" not in result
        else:
            minimum = max(Decimal(0), Decimal(expected_net_proceeds) / Decimal(".997"))
            assert (
                _d(result, "conditional_minimum_terminal_price_per_original_share_at_target")
                == minimum
            )
            assert (
                _d(result, "conditional_maximum_terminal_price_decline_fraction_at_target")
                == 1 - minimum / 100
            )
            assert _d(result, "conditional_distribution_return_fraction_after_fees") == (
                (sale + Decimal(distribution)) / outlay - 1
            )


def test_unchanged_price_target_matches_retained_7079_flat_case_through_cli(tmp_path, capsys):
    # Published 12/27 report 8b051bc2..., original 12/25 quote 2598 JPY, explicit
    # unchanged-price terminal scenario and conditional eligible receipt of 100 JPY.
    inputs = _fixture()
    inputs.update(
        ticker="7079",
        quote_date="2026-12-25",
        as_of="2026-12-27",
        quote_price_per_original_share="2598",
        quote_basis="published original-share close",
        terminal_original_share_equivalent_count="2404852",
        share_basis="published original-share assumptions",
        target_period_d0_return_fraction=".006",
        conditional_distribution={
            "amount_per_original_share": "100",
            "eligibility_basis": "published conditional receipt by 2027 year-end",
        },
    )
    inputs["terms"].update(
        next_annual_owner_cash="650000000",
        terminal_net_capital="2500000000",
        terminal_required_return_fraction=".115",
        perpetual_growth_fraction="0",
    )
    path = tmp_path / "flat-7079.json"
    path.write_text(json.dumps(inputs), encoding="utf-8")
    assert investment_judgment.main(["calculate", "--owner-cash-sensitivity", str(path)]) == 0
    result = json.loads(capsys.readouterr().out)
    flat = result["unchanged_price_target"]
    assert result["currency"] == "JPY"
    assert result["horizon_end"] == "2027-12-31"
    assert _d(flat, "minimum_distribution_per_original_share_at_target") == Decimal("31.222764")
    assert _d(flat, "conditional_distribution_return_fraction_after_fees").quantize(
        Decimal(".0001")
    ) == Decimal(".0324")
    assert _d(flat, "conditional_maximum_terminal_price_decline_fraction_at_target").quantize(
        Decimal(".0001")
    ) == Decimal(".0266")
    assert _d(result["base"], "terminal_value_per_original_share").quantize(
        Decimal(".01")
    ) == Decimal("3389.89")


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
    assert (
        changed["terminal_net_capital_required_at_target"]
        != baseline["terminal_net_capital_required_at_target"]
    )
    inputs["alternatives"] = [_alternative("terminal_required_return_fraction", ".12")]
    alternative = _calculate(inputs)["alternatives"][0]["current_price_parity_d0"]
    assert _d(alternative, "required_business_value") == 11500
    assert _d(alternative, "next_annual_owner_cash_required") == 1150
    assert _d(alternative, "terminal_net_capital_required") == 2000


@pytest.mark.parametrize(
    ("cash", "expected"),
    [("1020", "-140"), ("1006", "0"), ("1000", "60")],
)
def test_period_required_capital_is_signed_and_independent_of_assumed_capital(cash, expected):
    inputs = _fixture()
    inputs.update(
        buy_fee_bps="0",
        sell_fee_bps="0",
        target_period_d0_return_fraction=".006",
        equity_discount={"annual_fraction": ".10", "basis": "fixed equity discount"},
    )
    inputs["terms"].update(
        next_annual_owner_cash=cash,
        terminal_net_capital="0",
        perpetual_growth_fraction="0",
    )
    inputs["alternatives"] = [_alternative("terminal_net_capital", "-100")]
    result = _calculate(inputs)
    base = result["base"]
    required = _d(base, "terminal_net_capital_required_at_target")
    assert required == Decimal(expected)
    assert _d(base["current_price_parity_d0"], "terminal_net_capital_required") > 0
    assert _d(result["alternatives"][0], "terminal_net_capital_required_at_target") == required
    # Replacing K with the signed requirement reaches the same D0 period target.
    inputs["terms"]["terminal_net_capital"] = expected
    assert _d(_calculate(inputs)["base"], "d0_return_fraction_after_fees") == Decimal(".006")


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


@pytest.mark.parametrize(
    ("price", "complete_years"),
    [
        ("999.999999999999999999", 1),
        ("1000", 1),
        ("1000.000000000000000001", 0),
    ],
)
def test_repeating_recovery_terms_preserve_integer_boundary_through_cli(
    tmp_path, capsys, price, complete_years
):
    inputs = _recovery_inputs(price, depressed_cash="10000000", trial_years=(1, 2))
    inputs["terminal_original_share_equivalent_count"] = "1000000"
    inputs["terms"].update(
        next_annual_owner_cash="121000000", terminal_required_return_fraction=".11"
    )
    path = tmp_path / "recovery-repeating.json"
    path.write_text(json.dumps(inputs), encoding="utf-8")
    assert investment_judgment.main(["calculate", "--owner-cash-sensitivity", str(path)]) == 0
    result = json.loads(capsys.readouterr().out)["cash_recovery"]
    limit = result["target_d0_return_duration_limit"]
    assert limit["maximum_complete_depressed_years"] == complete_years
    one, two = result["finite_depressed_cash_cases"]
    assert _d(one, "terminal_value_per_original_share") == Decimal(1000)
    assert _d(two, "terminal_value_per_original_share") < Decimal(price)
    change = _d(one, "d0_return_fraction_after_fees")
    if Decimal(price) == 1000:
        assert _d(limit, "algebraic_depressed_years_limit") == 1
        assert change == 0
        assert _d(one, "target_d0_entry_price_max") == 1000
    elif Decimal(price) < 1000:
        assert change > 0
    else:
        assert change < 0


def test_recovery_exact_boundary_with_other_rate_fees_and_current_discount():
    inputs = _recovery_inputs("940", depressed_cash="1", trial_years=(1, 2))
    inputs["terms"].update(next_annual_owner_cash="162", terminal_required_return_fraction=".15")
    recovery = _calculate(inputs)["cash_recovery"]
    assert recovery["target_d0_return_duration_limit"]["maximum_complete_depressed_years"] == 1
    assert (
        _d(recovery["finite_depressed_cash_cases"][0], "terminal_value_per_original_share") == 940
    )

    inputs = _recovery_inputs("997", capital="3", depressed_cash="10", trial_years=(1, 2))
    inputs["terms"].update(next_annual_owner_cash="121", terminal_required_return_fraction=".11")
    inputs.update(buy_fee_bps="30", sell_fee_bps="30")
    recovery = _calculate(inputs)["cash_recovery"]
    limit = recovery["target_d0_return_duration_limit"]
    assert limit["maximum_complete_depressed_years"] == 1
    assert _d(limit, "algebraic_depressed_years_limit") == 1
    one = recovery["finite_depressed_cash_cases"][0]
    assert _d(one, "terminal_value_per_original_share") == 1003
    assert _d(one, "d0_return_fraction_after_fees") == 0
    assert _d(one, "target_d0_entry_price_max") == 997

    inputs["quote_price_per_original_share"] = "800"
    inputs["terms"]["terminal_net_capital"] = "0"
    inputs["equity_discount"] = {"annual_fraction": ".25", "basis": "exact one-year discount"}
    recovery = _calculate(inputs)["cash_recovery"]
    parity = recovery["current_price_parity_d0_duration_limit"]
    assert parity["maximum_complete_depressed_years"] == 1
    assert _d(parity, "algebraic_depressed_years_limit") == 1
    one = recovery["finite_depressed_cash_cases"][0]
    assert _d(one, "current_d0_value_per_original_share") == 800
    assert _d(one, "current_d0_value_difference_per_original_share") == 0
    assert _d(one, "d0_return_fraction_after_fees") > 0


def test_very_long_recovery_limit_and_residual_sign_do_not_expand_giant_powers():
    # r=10^-18; the zero-equity crossing solves (1+r)^L=2. The target
    # uses an additional 0.5 per-share hurdle and falls in the same integer year.
    # ln(2) / ln(1+10^-18) is between 309.76 and 309.77 beyond 693147180559945000,
    # and the positive 0.5 equity hurdle subtracts just under half a year.
    year = 693147180559945309
    inputs = _recovery_inputs(
        ".5", capital="-1000000000000000000", depressed_cash="0", trial_years=(year, year + 1)
    )
    inputs["terms"].update(
        next_annual_owner_cash="2", terminal_required_return_fraction=".000000000000000001"
    )
    recovery = _calculate(inputs)["cash_recovery"]
    limit = recovery["target_d0_return_duration_limit"]
    assert limit["maximum_complete_depressed_years"] == year
    one, two = recovery["finite_depressed_cash_cases"]
    assert Decimal(".7") < _d(one, "terminal_value_per_original_share") < Decimal(".8")
    assert _d(one, "d0_return_fraction_after_fees") > 0
    assert two["unavailable_reason"] == "negative_residual_equity"


def test_recovery_starts_mature_growth_after_flat_depressed_years_without_catchup():
    inputs = _recovery_inputs("4")
    inputs["terms"]["perpetual_growth_fraction"] = ".2"
    result = _calculate(inputs)
    recovery = result["cash_recovery"]
    assert _d(recovery["immediate_recovery"], "terminal_value_per_original_share") == Decimal(
        "12.5"
    )
    assert _d(recovery["permanent_depressed_cash"], "terminal_value_per_original_share") == 2
    assert [
        _d(case, "terminal_value_per_original_share")
        for case in recovery["finite_depressed_cash_cases"]
    ] == [Decimal("7.25"), Decimal("4.625"), Decimal("3.3125"), Decimal("2.65625")]
    assert recovery["target_d0_return_duration_limit"]["maximum_complete_depressed_years"] == 2
    assert (
        recovery["immediate_recovery"]["terminal_value_per_original_share"]
        == result["base"]["terminal_value_per_original_share"]
    )


def test_3916_temporary_depression_with_mature_growth_changes_hurdle(tmp_path, capsys):
    # Fixed 12/28 JPX regular close; Q1 ordinary shares plus completed RS disposal.
    # The FY owner cash after reinvestment and the surplus and rates are assumptions,
    # not a new report or an actual future outcome.
    inputs = _recovery_inputs(
        price="1221", capital="2500000000", depressed_cash="2000000000", trial_years=(1, 2, 3)
    )
    inputs.update(
        ticker="3916",
        quote_date="2026-12-28",
        as_of="2026-12-29",
        terminal_original_share_equivalent_count="29500691",
        buy_fee_bps="30",
        sell_fee_bps="30",
        target_period_d0_return_fraction=".00595",
        equity_discount={"annual_fraction": ".08", "basis": "separate current-price sensitivity"},
        conditional_distribution={
            "amount_per_original_share": "21",
            "eligibility_basis": "conditional June 2027 entitlement; not included in K",
        },
    )
    inputs["terms"].update(
        next_annual_owner_cash="2350000000",
        terminal_required_return_fraction=".085",
        perpetual_growth_fraction=".02",
        cash_basis="FY2025/26 statutory owner cash after investment and working capital adjustment",
        growth_basis="hypothetical maturity growth after the low years, no catch-up",
    )
    source = tmp_path / "research.json"
    content = json.dumps(inputs)
    source.write_text(content, encoding="utf-8")
    assert investment_judgment.main(["calculate", "--owner-cash-sensitivity", str(source)]) == 0
    assert source.read_text(encoding="utf-8") == content
    result = json.loads(capsys.readouterr().out)
    recovery = result["cash_recovery"]
    with localcontext() as ctx:
        ctx.prec = 50
        r, g = Decimal(".085"), Decimal(".02")
        c, low, k = map(Decimal, ("2350000000", "2000000000", "2500000000"))
        n, p = Decimal("29500691"), Decimal("1221")
        buy, sell = Decimal("1.003"), Decimal(".997")
        for years, case in enumerate(recovery["finite_depressed_cash_cases"], start=1):
            # Direct discounted annual cash sum; no geometric interpolation oracle,
            # no additional capital and no compounding during low years.
            terminal = (
                k
                + sum(low / (1 + r) ** year for year in range(1, years + 1))
                + c / (r - g) / (1 + r) ** years
            ) / n
            assert _d(case, "terminal_value_per_original_share").quantize(
                Decimal(".000001")
            ) == terminal.quantize(Decimal(".000001"))
            assert _d(case, "d0_return_fraction_after_fees").quantize(Decimal(".000001")) == (
                terminal * sell / (p * buy) - 1
            ).quantize(Decimal(".000001"))
            assert _d(case, "conditional_distribution_return_fraction_after_fees").quantize(
                Decimal(".000001")
            ) == ((terminal * sell + 21) / (p * buy) - 1).quantize(Decimal(".000001"))
    cases = recovery["finite_depressed_cash_cases"]
    assert _d(cases[1], "d0_return_fraction_after_fees") > Decimal(".00595")
    assert _d(cases[2], "d0_return_fraction_after_fees") < Decimal(".00595")
    assert recovery["target_d0_return_duration_limit"]["maximum_complete_depressed_years"] == 2
    assert recovery["current_price_parity_d0_duration_limit"]["state"] == (
        "even_immediate_recovery_misses_hurdle"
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


def _funded_temporary_loss(inputs):
    inputs["cash_recovery"]["temporary_cash_funding_assumption"] = (
        "synthetic funded by issuer resources on the same interest, cash and share basis"
    )
    return inputs


def test_temporary_negative_cash_can_reverse_finite_recovery_hurdles(tmp_path, capsys):
    # Synthetic annual owner-cash loss, not a permanent negative value or an
    # assumption about an actual financing facility. Restore C without catch-up.
    zero = _recovery_inputs("2", depressed_cash="0", trial_years=(1, 2, 3))
    zero["terms"]["perpetual_growth_fraction"] = ".2"
    zero.update(
        buy_fee_bps="30",
        sell_fee_bps="30",
        target_period_d0_return_fraction=".006",
        equity_discount={"annual_fraction": ".2", "basis": "synthetic discount"},
        conditional_distribution={
            "amount_per_original_share": ".5",
            "eligibility_basis": "synthetic pre-horizon distribution outside terminal capital",
        },
    )
    negative = _funded_temporary_loss(deepcopy(zero))
    negative["cash_recovery"]["depressed_annual_owner_cash"] = "-2"
    path = tmp_path / "temporary-loss.json"
    content = json.dumps(negative)
    path.write_text(content, encoding="utf-8")
    assert investment_judgment.main(["calculate", "--owner-cash-sensitivity", str(path)]) == 0
    assert path.read_text(encoding="utf-8") == content
    result = json.loads(capsys.readouterr().out)
    zero_result = _calculate(zero)
    assert {k: v for k, v in result.items() if k != "cash_recovery"} == {
        k: v for k, v in zero_result.items() if k != "cash_recovery"
    }
    years = result["cash_recovery"]
    old = zero_result["cash_recovery"]
    assert "temporary_cash_funding_assumption" not in old
    assert "nominal_temporary_cash_funding_need" not in old["immediate_recovery"]
    assert (
        years["temporary_cash_funding_assumption"]
        == negative["cash_recovery"]["temporary_cash_funding_assumption"]
    )
    immediate = years["immediate_recovery"]
    assert _d(immediate, "terminal_value_per_original_share") == Decimal("12.5")
    assert _d(immediate, "nominal_temporary_cash_funding_need") == 0
    with localcontext() as ctx:
        ctx.prec = 50
        for n, case in enumerate(years["finite_depressed_cash_cases"][:2], start=1):
            # Independent sum of annual outflows plus delayed mature value.
            terminal = sum(Decimal(-2) / Decimal(2) ** i for i in range(1, n + 1)) + (
                Decimal(10) / Decimal(".8") / Decimal(2) ** n
            )
            assert _d(case, "nominal_temporary_cash_funding_need") == 2 * n
            assert _d(case, "terminal_value_per_original_share") == terminal
            assert _d(case, "d0_return_fraction_after_fees") == (
                terminal * Decimal(".997") / Decimal("2.006") - 1
            )
            assert _d(case, "conditional_distribution_return_fraction_after_fees") == (
                (terminal * Decimal(".997") + Decimal(".5")) / Decimal("2.006") - 1
            )
    assert _d(old["finite_depressed_cash_cases"][1], "current_d0_value_per_original_share") > 2
    assert _d(years["finite_depressed_cash_cases"][1], "current_d0_value_per_original_share") < 2
    for key in ("target_d0_return_duration_limit", "current_price_parity_d0_duration_limit"):
        assert old[key]["maximum_complete_depressed_years"] == 2
        assert years[key]["maximum_complete_depressed_years"] == 1
    loss = years["finite_depressed_cash_cases"][2]
    assert loss == {
        "depressed_years_after_horizon": 3,
        "nominal_temporary_cash_funding_need": "6",
        "unavailable_reason": "negative_residual_equity",
    }
    assert years["permanent_depressed_cash"] == {
        "depressed_years_after_horizon": None,
        "unavailable_reason": "negative_cash_perpetuity_not_supported",
    }


def test_temporary_negative_cash_preserves_exact_zero_and_conditional_unbounded_hurdle():
    inputs = _funded_temporary_loss(_recovery_inputs("1", "-1", "-2", (2, 3)))
    recovery = _calculate(inputs)["cash_recovery"]
    zero = recovery["finite_depressed_cash_cases"][0]
    assert _d(zero, "nominal_temporary_cash_funding_need") == 4
    assert _d(zero, "terminal_value_per_original_share") == 0
    assert _d(zero, "d0_return_fraction_after_fees") == -1
    assert recovery["finite_depressed_cash_cases"][1]["unavailable_reason"] == (
        "negative_residual_equity"
    )
    assert recovery["target_d0_return_duration_limit"]["maximum_complete_depressed_years"] == 1

    # Positive mathematical asymptote exactly equals the hurdle, but no
    # indefinite negative cash value or proof of indefinite financing is output.
    funded = _funded_temporary_loss(_recovery_inputs("2", "4", "-2", (1, 100)))
    result = _calculate(funded)["cash_recovery"]
    assert result["target_d0_return_duration_limit"]["state"] == (
        "all_finite_depressed_years_meet_hurdle_if_funded"
    )
    assert result["target_d0_return_duration_limit"]["maximum_complete_depressed_years"] is None
    assert result["target_d0_return_duration_limit"]["algebraic_depressed_years_limit"] is None
    assert result["permanent_depressed_cash"] == {
        "depressed_years_after_horizon": None,
        "unavailable_reason": "negative_cash_perpetuity_not_supported",
    }
    assert (
        _d(result["finite_depressed_cash_cases"][1], "nominal_temporary_cash_funding_need") == 200
    )
    funded["quote_price_per_original_share"] = "15"
    limit = _calculate(funded)["cash_recovery"]["target_d0_return_duration_limit"]
    assert limit["state"] == "even_immediate_recovery_misses_hurdle"
    assert limit["maximum_complete_depressed_years"] is None


@pytest.mark.parametrize(
    ("funding", "years"),
    [(None, [1]), (" ", [1]), ("hypothetical funding", []), ("hypothetical funding", [-1])],
)
def test_temporary_negative_cash_requires_explicit_finite_funded_path(funding, years):
    inputs = _recovery_inputs(depressed_cash="-2", trial_years=years)
    if funding is not None:
        inputs["cash_recovery"]["temporary_cash_funding_assumption"] = funding
    with pytest.raises(ValidationError):
        _calculate(inputs)


def test_temporary_cash_funding_assumption_requires_negative_cash():
    inputs = _funded_temporary_loss(_recovery_inputs(depressed_cash="0"))
    with pytest.raises(ValidationError, match="requires negative depressed cash"):
        _calculate(inputs)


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


def test_recovery_rejects_recovered_value_below_permanent_and_omitting_it_preserves_wire():
    # Annual recovery raises C from 9 to 10, but the declining perpetuity would be worth less.
    inputs = _recovery_inputs(depressed_cash="9")
    inputs["terms"]["perpetual_growth_fraction"] = "-.2"
    with pytest.raises(ValidationError, match="recovered cash value must not be below"):
        _calculate(inputs)
    del inputs["cash_recovery"]
    assert "cash_recovery" not in OwnerCashSensitivityInput.model_validate(inputs).model_dump(
        mode="json"
    )
    assert "cash_recovery" not in _calculate(inputs)


@pytest.mark.parametrize(
    ("price", "capital", "expected_value", "state"),
    [
        ("8", "0", 8, "permanent_cash_meets_hurdle"),
        ("8.001", "0", 8, "even_immediate_recovery_misses_hurdle"),
        ("4", "-8", 0, "even_immediate_recovery_misses_hurdle"),
    ],
)
def test_recovery_equal_endpoint_values_have_no_finite_duration_limit(
    price, capital, expected_value, state
):
    inputs = _recovery_inputs(price, capital=capital, depressed_cash="8")
    inputs["terms"]["perpetual_growth_fraction"] = "-.25"
    # With r=1, C/(r-g)=10/1.25=Cw/r=8. K can make both endpoints zero.
    recovery = _calculate(inputs)["cash_recovery"]
    cases = [
        recovery["immediate_recovery"],
        *recovery["finite_depressed_cash_cases"],
        recovery["permanent_depressed_cash"],
    ]
    assert {_d(case, "terminal_value_per_original_share") for case in cases} == {expected_value}
    limit = recovery["target_d0_return_duration_limit"]
    assert limit["state"] == state
    assert limit["maximum_complete_depressed_years"] is None
    assert limit["algebraic_depressed_years_limit"] is None


def test_negative_mature_growth_retains_zero_depressed_cash_case():
    inputs = _recovery_inputs("4", depressed_cash="0")
    inputs["terms"]["perpetual_growth_fraction"] = "-.25"
    recovery = _calculate(inputs)["cash_recovery"]
    assert _d(recovery["immediate_recovery"], "terminal_value_per_original_share") == 8
    assert _d(recovery["permanent_depressed_cash"], "terminal_value_per_original_share") == 0
    assert _d(recovery["finite_depressed_cash_cases"][0], "terminal_value_per_original_share") == 4
    limit = recovery["target_d0_return_duration_limit"]
    assert limit["state"] == "finite_cash_duration_limit"
    assert limit["maximum_complete_depressed_years"] == 1


def test_bbwi_declining_maturity_has_monotonic_recovery_duration(tmp_path, capsys):
    # Existing 12/25 public report: C425m, K-444m, r11.5%, g-0.5%, shares 197,824,759.
    # Isolate its recession C350m at fixed center terms, not a new valuation or forecast.
    inputs = _recovery_inputs(
        price="13.55",
        capital="-444000000",
        depressed_cash="350000000",
        trial_years=(1, 2, 3, 5, 12, 13),
    )
    inputs.update(
        market="US",
        ticker="BBWI",
        currency="USD",
        quote_date="2026-12-24",
        as_of="2026-12-25",
        terminal_original_share_equivalent_count="197824759",
        buy_fee_bps="59.5",
        sell_fee_bps="59.5",
        target_period_d0_return_fraction=".006",
        equity_discount={"annual_fraction": ".115", "basis": "same report current discount"},
    )
    inputs["terms"].update(
        next_annual_owner_cash="425000000",
        terminal_required_return_fraction=".115",
        perpetual_growth_fraction="-.005",
        growth_basis="reviewed mature decline assumption",
    )
    path = tmp_path / "bbwi.json"
    original = json.dumps(inputs)
    path.write_text(original, encoding="utf-8")
    assert investment_judgment.main(["calculate", "--owner-cash-sensitivity", str(path)]) == 0
    assert path.read_text(encoding="utf-8") == original
    result = json.loads(capsys.readouterr().out)
    recovery = result["cash_recovery"]
    assert _d(result["base"], "terminal_value_per_original_share").quantize(
        Decimal(".0001")
    ) == Decimal("15.6586")
    assert _d(result["base"], "current_d0_value_per_original_share").quantize(
        Decimal(".0001")
    ) == Decimal("14.0185")
    with localcontext() as ctx:
        ctx.prec = 50
        r, g, c, low, k, shares = map(
            Decimal, (".115", "-.005", "425000000", "350000000", "-444000000", "197824759")
        )
        terminal_values = []
        for years, case in zip(
            inputs["cash_recovery"]["depressed_years"],
            recovery["finite_depressed_cash_cases"],
            strict=True,
        ):
            # Direct discounted explicit cash sequence with mature decline after recovery.
            expected = (
                k
                + sum(low / (1 + r) ** year for year in range(1, years + 1))
                + c / (r - g) / (1 + r) ** years
            ) / shares
            terminal = _d(case, "terminal_value_per_original_share")
            assert terminal.quantize(Decimal(".0000001")) == expected.quantize(Decimal(".0000001"))
            terminal_values.append(terminal)
        assert terminal_values == sorted(terminal_values, reverse=True)
    assert recovery["target_d0_return_duration_limit"]["maximum_complete_depressed_years"] == 12
    assert (
        recovery["current_price_parity_d0_duration_limit"]["maximum_complete_depressed_years"] == 2
    )
    cases = {
        case["depressed_years_after_horizon"]: case
        for case in recovery["finite_depressed_cash_cases"]
    }
    assert (
        _d(cases[12], "d0_return_fraction_after_fees")
        >= Decimal(".006")
        > _d(cases[13], "d0_return_fraction_after_fees")
    )
    assert (
        _d(cases[2], "current_d0_value_per_original_share")
        >= Decimal("13.55")
        > _d(cases[3], "current_d0_value_per_original_share")
    )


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


def _finite_growth_inputs():
    inputs = _fixture()
    inputs.update(
        quote_price_per_original_share="40",
        terminal_original_share_equivalent_count="1",
        buy_fee_bps="0",
        sell_fee_bps="0",
        target_period_d0_return_fraction="0",
        finite_growth={
            "starting_annual_owner_cash": "10",
            "starting_cash_assumption": "same sustained ordinary cash scope at the horizon",
            "high_growth_fraction": "1",
            "high_growth_years": 3,
            "high_growth_basis": "hypothetical finite higher growth after required reinvestment",
        },
    )
    inputs["terms"].update(
        next_annual_owner_cash="10",
        terminal_net_capital="0",
        terminal_required_return_fraction="1",
        perpetual_growth_fraction="0",
    )
    return inputs


def _independent_growth_value(cash, high, duration, rate, mature, capital=Decimal(0)):
    # Direct cash payments and a mature continuation, independently of the
    # production geometric factor and its inverse.
    return (
        capital
        + sum(cash * (1 + high) ** year / (1 + rate) ** year for year in range(1, duration + 1))
        + cash * (1 + high) ** duration * (1 + mature) / (rate - mature) / (1 + rate) ** duration
    )


def test_finite_growth_q_equal_one_and_mature_only_boundary():
    inputs = _finite_growth_inputs()
    result = _calculate(inputs)
    finite = result["finite_growth"]
    assert _d(finite, "terminal_value_per_original_share") == 40
    assert _d(finite, "d0_return_fraction_after_fees") == 0
    hurdle = finite["target_d0_hurdle"]
    assert _d(hurdle, "starting_annual_owner_cash_required") == 10
    assert abs(_d(hurdle, "high_growth_required_fraction") - 1) < Decimal("1e-45")
    assert hurdle["growth_hurdle_state"] == "finite_higher_growth_required"
    assert "current_price_parity_d0" not in finite
    unchanged = deepcopy(inputs)
    del unchanged["finite_growth"]
    assert {k: v for k, v in result.items() if k != "finite_growth"} == _calculate(unchanged)
    # C0 and the original base's next annual C1 are separate. Equal growth
    # reproduces base maturity only if the author explicitly converts C1.
    inputs["terms"].update(
        terminal_required_return_fraction=".10",
        perpetual_growth_fraction=".02",
        next_annual_owner_cash="10.2",
    )
    inputs["finite_growth"]["high_growth_fraction"] = ".02"
    inputs["quote_price_per_original_share"] = "127.5"
    result = _calculate(inputs)
    finite = result["finite_growth"]
    assert (
        _d(finite, "terminal_value_per_original_share")
        == _d(result["base"], "terminal_value_per_original_share")
        == Decimal("127.5")
    )
    assert finite["target_d0_hurdle"]["growth_hurdle_state"] == "mature_growth_meets_hurdle"
    assert _d(finite["target_d0_hurdle"], "high_growth_required_fraction") == Decimal(".02")
    inputs["quote_price_per_original_share"] = "127.500000000000000001"
    hurdle = _calculate(inputs)["finite_growth"]["target_d0_hurdle"]
    assert hurdle["growth_hurdle_state"] == "finite_higher_growth_required"
    assert _d(hurdle, "high_growth_required_fraction") > Decimal(".02")


@pytest.mark.parametrize("high", [".999999999999999999", "1", "1.000000000000000001"])
def test_finite_growth_near_equal_rate_has_stable_arithmetic(high):
    inputs = _finite_growth_inputs()
    inputs["finite_growth"].update(high_growth_fraction=high, high_growth_years=9)
    result = _calculate(inputs)["finite_growth"]
    with localcontext() as ctx:
        ctx.prec = 50
        expected = _independent_growth_value(Decimal(10), Decimal(high), 9, Decimal(1), Decimal(0))
        assert abs(_d(result, "terminal_value_per_original_share") - expected) < Decimal("1e-45")


def test_finite_growth_keeps_current_parity_target_and_distribution_separate():
    inputs = _finite_growth_inputs()
    inputs["equity_discount"] = {"annual_fraction": ".5", "basis": "independent present discount"}
    before = _calculate(inputs)["finite_growth"]
    inputs.update(
        buy_fee_bps="100",
        sell_fee_bps="200",
        target_period_d0_return_fraction=".1",
        conditional_distribution={
            "amount_per_original_share": "1",
            "eligibility_basis": "separate eligible receipt",
        },
    )
    after = _calculate(inputs)["finite_growth"]
    assert after["current_price_parity_d0"] == before["current_price_parity_d0"]
    assert after["target_d0_hurdle"] != before["target_d0_hurdle"]
    with localcontext() as ctx:
        ctx.prec = 50
        assert (
            _d(after, "d0_return_fraction_after_fees")
            == Decimal(40) * Decimal(".98") / Decimal("40.4") - 1
        )
        assert (
            _d(after, "conditional_distribution_return_fraction_after_fees")
            == (Decimal(40) * Decimal(".98") + 1) / Decimal("40.4") - 1
        )
        for hurdle in (after["target_d0_hurdle"], after["current_price_parity_d0"]):
            h = _d(hurdle, "high_growth_required_fraction")
            want = _d(hurdle, "required_terminal_value_per_original_share")
            from_h = _independent_growth_value(Decimal(10), h, 3, Decimal(1), Decimal(0))
            from_cash = _independent_growth_value(
                _d(hurdle, "starting_annual_owner_cash_required"),
                Decimal(1),
                3,
                Decimal(1),
                Decimal(0),
            )
            assert abs(from_h - want) < Decimal("1e-44")
            assert abs(from_cash - want) < Decimal("1e-44")


@pytest.mark.parametrize("capital", ["40", "41"])
def test_finite_growth_capital_can_cover_hurdle_without_inventing_growth(capital):
    inputs = _finite_growth_inputs()
    inputs["terms"]["terminal_net_capital"] = capital
    hurdle = _calculate(inputs)["finite_growth"]["target_d0_hurdle"]
    assert _d(hurdle, "starting_annual_owner_cash_required") == (40 - Decimal(capital)) / 4
    assert hurdle["high_growth_required_fraction"] is None
    assert hurdle["growth_hurdle_state"] == "assumed_net_capital_covers_hurdle"


def test_finite_growth_negative_residual_and_zero_are_not_the_same():
    inputs = _finite_growth_inputs()
    # The independent base case remains valid even when finite growth has
    # insufficient cash to cover the same one-time reserve.
    inputs["terms"].update(next_annual_owner_cash="100", terminal_net_capital="-40")
    zero = _calculate(inputs)["finite_growth"]
    assert _d(zero, "terminal_value_per_original_share") == 0
    assert _d(zero, "d0_return_fraction_after_fees") == -1
    inputs["terms"]["terminal_net_capital"] = "-41"
    negative = _calculate(inputs)["finite_growth"]
    assert negative["unavailable_reason"] == "negative_residual_equity"
    assert "terminal_value_per_original_share" not in negative
    assert _d(negative["target_d0_hurdle"], "starting_annual_owner_cash_required") > 10


def test_finite_growth_has_no_artificial_rate_or_duration_grid():
    inputs = _finite_growth_inputs()
    inputs["finite_growth"]["high_growth_years"] = 3000
    inputs["quote_price_per_original_share"] = "30010"
    finite = _calculate(inputs)["finite_growth"]
    assert _d(finite, "terminal_value_per_original_share") == 30010
    assert abs(_d(finite["target_d0_hurdle"], "high_growth_required_fraction") - 1) < Decimal(
        "1e-45"
    )
    inputs["finite_growth"]["high_growth_years"] = 1
    inputs["quote_price_per_original_share"] = "1010"
    hurdle = _calculate(inputs)["finite_growth"]["target_d0_hurdle"]
    assert abs(_d(hurdle, "high_growth_required_fraction") - 100) < Decimal("1e-44")


@pytest.mark.parametrize(
    ("ticker", "price", "shares", "cash", "terminal", "d0_pct", "required_cash_m"),
    [
        ("SNPS", "425.73", "190288762", "2217324000", "399.21", "-6.79", "2616.75"),
        ("SNPS", "425.73", "190288762", "2700000000", "486.11", "13.50", "2616.75"),
        ("KEYS", "307.63", "170360410", "1700000000", "341.87", "10.47", "1692.83"),
        ("AVGO", "398.38", "4783976303", "45281000000", "324.27", "-19.09", "61560.42"),
    ],
)
def test_finite_growth_actual_fixed_quote_conditions_not_forecasts(
    ticker, price, shares, cash, terminal, d0_pct, required_cash_m
):
    # Fixed 2026-12-24 raw SIP close; dated N from exact SEC 10-K cover/DEI.
    # SNPS 0000883241-26-000027: adjusted cash 2.217324bn is a conditional
    # normalization, 2.7bn strong scenario. KEYS accession 0001601046-26-000049:
    # 1.7bn strong scenario needs growth and the increased capex without
    # double counting. AVGO reported after-PPE 45.281bn is only a stress proxy
    # even under the favorable assumption, not actual owner cash.
    inputs = _finite_growth_inputs()
    inputs.update(
        market="US",
        currency="USD",
        ticker=ticker,
        quote_date="2026-12-24",
        as_of="2026-12-27",
        quote_price_per_original_share=price,
        terminal_original_share_equivalent_count=shares,
        buy_fee_bps="30",
        sell_fee_bps="30",
        target_period_d0_return_fraction=".10",
    )
    inputs["terms"].update(
        next_annual_owner_cash=str(Decimal(cash) * Decimal("1.03")),
        terminal_required_return_fraction=".08",
        perpetual_growth_fraction=".03",
    )
    inputs["finite_growth"].update(
        starting_annual_owner_cash=cash,
        high_growth_fraction=".15",
        high_growth_years=5,
    )
    finite = _calculate(inputs)["finite_growth"]
    assert _d(finite, "terminal_value_per_original_share").quantize(Decimal(".01")) == Decimal(
        terminal
    )
    assert (_d(finite, "d0_return_fraction_after_fees") * 100).quantize(Decimal(".01")) == Decimal(
        d0_pct
    )
    hurdle = finite["target_d0_hurdle"]
    assert (_d(hurdle, "starting_annual_owner_cash_required") / 10**6).quantize(
        Decimal(".01")
    ) == Decimal(required_cash_m)
    with localcontext() as ctx:
        ctx.prec = 50
        value = _independent_growth_value(
            Decimal(cash),
            _d(hurdle, "high_growth_required_fraction"),
            5,
            Decimal(".08"),
            Decimal(".03"),
        ) / Decimal(shares)
        assert abs(value - _d(hurdle, "required_terminal_value_per_original_share")) < Decimal(
            "1e-42"
        )


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("starting_annual_owner_cash", "0"),
        ("starting_annual_owner_cash", "NaN"),
        ("starting_cash_assumption", " "),
        ("high_growth_basis", " "),
        ("high_growth_fraction", "-.01"),
        ("high_growth_years", 0),
        ("high_growth_years", "3"),
        ("cash_basis", "unrelated cash scope"),
    ],
)
def test_finite_growth_validates_explicit_cash_basis_and_growth_duration(field, value):
    inputs = _finite_growth_inputs()
    inputs["finite_growth"][field] = value
    with pytest.raises(ValidationError):
        _calculate(inputs)


def test_finite_growth_and_recovery_are_independent_optional_paths(tmp_path, capsys):
    raw = _recovery_inputs()
    base = _calculate(raw)
    assert "finite_growth" not in OwnerCashSensitivityInput.model_validate(raw).model_dump(
        mode="json"
    )
    assert "finite_growth" not in base
    raw["finite_growth"] = _finite_growth_inputs()["finite_growth"]
    with pytest.raises(ValidationError, match="separate cash paths"):
        _calculate(raw)
    del raw["cash_recovery"]
    path = tmp_path / "finite-growth.json"
    encoded = json.dumps(raw)
    path.write_text(encoded, encoding="utf-8")
    assert investment_judgment.main(["calculate", "--owner-cash-sensitivity", str(path)]) == 0
    assert json.loads(capsys.readouterr().out) == _calculate(raw)
    assert path.read_text(encoding="utf-8") == encoded


@pytest.mark.parametrize(
    (
        "ticker",
        "price",
        "shares",
        "capital",
        "mature",
        "as_of",
        "old_terminal",
        "high",
        "new_terminal",
    ),
    [
        ("4495", "1842", "4933729", "650000000", ".02", "2026-12-27", "2158.61", ".064", "2218.32"),
        ("4380", "632", "9780728", "1600000000", ".015", "2026-12-26", "717.17", ".05", "736.88"),
    ],
)
def test_reviewed_jp_first_post_horizon_cash_conversion_is_explicit_before_finite_growth(
    ticker, price, shares, capital, mature, as_of, old_terminal, high, new_terminal
):
    # Existing public reports: 4495 46f37f01... and 4380 2026-12-26; use
    # their actual first post-horizon annual C1, not a new historical C0 fact.
    with localcontext() as ctx:
        ctx.prec = 50
        c1 = (
            Decimal("850000000")
            if ticker == "4495"
            else Decimal("480000000") * (Decimal("1.015") ** (Decimal(370) / 365))
        )
        c1 = c1.quantize(Decimal("1e-18"))
        c0 = (c1 / (1 + Decimal(mature))).quantize(Decimal("1e-18"))
    inputs = _finite_growth_inputs()
    inputs.update(
        ticker=ticker,
        quote_date="2026-12-25",
        as_of=as_of,
        quote_price_per_original_share=price,
        terminal_original_share_equivalent_count=shares,
        buy_fee_bps="30",
        sell_fee_bps="30",
        target_period_d0_return_fraction=".10",
    )
    inputs["terms"].update(
        next_annual_owner_cash=str(c1),
        terminal_net_capital=capital,
        terminal_required_return_fraction=".105",
        perpetual_growth_fraction=mature,
    )
    inputs["finite_growth"].update(
        starting_annual_owner_cash=str(c0),
        high_growth_fraction=mature,
        high_growth_years=5,
        starting_cash_assumption="explicit mature-path conversion C1/(1+g), not a new observed cash fact",
    )
    result = _calculate(inputs)
    assert _d(result["base"], "terminal_value_per_original_share").quantize(
        Decimal(".01")
    ) == Decimal(old_terminal)
    assert _d(result["finite_growth"], "terminal_value_per_original_share").quantize(
        Decimal(".01")
    ) == Decimal(old_terminal)
    unchanged = deepcopy(inputs)
    del unchanged["finite_growth"]
    assert {k: v for k, v in result.items() if k != "finite_growth"} == _calculate(unchanged)
    # The growth cases are authored sensitivities: operating income targets or
    # normalized past cash do not prove future ordinary-shareholder cash growth.
    inputs["terms"]["perpetual_growth_fraction"] = "0"
    inputs["finite_growth"]["high_growth_fraction"] = high
    finite = _calculate(inputs)["finite_growth"]
    assert _d(finite, "terminal_value_per_original_share").quantize(Decimal(".01")) == Decimal(
        new_terminal
    )


def test_finite_growth_compares_a_finite_flat_period_with_mature_decline():
    inputs = _finite_growth_inputs()
    inputs["terms"]["perpetual_growth_fraction"] = "-.2"
    inputs["finite_growth"].update(high_growth_fraction="0", high_growth_years=1)
    finite = _calculate(inputs)["finite_growth"]
    with localcontext() as ctx:
        ctx.prec = 50
        expected = _independent_growth_value(Decimal(10), Decimal(0), 1, Decimal(1), Decimal("-.2"))
        assert abs(_d(finite, "terminal_value_per_original_share") - expected) < Decimal("1e-45")
