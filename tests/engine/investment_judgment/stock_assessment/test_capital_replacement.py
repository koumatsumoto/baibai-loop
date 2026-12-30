"""A conditional comparison of hypothetical capital uses, not order or account data."""

import json
import socket
import sqlite3
from copy import deepcopy
from decimal import Decimal

import pytest

from baibai_engine.cli.assessment_calculation import main
from baibai_engine.investment_judgment.stock_assessment.capital_replacement import (
    CapitalReplacementInput,
    HoldingCashInput,
    calculate_capital_replacement,
    calculate_holding_cash,
)
from baibai_engine.opportunities.model import OpportunityAssessment, ReviewedOpportunity


@pytest.fixture(autouse=True)
def forbid_database_and_network(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("capital comparison must not connect to a database or network")

    monkeypatch.setattr(sqlite3, "connect", forbidden)
    monkeypatch.setattr(socket, "socket", forbidden)


def _reviewed(ticker, quote, cases, **overrides):
    # Synthetic signed-shaped fixtures; not production reviews or recommendations.
    payload = {
        "market": "JP",
        "currency": "JPY",
        "ticker": ticker,
        "share_class": "ordinary",
        "as_of": "2026-12-27",
        "quote_date": "2026-12-25",
        "quote_price": quote,
        "horizon_end": "2027-12-31",
        "author": "fixture-author",
        "conclusion": "undetermined",
        "rationale": "fixture",
        "countercase": "fixture",
        "revisit_when": "fixture",
        "evidence": [{"label": "fixture"}],
        "scenarios": [
            {"label": label, "terminal_value": terminal, "distributions": dividend}
            for label, terminal, dividend in cases
        ],
    }
    payload.update(overrides)
    assessment = OpportunityAssessment.model_validate(payload)
    return ReviewedOpportunity.model_validate(
        {
            "assessment": assessment,
            "review": {
                "assessment_sha256": assessment.digest(),
                "reviewer": "fixture-reviewer",
                "reviewed_at": "2026-12-27T08:33:00Z",
            },
        }
    )


def _terms(**overrides):
    payload = {
        "holding_reviewed": "old.json",
        "replacement_reviewed": "new.json",
        "comparison_known_at": "2026-12-27T09:00:00Z",
        "holding_quantity": 100,
        "replacement_quantity": 100,
        "replacement_lot_size": 100,
        "additional_cash": "100000",
        "sell_now_bps": "30",
        "replacement_buy_bps": "30",
        "terminal_sale_bps": "30",
        "scenario_pairs": [
            {
                "holding_label": "Old ongoing",
                "replacement_label": "New ongoing",
                "comparison_basis": "Author-selected conditions, not a joint realization",
                "conditional_distributions": {
                    "holding_per_share": "40",
                    "replacement_per_share": "100",
                    "eligibility_basis": "Illustration only if the corresponding rights are acquired",
                },
            },
            {
                "holding_label": "Old weak",
                "replacement_label": "New weak",
                "comparison_basis": "Author-selected weak conditions",
            },
        ],
    }
    payload.update(overrides)
    return CapitalReplacementInput.model_validate(payload)


def _pair():
    return (
        _reviewed(
            "1111", "1842", [("Old ongoing", "2158.61", "40"), ("Old weak", "1084.37", "40")]
        ),
        _reviewed(
            "2222", "2598", [("New ongoing", "3389.89", "100"), ("New weak", "1986.37", "100")]
        ),
    )


def test_same_capital_replacement_reports_both_d0_and_explicit_distribution():
    result = calculate_capital_replacement(_terms(), *_pair())
    assert result["scenario_pairing"] == "explicit_conditions_without_joint_probability"
    assert result["share_basis"] == "each_reviewed_original_share"
    assert result["holding"]["assessment_id"] == _pair()[0].assessment_id
    assert result["replacement"]["quote_date"] == "2026-12-25"
    assert result["comparison_market_date"] == "2026-12-27"
    assert result["quote_age_calendar_days"] == 2
    assert result["holding"]["reviewed_at"] == "2026-12-27T08:33:00+00:00"
    assert result["pretax"]["cash_if_sold_now"] == "283647.400"
    assert Decimal(result["pretax"]["replacement_cash_remaining"]) == Decimal("23068")
    center, weak = result["pretax"]["cases"]
    assert Decimal(center["d0"]["holding_terminal_cash"]) == Decimal("315213.417")
    assert Decimal(center["d0"]["replacement_difference_vs_holding"]) == Decimal("45826.616")
    assert Decimal(center["conditional_distributions"]["replacement_difference_vs_holding"]) == (
        Decimal(center["d0"]["replacement_difference_vs_holding"]) + 6000
    )
    assert "conditional_distributions" not in weak
    assert Decimal(weak["d0"]["replacement_difference_vs_cash"]) < 0
    assert "tax_sensitivity" not in result


def test_cash_period_return_compounds_each_available_cash_balance_not_shares_or_distributions():
    original = calculate_capital_replacement(_terms(), *_pair())
    rate = Decimal(".02")
    result = calculate_capital_replacement(_terms(cash_period_return_fraction=str(rate)), *_pair())
    assert result["comparison_market_date"] == "2026-12-27"
    assert result["horizon_end"] == "2027-12-31"
    assert result["cash_return_period_days"] == 369  # not 371 from old quote date
    assert result["cash_basis"] == "explicit_period_cash_return_without_distribution_reinvestment"
    old, new = original["pretax"], result["pretax"]
    for key in (
        "cash_if_sold_now",
        "replacement_purchase_outlay",
        "replacement_cash_remaining",
        "replacement_cash_shortfall",
    ):
        assert new[key] == old[key]
    assert Decimal(new["cash_terminal_value"]) == Decimal("283647.4") * (1 + rate)
    assert Decimal(new["holding_additional_cash_terminal_value"]) == 100000 * (1 + rate)
    assert Decimal(new["replacement_cash_remaining_terminal_value"]) == 23068 * (1 + rate)
    for before, after in zip(old["cases"], new["cases"], strict=True):
        for kind in ("d0", "conditional_distributions"):
            if kind not in before:
                assert kind not in after
                continue
            for key, change in (
                ("holding_terminal_cash", 100000 * rate),
                ("replacement_terminal_cash", 23068 * rate),
                ("holding_difference_vs_cash", -Decimal("183647.4") * rate),
                ("replacement_difference_vs_cash", -Decimal("260579.4") * rate),
                ("replacement_difference_vs_holding", (23068 - 100000) * rate),
            ):
                assert Decimal(after[kind][key]) - Decimal(before[kind][key]) == change


def test_explicit_zero_cash_return_preserves_default_comparison():
    result = calculate_capital_replacement(_terms(), *_pair())
    assert result == calculate_capital_replacement(
        _terms(cash_period_return_fraction="0.000"), *_pair()
    )
    assert result["cash_basis"] == "constant_nominal_without_interest_or_reinvestment"
    assert result["pretax"]["cash_if_sold_now"] == result["pretax"]["cash_terminal_value"]


def _fixed_cash_case_terms(old_label, new_label, distribution, **overrides):
    return _terms(
        additional_cash="0",
        scenario_pairs=[
            {
                "holding_label": old_label,
                "replacement_label": new_label,
                "comparison_basis": "Matched quote date and horizon; independent conditional cases",
                "conditional_distributions": {
                    "holding_per_share": "0",
                    "replacement_per_share": distribution,
                    "eligibility_basis": "Only if the stated rights and payment occur",
                },
            }
        ],
        **overrides,
    )


def test_reported_4495_7792_case_values_reverse_against_growing_cash():
    # Actual reviewed case prices and terminal values, with synthetic review identities.
    # A 1.477% short-rate observation is only a hypothetical 369-day return illustration,
    # not a deposit offer or a quoted executable yield.
    old = _reviewed("4495", "1842", [("Flat", "1842", "40")])
    new = _reviewed("7792", "1462", [("Stalled growth", "1482.33", "54")])
    base = calculate_capital_replacement(
        _fixed_cash_case_terms("Flat", "Stalled growth", "54"), old, new
    )["pretax"]
    result = calculate_capital_replacement(
        _fixed_cash_case_terms(
            "Flat", "Stalled growth", "54", cash_period_return_fraction="0.014933065630271969"
        ),
        old,
        new,
    )["pretax"]
    assert Decimal(result["cash_if_sold_now"]) == Decimal("183647.4")
    assert Decimal(result["replacement_purchase_outlay"]) == Decimal("146638.6")
    assert Decimal(result["replacement_cash_remaining"]) == Decimal("37008.8")
    assert Decimal(base["cases"][0]["d0"]["replacement_difference_vs_cash"]) == Decimal("1149.701")
    d0 = result["cases"][0]["d0"]
    with_dist = result["cases"][0]["conditional_distributions"]
    assert Decimal(result["cash_terminal_value"]).quantize(Decimal(".01")) == Decimal("186389.82")
    assert Decimal(d0["replacement_terminal_cash"]).quantize(Decimal(".01")) == Decimal("185349.76")
    assert Decimal(d0["replacement_difference_vs_cash"]).quantize(Decimal(".01")) == Decimal(
        "-1040.06"
    )
    assert (
        Decimal(with_dist["replacement_difference_vs_cash"])
        - Decimal(d0["replacement_difference_vs_cash"])
        == 5400
    )


@pytest.mark.parametrize(
    ("distribution", "pretax_difference", "tax_difference"),
    [
        ("20", "-1864.12", "-1709.95"),
        ("40", "135.88", "-116.25"),
    ],
)
def test_reported_7079_4495_flat_values_depend_on_distribution_rights_and_cash_tax(
    distribution, pretax_difference, tax_difference
):
    old = _reviewed("7079", "2598", [("Flat", "2598", "100")])
    new = _reviewed("4495", "1842", [("Flat", "1842", "40")])
    result = calculate_capital_replacement(
        _fixed_cash_case_terms(
            "Flat",
            "Flat",
            distribution,
            cash_period_return_fraction="0.014933065630271969",
            tax_sensitivity={
                "holding_acquisition_basis_per_share": "2598",
                "gain_rate_fraction": ".20315",
                "distribution_rate_fraction": ".20315",
                "cash_positive_return_rate_fraction": ".20315",
            },
        ),
        old,
        new,
    )
    pretax, taxed = result["pretax"], result["tax_sensitivity"]
    assert Decimal(pretax["replacement_cash_remaining"]) == Decimal("74268")
    assert Decimal(pretax["cash_terminal_value"]).quantize(Decimal(".01")) == Decimal("262888.57")
    assert Decimal(taxed["cash_terminal_value"]).quantize(Decimal(".01")) == Decimal("262102.79")
    for result_branch, expected in ((pretax, pretax_difference), (taxed, tax_difference)):
        row = result_branch["cases"][0]
        assert Decimal(row["conditional_distributions"]["replacement_difference_vs_cash"]).quantize(
            Decimal(".01")
        ) == Decimal(expected)
        assert Decimal(row["d0"]["replacement_difference_vs_cash"]) < 0
    assert (
        Decimal(pretax["cases"][0]["conditional_distributions"]["replacement_terminal_cash"])
        - Decimal(pretax["cases"][0]["d0"]["replacement_terminal_cash"])
        == Decimal(distribution) * 100
    )


def test_cash_tax_rate_is_independent_and_must_be_explicit_for_positive_cash_return():
    tax = {
        "holding_acquisition_basis_per_share": "1800",
        "gain_rate_fraction": ".1",
        "distribution_rate_fraction": ".25",
    }
    with pytest.raises(ValueError, match="explicit cash tax sensitivity rate"):
        calculate_capital_replacement(
            _terms(tax_sensitivity=tax, cash_period_return_fraction=".02"), *_pair()
        )

    outcomes = []
    for rate in ("0", ".35"):
        result = calculate_capital_replacement(
            _terms(
                tax_sensitivity={**tax, "cash_positive_return_rate_fraction": rate},
                cash_period_return_fraction=".02",
            ),
            *_pair(),
        )
        outcomes.append(result)
    untaxed_cash, taxed_cash = outcomes[0]["tax_sensitivity"], outcomes[1]["tax_sensitivity"]
    assert outcomes[0]["pretax"] == outcomes[1]["pretax"]
    assert untaxed_cash["cash_if_sold_now"] == taxed_cash["cash_if_sold_now"]
    assert Decimal(untaxed_cash["cash_period_return_fraction"]) == Decimal(".02")
    assert Decimal(taxed_cash["cash_period_return_fraction"]) == Decimal(".013")
    for branch in (untaxed_cash, taxed_cash):
        center = branch["cases"][0]
        assert (
            Decimal(center["conditional_distributions"]["holding_terminal_cash"])
            - Decimal(center["d0"]["holding_terminal_cash"])
            == 3000
        )
        assert (
            Decimal(center["conditional_distributions"]["replacement_terminal_cash"])
            - Decimal(center["d0"]["replacement_terminal_cash"])
            == 7500
        )


def test_taxed_cash_shortfall_cannot_be_funded_by_future_return():
    result = calculate_capital_replacement(
        _terms(
            additional_cash="80000",
            cash_period_return_fraction=".1",
            tax_sensitivity={
                "holding_acquisition_basis_per_share": "1500",
                "gain_rate_fraction": ".2",
                "distribution_rate_fraction": ".2",
                "cash_positive_return_rate_fraction": "0",
            },
        ),
        *_pair(),
    )["tax_sensitivity"]
    assert Decimal(result["replacement_cash_shortfall"]) == Decimal("3661.48")
    assert Decimal(result["cash_terminal_value"]) > Decimal(result["replacement_purchase_outlay"])
    assert result["replacement_cash_remaining_terminal_value"] is None
    for case in result["cases"]:
        assert case["d0"]["replacement_terminal_cash"] is None
        if "conditional_distributions" in case:
            assert case["conditional_distributions"]["replacement_terminal_cash"] is None


def test_negative_cash_period_return_does_not_create_a_tax_credit():
    tax = {
        "holding_acquisition_basis_per_share": "1800",
        "gain_rate_fraction": ".1",
        "distribution_rate_fraction": ".2",
    }
    result = calculate_capital_replacement(
        _terms(cash_period_return_fraction="-.05", tax_sensitivity=tax), *_pair()
    )["tax_sensitivity"]
    assert Decimal(result["cash_period_return_fraction"]) == Decimal("-.05")
    assert Decimal(result["cash_terminal_value"]) == Decimal(result["cash_if_sold_now"]) * Decimal(
        ".95"
    )
    assert Decimal(result["replacement_cash_remaining_terminal_value"]) == Decimal(
        result["replacement_cash_remaining"]
    ) * Decimal(".95")


@pytest.mark.parametrize("rate", ["-1", "-1.01", "NaN", "Infinity", True])
def test_cash_period_return_requires_a_finite_decimal_string_above_minus_one(rate):
    with pytest.raises(ValueError, match="cash_period_return_fraction"):
        _terms(cash_period_return_fraction=rate)


def test_no_sunk_fee_recharged_and_equal_price_replacement_only_costs():
    old = _reviewed("1111", "100", [("Old same", "100", "0")])
    new = _reviewed("2222", "100", [("New same", "100", "0")])
    terms = _terms(
        additional_cash="100",
        scenario_pairs=[
            {
                "holding_label": "Old same",
                "replacement_label": "New same",
                "comparison_basis": "Pure fee comparison",
            }
        ],
    )
    result = calculate_capital_replacement(terms, old, new)["pretax"]
    case = result["cases"][0]["d0"]
    assert Decimal(case["holding_difference_vs_cash"]) == 0
    assert Decimal(case["replacement_difference_vs_holding"]) == Decimal(-60)


def test_tax_sensitivity_is_separate_and_can_make_replacement_unaffordable():
    old, new = _pair()
    results = calculate_capital_replacement(
        _terms(
            additional_cash="80000",
            tax_sensitivity={
                "holding_acquisition_basis_per_share": "1500",
                "gain_rate_fraction": ".2",
                "distribution_rate_fraction": ".2",
            },
        ),
        old,
        new,
    )
    assert results["pretax"]["replacement_cash_shortfall"] is None
    tax = results["tax_sensitivity"]
    assert Decimal(tax["cash_if_sold_now"]) == Decimal("256917.92")
    assert Decimal(tax["replacement_cash_shortfall"]) == Decimal("3661.48")
    assert tax["cases"][0]["d0"]["replacement_terminal_cash"] is None
    assert tax["cases"][0]["conditional_distributions"]["replacement_difference_vs_holding"] is None
    # Terminal loss receives no unverified tax credit.
    assert (
        tax["cases"][1]["d0"]["holding_terminal_cash"]
        == (results["pretax"]["cases"][1]["d0"]["holding_terminal_cash"])
    )


def test_acquisition_basis_is_only_a_hypothetical_tax_input():
    old, new = _pair()
    tax = {
        "holding_acquisition_basis_per_share": "1500",
        "gain_rate_fraction": ".2",
        "distribution_rate_fraction": ".2",
    }
    first = calculate_capital_replacement(_terms(tax_sensitivity=tax), old, new)
    second = calculate_capital_replacement(
        _terms(tax_sensitivity={**tax, "holding_acquisition_basis_per_share": "2200"}), old, new
    )
    assert first["pretax"] == second["pretax"]
    assert (
        first["tax_sensitivity"]["cash_if_sold_now"]
        != second["tax_sensitivity"]["cash_if_sold_now"]
    )


@pytest.mark.parametrize(
    "overrides",
    [
        {"quote_date": "2026-12-24"},
        {"horizon_end": "2028-01-01"},
        {"market": "US", "currency": "USD"},
    ],
)
@pytest.mark.parametrize(
    "prices", [None, {"holding_sell_now_price": "1000", "replacement_buy_price": "100"}]
)
def test_noncomparable_reviewed_quotes_are_rejected(overrides, prices):
    old, _ = _pair()
    other = _reviewed("2222", "100", [("New ongoing", "100", "0")], **overrides)
    with pytest.raises(ValueError, match="matching market"):
        calculate_capital_replacement(_terms(hypothetical_prices=prices), old, other)


def test_differing_assessment_dates_are_permitted_after_both_reviews():
    original, replacement = _pair()
    old = _reviewed(
        "1111",
        "1842",
        [("Old ongoing", "2158.61", "40"), ("Old weak", "1084.37", "40")],
        as_of="2026-12-26",
    )
    result = calculate_capital_replacement(_terms(), old, replacement)
    assert result["holding"]["as_of"] == "2026-12-26"
    assert result["replacement"]["as_of"] == "2026-12-27"
    assert (
        result["pretax"] == calculate_capital_replacement(_terms(), original, replacement)["pretax"]
    )


@pytest.mark.parametrize(
    "cutoff",
    [
        "2026-12-26T08:00:00Z",  # Later assessment date.
        "2026-12-27T08:32:59Z",  # Same assessment date, one second before review.
    ],
)
def test_knowledge_after_comparison_cutoff_is_rejected(cutoff):
    with pytest.raises(ValueError, match="comparison cutoff"):
        calculate_capital_replacement(_terms(comparison_known_at=cutoff), *_pair())


def test_comparison_requires_a_remaining_horizon():
    with pytest.raises(ValueError, match="precede the assessment horizon"):
        calculate_capital_replacement(_terms(comparison_known_at="2027-12-31T00:00:00Z"), *_pair())


def test_explicit_pair_and_lot_and_distribution_are_validated():
    old, new = _pair()
    data = _terms().model_dump(mode="json")
    data["scenario_pairs"][0]["replacement_label"] = "Unknown label"
    with pytest.raises(ValueError, match="exactly one"):
        calculate_capital_replacement(CapitalReplacementInput.model_validate(data), old, new)
    data = _terms().model_dump(mode="json")
    data["scenario_pairs"][0]["conditional_distributions"]["replacement_per_share"] = "101"
    with pytest.raises(ValueError, match="cannot exceed"):
        calculate_capital_replacement(CapitalReplacementInput.model_validate(data), old, new)
    with pytest.raises(ValueError, match="whole specified lot"):
        calculate_capital_replacement(_terms(replacement_quantity=99), old, new)


@pytest.mark.parametrize(
    "prices", [None, {"holding_sell_now_price": "1800", "replacement_buy_price": "2500"}]
)
def test_cli_uses_exact_reviewed_inputs_without_rewriting_them(tmp_path, capsys, prices):
    old, new = _pair()
    paths = [tmp_path / "old.json", tmp_path / "new.json"]
    for path, reviewed in zip(paths, (old, new), strict=True):
        path.write_text(reviewed.model_dump_json(), encoding="utf-8")
    original = [path.read_bytes() for path in paths]
    input_path = tmp_path / "input.json"
    terms = _terms(cash_period_return_fraction=".02", hypothetical_prices=prices)
    input_path.write_text(terms.model_dump_json(), encoding="utf-8")
    assert main(["--capital-replacement", str(input_path)]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result == calculate_capital_replacement(terms, old, new)
    assert original == [path.read_bytes() for path in paths]
    incomplete_tax = _terms(
        cash_period_return_fraction=".02",
        tax_sensitivity={
            "holding_acquisition_basis_per_share": "1800",
            "gain_rate_fraction": ".1",
            "distribution_rate_fraction": ".25",
        },
    )
    input_path.write_text(incomplete_tax.model_dump_json(), encoding="utf-8")
    assert main(["--capital-replacement", str(input_path)]) == 2
    assert capsys.readouterr().err.strip() == (
        "error: positive cash return requires an explicit cash tax sensitivity rate"
    )
    input_path.write_text(terms.model_dump_json(), encoding="utf-8")
    invalid = deepcopy(new.model_dump(mode="json"))
    invalid["assessment"]["quote_price"] = "1"
    paths[1].write_text(json.dumps(invalid), encoding="utf-8")
    assert main(["--capital-replacement", str(input_path)]) == 2
    assert "exact reviewed" in capsys.readouterr().err


def test_reviewed_9414_7481_center_difference_reverses_only_in_hypothetical_price_pair():
    # Original reviewed prices and terminal cases, synthetic identities and
    # holdings. Later prices are explicit assumptions, not a verified share basis.
    scope = {"as_of": "2026-12-23", "quote_date": "2026-12-22", "horizon_end": "2027-06-30"}
    old = _reviewed("9414", "983", [("Old center", "1085.77", "0")], **scope)
    new = _reviewed("7481", "2618", [("New center", "2898.21", "0")], **scope)
    common = {
        "comparison_known_at": "2026-12-28T10:00:00Z",
        "holding_quantity": 300,
        "replacement_quantity": 100,
        "additional_cash": "0",
        "cash_period_return_fraction": ".005",
        "scenario_pairs": [
            {
                "holding_label": "Old center",
                "replacement_label": "New center",
                "comparison_basis": "Conditional ordinary outcomes, no joint probability",
            }
        ],
    }
    original = calculate_capital_replacement(_terms(**common), old, new)
    result = calculate_capital_replacement(
        _terms(
            **common,
            hypothetical_prices={"holding_sell_now_price": "999", "replacement_buy_price": "2514"},
        ),
        old,
        new,
    )
    hypothetical = result.pop("hypothetical_prices")
    assert result == original
    assert hypothetical["holding_sell_now_price_per_share"] == "999"
    assert hypothetical["replacement_buy_price_per_share"] == "2514"
    assert hypothetical["price_basis"] == "explicit_hypothetical_prices_same_reviewed_cases"
    assert original["quote_age_calendar_days"] == 6
    assert original["cash_return_period_days"] == 184
    assert Decimal(
        original["pretax"]["cases"][0]["d0"]["replacement_difference_vs_holding"]
    ) == Decimal("-4215.2205")
    current = hypothetical["pretax"]
    assert Decimal(current["cash_if_sold_now"]) == Decimal("298800.9")
    assert Decimal(current["cash_terminal_value"]) == Decimal("300294.9045")
    assert Decimal(current["replacement_purchase_outlay"]) == Decimal("252154.2")
    assert Decimal(current["replacement_cash_remaining"]) == Decimal("46646.7")
    assert Decimal(current["cases"][0]["d0"]["replacement_difference_vs_holding"]) == Decimal(
        "11077.6635"
    )


@pytest.mark.parametrize("buy", ["2500", "2800"])
def test_hypothetical_price_pair_preserves_tax_and_distribution_conditions_and_affordability(buy):
    tax = {
        "holding_acquisition_basis_per_share": "800",
        "gain_rate_fraction": ".20315",
        "distribution_rate_fraction": ".20315",
        "cash_positive_return_rate_fraction": ".20315",
    }
    common = {"cash_period_return_fraction": ".02", "tax_sensitivity": tax}
    original = calculate_capital_replacement(_terms(**common), *_pair())
    result = calculate_capital_replacement(
        _terms(
            **common,
            hypothetical_prices={"holding_sell_now_price": "2000", "replacement_buy_price": buy},
        ),
        *_pair(),
    )
    hypothetical = result.pop("hypothetical_prices")
    assert result == original
    pretax, taxed = hypothetical["pretax"], hypothetical["tax_sensitivity"]
    assert Decimal(pretax["cash_if_sold_now"]) == Decimal("299400")
    assert Decimal(taxed["cash_if_sold_now"]) == Decimal("275143.89")
    outlay = Decimal(buy) * 100 * Decimal("1.003")
    assert Decimal(pretax["replacement_purchase_outlay"]) == outlay
    assert Decimal(taxed["replacement_purchase_outlay"]) == outlay
    assert pretax["replacement_cash_shortfall"] is None
    assert (
        taxed["cases"][0]["d0"]["holding_terminal_cash"]
        == original["tax_sensitivity"]["cases"][0]["d0"]["holding_terminal_cash"]
    )
    if buy == "2800":
        assert Decimal(taxed["replacement_cash_shortfall"]) == Decimal("5696.11")
        assert all(case["d0"]["replacement_terminal_cash"] is None for case in taxed["cases"])
        assert taxed["cases"][0]["conditional_distributions"]["replacement_terminal_cash"] is None
    else:
        cash_factor = 1 + Decimal(".02") * (1 - Decimal(".20315"))
        expected = (Decimal("275143.89") - outlay) * cash_factor
        net_end = Decimal("3389.89") * 100 * Decimal(".997")
        expected += net_end - (net_end - outlay) * Decimal(".20315")
        assert Decimal(taxed["cases"][0]["d0"]["replacement_terminal_cash"]) == expected
        assert Decimal(
            taxed["cases"][0]["conditional_distributions"]["replacement_terminal_cash"]
        ) == expected + Decimal("10000") * (1 - Decimal(".20315"))
    assert (
        Decimal(pretax["cases"][0]["conditional_distributions"]["replacement_terminal_cash"])
        - Decimal(pretax["cases"][0]["d0"]["replacement_terminal_cash"])
        == 10000
    )


@pytest.mark.parametrize(
    "prices",
    [
        {"holding_sell_now_price": "100"},
        {"replacement_buy_price": "100"},
        {"holding_sell_now_price": "0", "replacement_buy_price": "100"},
        {"holding_sell_now_price": "100", "replacement_buy_price": "-1"},
        {"holding_sell_now_price": "NaN", "replacement_buy_price": "100"},
        {"holding_sell_now_price": "100", "replacement_buy_price": True},
        {"holding_sell_now_price": "100", "replacement_buy_price": "100", "currency": "USD"},
    ],
)
def test_hypothetical_price_pair_requires_two_positive_original_share_prices(prices):
    with pytest.raises(ValueError, match="hypothetical_prices"):
        _terms(hypothetical_prices=prices)


def _hold_terms(**overrides):
    payload = {
        "holding_reviewed": "old.json",
        "comparison_known_at": "2026-12-27T09:00:00Z",
        "holding_quantity": 100,
        "additional_cash": "100000",
        "sell_now_bps": "30",
        "terminal_sale_bps": "30",
    }
    payload.update(overrides)
    return HoldingCashInput.model_validate(payload)


@pytest.mark.parametrize("rate", ["0", ".02", "-.05"])
def test_one_holding_matches_both_cash_branches_of_replacement(rate):
    old, new = _pair()
    tax = {
        "holding_acquisition_basis_per_share": "1500",
        "gain_rate_fraction": ".2",
        "distribution_rate_fraction": ".25",
        "cash_positive_return_rate_fraction": ".1",
    }
    common = dict(
        cash_period_return_fraction=rate,
        sell_now_bps="20",
        terminal_sale_bps="30",
        tax_sensitivity=tax,
    )
    result = calculate_holding_cash(
        _hold_terms(
            **common,
            conditional_distributions=[
                {
                    "holding_label": "Old ongoing",
                    "holding_per_share": "40",
                    "eligibility_basis": "Only if received by the horizon",
                }
            ],
        ),
        old,
    )
    both = calculate_capital_replacement(_terms(**common), old, new)
    assert result["holding"] == both["holding"]
    assert result["cash_return_period_days"] == both["cash_return_period_days"]
    assert "replacement" not in result
    for branch in ("pretax", "tax_sensitivity"):
        single, paired = result[branch], both[branch]
        for key in (
            "cash_period_return_fraction",
            "cash_if_sold_now",
            "cash_terminal_value",
            "holding_additional_cash_terminal_value",
        ):
            assert single[key] == paired[key]
        for left, right in zip(single["cases"], paired["cases"], strict=True):
            assert left["holding_label"] == right["holding_label"]
            assert ("conditional_distributions" in left) == ("conditional_distributions" in right)
            for kind in ("d0", "conditional_distributions"):
                if kind in left:
                    assert left[kind] == {
                        key: value
                        for key, value in right[kind].items()
                        if key.startswith("holding_")
                    }


def test_original_7614_9414_cases_require_no_matched_replacement():
    # Published case values, synthetic review identities. Different quote dates
    # cannot be paired, but each original assessment supports a separate comparison.
    old = _reviewed(
        "7614",
        "1540",
        [("Weak", "1145.54", "36"), ("Center", "1712.16", "36")],
        quote_date="2026-12-17",
        as_of="2026-12-17",
        horizon_end="2027-06-30",
    )
    new = _reviewed(
        "9414",
        "983",
        [("Weak", "901.84", "0"), ("Reference", "1001.66", "0")],
        quote_date="2026-12-22",
        as_of="2026-12-23",
        horizon_end="2027-06-30",
    )
    with pytest.raises(ValueError, match="matching market"):
        calculate_capital_replacement(_terms(), old, new)
    for original, expected in (
        (old, ["-39788.276", "16703.738"]),
        (new, ["-8385.6673", "1566.3867"]),
    ):
        result = calculate_holding_cash(
            _hold_terms(additional_cash="0", cash_period_return_fraction=".003"), original
        )
        assert len(result["pretax"]["cases"]) == 2
        for row, value in zip(result["pretax"]["cases"], expected, strict=True):
            assert Decimal(row["d0"]["holding_difference_vs_cash"]) == Decimal(value)
            assert "conditional_distributions" not in row


def test_holding_cash_no_sunk_cost_or_assumed_dividend_and_cash_hurdle():
    # Illustrative entry proximity, not a revised official quote or decision.
    old = _reviewed("1111", "999", [("Reference", "1001.66", "20")])
    base = _hold_terms(additional_cash="0")
    no_interest = calculate_holding_cash(base, old)["pretax"]["cases"][0]["d0"]
    assert Decimal(no_interest["holding_difference_vs_cash"]) == Decimal("265.202")
    terms = _hold_terms(
        additional_cash="0",
        cash_period_return_fraction=".003",
        conditional_distributions=[
            {
                "holding_label": "Reference",
                "holding_per_share": "20",
                "eligibility_basis": "Only if held through record and paid by horizon",
            }
        ],
    )
    row = calculate_holding_cash(terms, old)["pretax"]["cases"][0]
    assert Decimal(row["d0"]["holding_difference_vs_cash"]) == Decimal("-33.5989")
    assert Decimal(row["conditional_distributions"]["holding_difference_vs_cash"]) == Decimal(
        "1966.4011"
    )


@pytest.mark.parametrize(
    ("ticker", "quote", "price", "terminal", "cash_rate", "before", "after"),
    [
        ("9414", "983", "999", "1001.66", ".0029288", "1573.36466312", "-26.50735864"),
        ("7481", "2618", "2514", "2515.43", "0", "-10226.229", "142.571"),
    ],
)
def test_hypothetical_sale_price_changes_only_cash_alternative(
    ticker, quote, price, terminal, cash_rate, before, after
):
    # Previously published cases and subsequent reference prices; synthetic review,
    # quantities, and cash rates, not evidence of a holding or a sale.
    original = _reviewed(
        ticker,
        quote,
        [("Weak", terminal, "0"), ("Other", "10000", "0")],
        quote_date="2026-12-22",
        as_of="2026-12-23",
        horizon_end="2027-06-30",
    )
    common = dict(
        additional_cash="0",
        comparison_known_at="2026-12-28T18:00:00+09:00",
        cash_period_return_fraction=cash_rate,
    )
    old = calculate_holding_cash(_hold_terms(**common), original)
    result = calculate_holding_cash(
        _hold_terms(**common, hypothetical_sell_now_price=price), original
    )
    alternative = result.pop("hypothetical_sell_now")
    assert result == old
    assert result["holding"]["quote_price"] == quote
    assert result["holding"]["assessment_id"] == original.assessment_id
    assert result["quote_age_calendar_days"] == 6
    assert result["horizon_end"] == "2027-06-30"
    assert result["cash_return_period_days"] == 184
    assert alternative["price_per_share"] == price
    assert alternative["price_basis"] == "explicit_hypothetical_price_same_reviewed_cases"
    base, new = result["pretax"]["cases"], alternative["pretax"]["cases"]
    assert Decimal(base[0]["d0"]["holding_difference_vs_cash"]) == Decimal(before)
    assert Decimal(new[0]["d0"]["holding_difference_vs_cash"]) == Decimal(after)
    for left, right in zip(base, new, strict=True):
        assert left["holding_label"] == right["holding_label"]
        assert left["d0"]["holding_terminal_cash"] == right["d0"]["holding_terminal_cash"]
        assert "conditional_distributions" not in right


def test_hypothetical_sale_price_reuses_tax_cash_fees_and_distribution_rights():
    original = _reviewed("1111", "100", [("Ongoing", "130", "9"), ("Zero", "0", "0")])
    common = dict(
        additional_cash="12345",
        sell_now_bps="20",
        terminal_sale_bps="80",
        cash_period_return_fraction=".05",
        conditional_distributions=[
            {
                "holding_label": "Ongoing",
                "holding_per_share": "7",
                "eligibility_basis": "Conditional receipt within the original horizon",
            }
        ],
        tax_sensitivity={
            "holding_acquisition_basis_per_share": "110",
            "gain_rate_fraction": ".2",
            "distribution_rate_fraction": ".25",
            "cash_positive_return_rate_fraction": ".1",
        },
    )
    base = calculate_holding_cash(_hold_terms(**common), original)
    result = calculate_holding_cash(
        _hold_terms(**common, hypothetical_sell_now_price="120"), original
    )
    alternative = result.pop("hypothetical_sell_now")
    assert result == base
    # Net immediate sale 11,976, gain tax 195.2, plus 12,345 existing cash.
    tax = alternative["tax_sensitivity"]
    assert Decimal(tax["cash_if_sold_now"]) == Decimal("24125.8")
    assert Decimal(tax["cash_terminal_value"]) == Decimal("25211.461")
    assert Decimal(tax["holding_additional_cash_terminal_value"]) == Decimal("12900.525")
    center, zero = tax["cases"]
    assert Decimal(center["d0"]["holding_terminal_cash"]) == Decimal("25417.325")
    assert Decimal(center["d0"]["holding_difference_vs_cash"]) == Decimal("205.864")
    assert Decimal(center["conditional_distributions"]["holding_difference_vs_cash"]) == Decimal(
        "730.864"
    )
    assert "conditional_distributions" not in zero
    assert Decimal(zero["d0"]["holding_terminal_cash"]) == Decimal("12900.525")
    # The earlier price is below basis, so no immediate gain tax there.
    assert Decimal(base["tax_sensitivity"]["cash_if_sold_now"]) == Decimal("22325")
    pretax = alternative["pretax"]["cases"][0]
    assert Decimal(pretax["d0"]["holding_difference_vs_cash"]) == Decimal("321.2")
    assert Decimal(pretax["conditional_distributions"]["holding_difference_vs_cash"]) == Decimal(
        "1021.2"
    )
    same = calculate_holding_cash(
        _hold_terms(**common, hypothetical_sell_now_price="100"), original
    )["hypothetical_sell_now"]
    assert same["pretax"] == base["pretax"]
    assert same["tax_sensitivity"] == base["tax_sensitivity"]


@pytest.mark.parametrize("price", ["0", "-1", "NaN", "Infinity", True, 100])
def test_hypothetical_sale_requires_positive_decimal_string(price):
    with pytest.raises(ValueError, match="hypothetical_sell_now_price"):
        _hold_terms(hypothetical_sell_now_price=price)


@pytest.mark.parametrize(
    ("labels", "amount", "error"),
    [
        (["Unknown"], "0", "exactly one"),
        (["Old ongoing", "Old ongoing"], "40", "must be unique"),
        (["Old ongoing"], "41", "cannot exceed"),
    ],
)
def test_conditional_holding_cash_distributions_are_explicit_and_bounded(labels, amount, error):
    old, _ = _pair()
    terms = _hold_terms(
        conditional_distributions=[
            {
                "holding_label": label,
                "holding_per_share": amount,
                "eligibility_basis": "Conditional",
            }
            for label in labels
        ]
    )
    with pytest.raises(ValueError, match=error):
        calculate_holding_cash(terms, old)


def test_holding_cash_rejects_missing_scenarios_and_future_knowledge_and_missing_cash_tax():
    old, _ = _pair()
    no_cases = _reviewed("3333", "100", [])
    with pytest.raises(ValueError, match="at least one original scenario"):
        calculate_holding_cash(_hold_terms(), no_cases)
    with pytest.raises(ValueError, match="comparison cutoff"):
        calculate_holding_cash(_hold_terms(comparison_known_at="2026-12-27T08:32:59Z"), old)
    with pytest.raises(ValueError, match="precede the assessment horizon"):
        calculate_holding_cash(_hold_terms(comparison_known_at="2027-12-31T00:00:00Z"), old)
    with pytest.raises(ValueError, match="explicit cash tax sensitivity rate"):
        calculate_holding_cash(
            _hold_terms(
                cash_period_return_fraction=".02",
                tax_sensitivity={
                    "holding_acquisition_basis_per_share": "1500",
                    "gain_rate_fraction": ".2",
                    "distribution_rate_fraction": ".25",
                },
            ),
            old,
        )
    with pytest.raises(ValueError, match="replacement"):
        _hold_terms(replacement_reviewed="should-not-read.json")


@pytest.mark.parametrize("hypothetical_price", [None, "1600"])
def test_holding_cash_cli_reads_one_exact_reviewed_file(tmp_path, capsys, hypothetical_price):
    old, _ = _pair()
    reviewed_path = tmp_path / "old.json"
    reviewed_path.write_text(old.model_dump_json(), encoding="utf-8")
    params = tmp_path / "input.json"
    terms = _hold_terms(
        cash_period_return_fraction=".003", hypothetical_sell_now_price=hypothetical_price
    )
    params.write_text(terms.model_dump_json(), encoding="utf-8")
    original = [reviewed_path.read_bytes(), params.read_bytes()]
    assert main(["--holding-cash", str(params)]) == 0
    assert json.loads(capsys.readouterr().out) == calculate_holding_cash(terms, old)
    assert original == [reviewed_path.read_bytes(), params.read_bytes()]
    assert main(["--holding-cash", str(params), "--capital-replacement", "unused.json"]) == 2
    assert "exactly one" in capsys.readouterr().err
    tampered = deepcopy(old.model_dump(mode="json"))
    tampered["assessment"]["quote_price"] = "1"
    reviewed_path.write_text(json.dumps(tampered), encoding="utf-8")
    assert main(["--holding-cash", str(params)]) == 2
    assert "exact reviewed" in capsys.readouterr().err


def test_holding_yen_cash_sensitivity_uses_two_sale_fees_without_changing_local_results(
    tmp_path, capsys
):
    # Synthetic US example: local upside, but a lower future conversion ratio
    # makes holding worse than selling now and keeping JPY cash.
    holding = _reviewed(
        "TEST",
        "20",
        [("Normal", "25", "1"), ("Zero", "0", "1")],
        market="US",
        currency="USD",
    )
    common = dict(
        sell_now_bps="200",
        terminal_sale_bps="400",
        hypothetical_sell_now_price="18",
        cash_period_return_fraction=".01",
        additional_cash="500",
        conditional_distributions=[
            {
                "holding_label": "Normal",
                "holding_per_share": ".5",
                "eligibility_basis": "only if received by horizon",
            }
        ],
        tax_sensitivity={
            "holding_acquisition_basis_per_share": "12",
            "gain_rate_fraction": ".2",
            "distribution_rate_fraction": ".25",
            "cash_positive_return_rate_fraction": ".1",
        },
    )
    base = calculate_holding_cash(_hold_terms(**common), holding)
    assert "yen_cash_fx_sensitivity" not in base
    assert "yen_cash_period_return_fraction" not in base["assumptions"]
    assert "effective_jpy_per_usd_exit_now_ratio" not in base["assumptions"]
    terms = _hold_terms(
        **common,
        yen_cash_period_return_fraction=".02",
        effective_jpy_per_usd_exit_now_ratio=".8",
    )
    # Exercise the public CLI while preserving the files and signed original.
    reviewed_path = tmp_path / "old.json"
    reviewed_path.write_text(holding.model_dump_json(), encoding="utf-8")
    params = tmp_path / "input.json"
    params.write_text(terms.model_dump_json(), encoding="utf-8")
    original = [reviewed_path.read_bytes(), params.read_bytes()]
    assert main(["--holding-cash", str(params)]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result == calculate_holding_cash(terms, holding)
    assert original == [reviewed_path.read_bytes(), params.read_bytes()]

    sensitivity = result.pop("yen_cash_fx_sensitivity")
    alternative = result["hypothetical_sell_now"].pop("yen_cash_fx_sensitivity")
    assert result == base  # Local pretax, tax, distribution and all assumptions stay intact.
    assert Decimal(base["pretax"]["cases"][0]["d0"]["holding_difference_vs_cash"]) > 0
    assert sensitivity["basis"] == "hypothetical_per_original_share_d0_pretax_no_additional_cash"
    assert Decimal(sensitivity["sell_now_net_usd_per_share"]) == Decimal("19.6")
    assert Decimal(sensitivity["yen_cash_period_return_fraction"]) == Decimal(".02")
    key = "minimum_effective_jpy_per_usd_exit_now_ratio_to_match_yen_cash"
    normal, zero = sensitivity["cases"]
    assert Decimal(normal[key]) == Decimal(".833")
    assert Decimal(normal["d0_yen_return_fraction_after_fees"]).quantize(Decimal("0.00000001")) == (
        Decimal("-0.02040816")
    )
    assert Decimal(normal["d0_yen_return_fraction_vs_cash"]).quantize(Decimal("0.00000001")) == (
        Decimal("-0.04040816")
    )
    assert zero[key] is None
    assert Decimal(zero["d0_yen_return_fraction_after_fees"]) == -1
    assert Decimal(zero["d0_yen_return_fraction_vs_cash"]) == Decimal("-1.02")
    assert Decimal(alternative["sell_now_net_usd_per_share"]) == Decimal("17.64")
    assert Decimal(alternative["cases"][0][key]) == Decimal(".7497")
    assert Decimal(alternative["cases"][0]["d0_yen_return_fraction_vs_cash"]) > 0

    threshold_only = calculate_holding_cash(
        _hold_terms(**common, yen_cash_period_return_fraction=".02"), holding
    )["yen_cash_fx_sensitivity"]
    assert "effective_jpy_per_usd_exit_now_ratio" not in threshold_only
    assert threshold_only["cases"][0] == {"holding_label": "Normal", key: normal[key]}
    equal = calculate_holding_cash(
        _hold_terms(
            **common,
            yen_cash_period_return_fraction=".02",
            effective_jpy_per_usd_exit_now_ratio=".833",
        ),
        holding,
    )["yen_cash_fx_sensitivity"]["cases"][0]
    assert Decimal(equal["d0_yen_return_fraction_vs_cash"]) == 0


@pytest.mark.parametrize(
    "overrides",
    [
        {"effective_jpy_per_usd_exit_now_ratio": "1"},
        *(
            {"yen_cash_period_return_fraction": value}
            for value in ["-1", "NaN", "Infinity", True, 1]
        ),
        *(
            {
                "yen_cash_period_return_fraction": "0",
                "effective_jpy_per_usd_exit_now_ratio": value,
            }
            for value in ["0", "-1", "NaN", "Infinity", True, 1]
        ),
    ],
)
def test_holding_yen_cash_rejects_invalid_assumptions(overrides):
    with pytest.raises(ValueError, match=r"yen_cash|exit_now|exit/now"):
        _hold_terms(**overrides)


def test_holding_yen_cash_rejects_jpy_assessment():
    holding, _ = _pair()
    with pytest.raises(ValueError, match="US assessment in USD"):
        calculate_holding_cash(_hold_terms(yen_cash_period_return_fraction="0"), holding)
