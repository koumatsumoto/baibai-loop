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
    calculate_capital_replacement,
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
def test_noncomparable_reviewed_quotes_are_rejected(overrides):
    old, _ = _pair()
    other = _reviewed("2222", "100", [("New ongoing", "100", "0")], **overrides)
    with pytest.raises(ValueError, match="matching market"):
        calculate_capital_replacement(_terms(), old, other)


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


def test_cli_uses_exact_reviewed_inputs_without_rewriting_them(tmp_path, capsys):
    old, new = _pair()
    paths = [tmp_path / "old.json", tmp_path / "new.json"]
    for path, reviewed in zip(paths, (old, new), strict=True):
        path.write_text(reviewed.model_dump_json(), encoding="utf-8")
    original = [path.read_bytes() for path in paths]
    input_path = tmp_path / "input.json"
    input_path.write_text(_terms().model_dump_json(), encoding="utf-8")
    assert main(["--capital-replacement", str(input_path)]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result == calculate_capital_replacement(_terms(), old, new)
    assert original == [path.read_bytes() for path in paths]
    invalid = deepcopy(new.model_dump(mode="json"))
    invalid["assessment"]["quote_price"] = "1"
    paths[1].write_text(json.dumps(invalid), encoding="utf-8")
    assert main(["--capital-replacement", str(input_path)]) == 2
    assert "exact reviewed" in capsys.readouterr().err
