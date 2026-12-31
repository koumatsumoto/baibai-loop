"""Synthetic explicit assumptions: same operations, not same macro forecasts."""

import json
import socket
import sqlite3
from copy import deepcopy
from decimal import ROUND_HALF_UP, Decimal, localcontext

import pytest
from pydantic import ValidationError

from baibai_engine.cli import app
from baibai_engine.investment_judgment.stock_assessment.owner_cash_sensitivity import (
    OwnerCashSensitivityInput,
    calculate_owner_cash_sensitivity,
)
from baibai_engine.investment_judgment.stock_assessment.owner_cash_stress_comparison import (
    OwnerCashStressComparisonInput,
    compare_owner_cash_stresses,
)
from baibai_engine.opportunities.model import (
    OpportunityAssessment,
    OpportunityReview,
    ReviewedOpportunity,
)

_D = Decimal
_STRESS = {
    "owner_cash_reduction_fraction": "0.10",
    "terminal_return_increase_fraction": "0.01",
    "positive_net_capital_retained_fraction": "0.5",
}


def _subject(ticker, *, public=False, **overrides):
    assumptions = {
        "market": "JP",
        "ticker": ticker,
        "share_class": "ordinary",
        "currency": "JPY",
        "quote_date": "2026-12-25",
        "as_of": "2026-12-26",
        "horizon_end": "2027-12-31",
        "quote_price_per_original_share": "100",
        "quote_price_basis": "unadjusted_original_share",
        "quote_basis": "synthetic held unadjusted close",
        "terminal_original_share_equivalent_count": "100",
        "share_basis": "synthetic unchanged original shares",
        "terms": {
            "next_annual_owner_cash": "1000",
            "cash_basis": "synthetic ordinary owner cash after required spend",
            "terminal_net_capital": "500",
            "capital_basis": "synthetic available net capital",
            "terminal_required_return_fraction": "0.10",
            "terminal_return_basis": "synthetic terminal rate",
            "perpetual_growth_fraction": "0.02",
            "growth_basis": "synthetic next-year cash and fixed perpetual growth",
        },
        "buy_fee_bps": "30",
        "sell_fee_bps": "30",
        "target_period_d0_return_fraction": "0",
        "equity_discount": {
            "annual_fraction": "0.12",
            "basis": "synthetic current equity discount",
        },
    }
    for name, value in overrides.items():
        if name == "terms":
            assumptions[name].update(value)
        else:
            assumptions[name] = value
    base = calculate_owner_cash_sensitivity(OwnerCashSensitivityInput.model_validate(assumptions))[
        "base"
    ]

    def round_amount(value):
        return str(_D(value).quantize(_D(".01"), rounding=ROUND_HALF_UP))

    draft = OpportunityAssessment.model_validate(
        {
            "market": assumptions["market"],
            "ticker": ticker,
            "share_class": assumptions["share_class"],
            "currency": assumptions["currency"],
            "quote_date": assumptions["quote_date"],
            "as_of": assumptions["as_of"],
            "quote_price": assumptions["quote_price_per_original_share"],
            "horizon_end": assumptions["horizon_end"],
            "author": "synthetic author",
            "conclusion": "undetermined",
            "report_context": {"company_overview": "Fixture", "finance_and_growth": "Fixture"},
            "rationale": "Synthetic independently supplied inputs",
            "countercase": "Synthetic adverse case",
            "revisit_when": "Synthetic next report",
            "evidence": [{"label": "Fixture"}],
            "current_value_per_share": (
                round_amount(base["current_d0_value_per_original_share"])
                if "current_d0_value_per_original_share" in base
                else None
            ),
            "ex_distribution_comparison": (
                {"excluded_eligible_distribution_pv_per_share": "2", "evidence_label": "Fixture"}
                if "current_d0_value_per_original_share" in base
                else None
            ),
            "scenarios": [
                {
                    "label": "base",
                    "terminal_value": round_amount(base["terminal_value_per_original_share"]),
                    "distributions": "3",
                }
            ],
        }
    )
    review = OpportunityReview.model_validate(
        {
            "assessment_sha256": draft.digest(),
            "reviewer": "synthetic independent reviewer",
            "reviewed_at": "2026-12-28T01:00:00Z",
        }
    )
    record = ReviewedOpportunity(assessment=draft, review=review)
    reference = (
        {
            "kind": "public_projection_reference",
            "published_generation": "a" * 64,
            "published_at": "2026-12-28T02:00:00Z",
            "item": record.public_view().model_dump(mode="json"),
        }
        if public
        else {"kind": "reviewed_assessment", "record": record.model_dump(mode="json")}
    )
    return {
        "reference": reference,
        "center_label": "base",
        "recorded_value_decimal_places": 2,
        "assumptions": assumptions,
    }


def _input(*subjects, stress=None):
    return {
        "comparison_known_at": "2026-12-28T03:00:00Z",
        "stress": deepcopy(_STRESS if stress is None else stress),
        "subjects": list(subjects),
    }


def _compare(raw):
    return compare_owner_cash_stresses(OwnerCashStressComparisonInput.model_validate(raw))


def test_same_operations_are_bound_to_each_reference_not_the_distributions():
    raw = _input(
        _subject("1001"),
        _subject("1002", public=True, as_of="2026-12-27", terms={"terminal_net_capital": "-100"}),
        _subject(
            "1003", terms={"next_annual_owner_cash": "1200", "perpetual_growth_fraction": "0"}
        ),
    )
    before = deepcopy(raw)
    result = _compare(raw)
    assert raw == before
    assert result["quote_date"] == "2026-12-25"
    assert result["horizon_end"] == "2027-12-31"
    assert result["target_period_d0_return_fraction"] == "0"
    assert result["basis"] == "common_hypothetical_operations_not_a_macro_forecast"
    assert result["comparison_known_at"] == "2026-12-28T03:00:00+00:00"
    assert result["comparison_market_date"] == "2026-12-28"
    assert result["quote_age_calendar_days"] == 3
    assert [row["assessment_age_calendar_days"] for row in result["rows"]] == [2, 1, 2]
    assert result["assumptions_basis"] == "explicit_author_terms_not_independently_signed_terms"
    private, public, third = result["rows"]
    assert private["reference"]["private_review_matched"]
    assert (
        private["reference"]["assessment_id"]
        == raw["subjects"][0]["reference"]["record"]["review"]["assessment_sha256"]
    )
    assert public["reference"]["kind"] == "public_projection_reference"
    assert not public["reference"]["private_review_matched"]
    assert "reviewed_at" not in public["reference"]
    assert public["reference"]["published_generation"] == "a" * 64
    assert public["reference"]["published_at"] == "2026-12-28T02:00:00+00:00"
    # The common price and horizon are explicit; evaluation dates remain each report's.
    assert [row["reference"]["as_of"] for row in result["rows"]] == [
        "2026-12-26",
        "2026-12-27",
        "2026-12-26",
    ]
    assert private["reference"]["current_value_reproduced"]
    for subject, row in zip(raw["subjects"], result["rows"], strict=True):
        a = OwnerCashSensitivityInput.model_validate(subject["assumptions"])
        base = calculate_owner_cash_sensitivity(a)["base"]
        assert row["base"] == base
        assert "conditional_distribution_return_fraction_after_fees" not in base
        c, k, r, g = (
            a.terms.next_annual_owner_cash,
            a.terms.terminal_net_capital,
            a.terms.terminal_required_return_fraction,
            a.terms.perpetual_growth_fraction,
        )
        operations = {item["label"]: item["result"] for item in row["one_factor"]}
        assert set(operations) == {
            "owner_cash_reduction",
            "terminal_return_increase",
            "positive_net_capital_haircut",
        }
        with localcontext() as ctx:
            ctx.prec = 50
            required_terminal_equity = (
                a.quote_price_per_original_share * _D("1.003") / _D(".997")
            ) * a.terminal_original_share_equivalent_count
            assert _D(base["next_annual_owner_cash_required_at_target"]) == (
                required_terminal_equity - k
            ) * (r - g)
            years = _D((a.horizon_end - a.as_of).days) / 365
            assert _D(base["current_d0_value_per_original_share"]) == (
                (c / (r - g) + k)
                / a.terminal_original_share_equivalent_count
                / (_D("1.12") ** years)
            )

            def expected(cash, capital, rate, g=g, a=a):
                terminal = (
                    cash / (rate - g) + capital
                ) / a.terminal_original_share_equivalent_count
                return terminal * _D(".997") / (a.quote_price_per_original_share * _D("1.003")) - 1

            assert _D(
                operations["owner_cash_reduction"]["d0_return_fraction_after_fees"]
            ) == expected(c * _D(".9"), k, r)
            assert _D(
                operations["terminal_return_increase"]["d0_return_fraction_after_fees"]
            ) == expected(c, k, r + _D(".01"))
            stressed_k = k / 2 if k > 0 else k
            if k > 0:
                assert _D(
                    operations["positive_net_capital_haircut"]["d0_return_fraction_after_fees"]
                ) == expected(c, stressed_k, r)
            else:
                unavailable = next(
                    item
                    for item in row["one_factor"]
                    if item["label"] == "positive_net_capital_haircut"
                )
                assert unavailable["result"] is None
                assert unavailable["unavailable_reason"] == "no_positive_terminal_net_capital"
                assert "positive_net_capital_haircut" not in row["combined"]["applied_operations"]
            joint = row["combined"]["result"]
            assert _D(joint["d0_return_fraction_after_fees"]) == expected(
                c * _D(".9"), stressed_k, r + _D(".01")
            )
            assert _D(joint["terms"]["terminal_net_capital"]) == stressed_k
            assert _D(joint["terms"]["perpetual_growth_fraction"]) == g
        # The underlying calculation remains unchanged for each case and does
        # not turn the market required rate into an interest expense or D into price.
        assert _D(row["equity_discount"]["annual_fraction"]) == _D(".12")
    assert _D(third["base"]["terms"]["perpetual_growth_fraction"]) == 0


@pytest.mark.parametrize(
    "overrides",
    [
        {"market": "US", "currency": "USD"},
        {"quote_date": "2026-12-24"},
        {"horizon_end": "2028-01-01"},
        {"buy_fee_bps": "31"},
        {"sell_fee_bps": "31"},
    ],
)
def test_mixed_scopes_are_not_comparable(overrides):
    with pytest.raises(
        ValidationError, match="same market, currency, quote date, horizon and fees"
    ):
        _compare(_input(_subject("1001"), _subject("1002", **overrides)))


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("quote_price_per_original_share", "101"),
        ("as_of", "2026-12-27"),
        ("ticker", "1003"),
        ("share_class", "other"),
    ],
)
def test_reference_identity_must_not_be_relabelled(name, value):
    item = _subject("1001", public=True)
    item["assumptions"][name] = value
    with pytest.raises(ValueError, match="differ from the reference"):
        _compare(_input(item, _subject("1002")))


def test_mismatched_center_and_current_value_and_signature_fail():
    item = _subject("1001")
    item["center_label"] = "not the referenced case"
    with pytest.raises(ValueError, match="one reference scenario"):
        _compare(_input(item, _subject("1002")))

    item = _subject("1001")
    item["assumptions"]["terms"]["next_annual_owner_cash"] = "1100"
    with pytest.raises(ValueError, match="do not reproduce the reference center"):
        _compare(_input(item, _subject("1002")))

    item = _subject("1001")
    item["assumptions"]["equity_discount"]["annual_fraction"] = "0.13"
    with pytest.raises(ValueError, match="does not reproduce the reference current D0 value"):
        _compare(_input(item, _subject("1002")))

    item = _subject("1001")
    item["reference"]["record"]["assessment"]["rationale"] = "changed after review"
    with pytest.raises(ValidationError, match="review does not match"):
        _compare(_input(item, _subject("1002")))


def test_stress_does_not_silently_accept_another_return_or_distribution():
    for name, value in (
        ("target_period_d0_return_fraction", "0.1"),
        (
            "conditional_distribution",
            {"amount_per_original_share": "3", "eligibility_basis": "fixture"},
        ),
        (
            "alternatives",
            [
                {
                    "label": "extra",
                    "parameter": "terminal_net_capital",
                    "amount": "400",
                    "basis": "fixture",
                }
            ],
        ),
    ):
        item = _subject("1001")
        item["assumptions"][name] = value
        with pytest.raises(
            ValidationError, match="D0 break-even assumptions and only common alternatives"
        ):
            _compare(_input(item, _subject("1002")))

    with pytest.raises(ValidationError, match="one reference per security"):
        _compare(_input(_subject("1001"), _subject("1001", public=True)))

    item = _subject("1001", terms={"perpetual_growth_fraction": "0"})
    item["assumptions"]["cash_recovery"] = {
        "depressed_annual_owner_cash": "700",
        "depressed_cash_assumption": "same cash basis, temporary lower demand",
        "depressed_years": [1],
    }
    with pytest.raises(
        ValidationError, match="D0 break-even assumptions and only common alternatives"
    ):
        _compare(_input(item, _subject("1002")))

    item = _subject("1001")
    item["assumptions"]["finite_growth"] = {
        "starting_annual_owner_cash": "1000",
        "starting_cash_assumption": "explicit run-rate at horizon",
        "high_growth_fraction": ".05",
        "high_growth_years": 3,
        "high_growth_basis": "hypothetical higher growth for a finite duration",
    }
    with pytest.raises(
        ValidationError, match="D0 break-even assumptions and only common alternatives"
    ):
        _compare(_input(item, _subject("1002")))


def test_zero_operations_and_no_equity_discount_preserve_base_without_inventing_parity():
    raw = _input(
        _subject("1001", equity_discount=None, terms={"terminal_net_capital": "0"}),
        _subject("1002", equity_discount=None),
        stress={
            "owner_cash_reduction_fraction": "0",
            "terminal_return_increase_fraction": "0",
            "positive_net_capital_retained_fraction": "1",
        },
    )
    result = _compare(raw)
    for row in result["rows"]:
        assert not row["reference"]["current_value_reproduced"]
        assert "current_d0_value_per_original_share" not in row["base"]
        assert row["equity_discount"] is None
        for case in row["one_factor"]:
            if case["result"] is not None:
                assert (
                    case["result"]["d0_return_fraction_after_fees"]
                    == row["base"]["d0_return_fraction_after_fees"]
                )
        assert (
            row["combined"]["result"]["d0_return_fraction_after_fees"]
            == row["base"]["d0_return_fraction_after_fees"]
        )


def test_public_reference_identity_does_not_create_a_private_review():
    item = _subject("1001", public=True)
    item["reference"]["item"]["assessment_id"] = "not-an-assessment-id"
    with pytest.raises(ValueError, match="requires its assessment ID"):
        _compare(_input(item, _subject("1002")))


def test_comparison_known_at_does_not_look_through_later_reviews_or_publications():
    raw = _input(_subject("1001"), _subject("1002", public=True))
    raw["comparison_known_at"] = "2026-12-28T00:59:59Z"
    with pytest.raises(ValidationError, match="not assessed, reviewed or published"):
        _compare(raw)
    raw["comparison_known_at"] = "2026-12-28T01:59:59Z"
    with pytest.raises(ValidationError, match="not assessed, reviewed or published"):
        _compare(raw)
    raw["comparison_known_at"] = "2026-12-28T02:00:00Z"
    assert _compare(raw)["comparison_known_at"] == "2026-12-28T02:00:00+00:00"
    raw["subjects"][1]["reference"]["published_at"] = "2026-12-25T14:59:59Z"
    with pytest.raises(ValidationError, match="not assessed, reviewed or published"):
        _compare(raw)


def test_known_at_horizon_is_market_calendar_date_not_utc_day():
    raw = _input(_subject("1001"), _subject("1002", public=True))
    raw["comparison_known_at"] = "2027-12-30T14:59:59Z"
    assert _compare(raw)["comparison_known_at"] == "2027-12-30T14:59:59+00:00"
    raw["comparison_known_at"] = "2027-12-30T15:00:00Z"
    with pytest.raises(ValidationError, match="precede the horizon"):
        _compare(raw)
    raw["comparison_known_at"] = "2027-12-30T14:59:59"
    with pytest.raises(ValidationError, match="timezone"):
        _compare(raw)


def test_cli_comparison_preserves_read_only_inputs_and_existing_routes(
    tmp_path, capsys, monkeypatch
):
    def forbidden(*args, **kwargs):
        pytest.fail("stress comparison must not connect to a database or network")

    monkeypatch.setattr(sqlite3, "connect", forbidden)
    monkeypatch.setattr(socket, "socket", forbidden)
    data = _input(_subject("1001"), _subject("1002", public=True))
    path = tmp_path / "stress.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    before = path.read_bytes()
    args = ["investment-judgment", "calculate", "--owner-cash-stress-comparison", str(path)]
    assert app.main(args) == 0
    stdout = capsys.readouterr()
    assert not stdout.err
    result = json.loads(stdout.out)
    assert result == _compare(data)
    assert "current_price_parity_d0" in result["rows"][0]["base"]
    assert path.read_bytes() == before

    # Mutually exclusive with every other calculation, and the price sensitivity
    # options remain specific to the authored opportunity-fees operation.
    for option in (
        "--owner-cash-sensitivity",
        "--capital-replacement",
        "--earnings-sensitivity",
        "--cash-share-cb",
    ):
        assert app.main([*args, option, str(tmp_path / "not-read")]) == 2
        error = capsys.readouterr()
        assert not error.out
        assert "supply exactly one" in error.err
    assert app.main([*args, "--hypothetical-d0-entry-price", "100"]) == 2
    assert "--hypothetical-d0-entry-price requires --opportunity-fees" in capsys.readouterr().err

    data["comparison_known_at"] = "2026-12-28T01:59:59Z"
    path.write_text(json.dumps(data), encoding="utf-8")
    before = path.read_bytes()
    assert app.main(args) == 2
    error = capsys.readouterr()
    assert not error.out
    assert "not assessed, reviewed or published" in error.err
    assert path.read_bytes() == before

    data["comparison_known_at"] = "2026-12-28T03:00:00Z"
    data["subjects"][0]["reference"]["record"]["assessment"]["rationale"] = (
        "private-changed-raw-text"
    )
    path.write_text(json.dumps(data), encoding="utf-8")
    assert app.main(args) == 2
    error = capsys.readouterr()
    assert not error.out
    assert "invalid owner-cash stress comparison input" in error.err
    assert "private-changed-raw-text" not in error.err


def test_negative_residual_removes_only_that_stress_case_not_other_subjects(tmp_path, capsys):
    # C=1000, r-g=.08, so base business value is 12500. The same stress
    # reduces business value to 11250, 11111..., and 10000 (combined).
    combined_negative = _subject("1001", terms={"terminal_net_capital": "-10500"})
    zero = _subject("1002", terms={"terminal_net_capital": "-10000"})
    healthy = _subject("1003", public=True)
    individual_negative = _subject("1004", terms={"terminal_net_capital": "-12000"})
    # The unaffected row must retain exactly the existing calculation/output.
    healthy_before = _compare(_input(healthy, _subject("1005")))["rows"][0]
    data = _input(combined_negative, zero, healthy, individual_negative)
    path = tmp_path / "stress.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    before = path.read_bytes()
    assert (
        app.main(["investment-judgment", "calculate", "--owner-cash-stress-comparison", str(path)])
        == 0
    )
    captured = capsys.readouterr()
    assert not captured.err
    result = json.loads(captured.out)
    assert result == _compare(data)
    assert path.read_bytes() == before
    first, second, third, fourth = result["rows"]
    assert third == healthy_before
    unavailable = {"result": None, "unavailable_reason": "negative_residual_equity"}
    assert first["combined"] == {
        "applied_operations": ["owner_cash_reduction", "terminal_return_increase"],
        **unavailable,
    }
    assert _D(first["base"]["terminal_value_per_original_share"]) == 20
    assert all(item["result"] is not None for item in first["one_factor"][:2])
    assert _D(second["combined"]["result"]["terminal_value_per_original_share"]) == 0
    assert _D(second["combined"]["result"]["d0_return_fraction_after_fees"]) == -1
    assert _D(second["combined"]["result"]["target_d0_entry_price_max"]) == 0
    assert fourth["one_factor"] == [
        {"label": "owner_cash_reduction", **unavailable},
        {"label": "terminal_return_increase", **unavailable},
        {
            "label": "positive_net_capital_haircut",
            "result": None,
            "unavailable_reason": "no_positive_terminal_net_capital",
        },
    ]
    assert fourth["combined"] == first["combined"]

    # Neither a negative reference base nor a reference mismatch is a valid
    # row. Validation of the whole comparison must still fail closed.
    for terms, message in (
        ({"terminal_net_capital": "-12501"}, "negative residual equity"),
        ({"terminal_net_capital": "-10501"}, "do not reproduce the reference center"),
    ):
        invalid = deepcopy(data)
        invalid["subjects"][0]["assumptions"]["terms"].update(terms)
        with pytest.raises(ValueError, match=message):
            _compare(invalid)
