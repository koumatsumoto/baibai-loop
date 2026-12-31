"""The evaluation at the current price is independent of account or execution state."""

import json
from decimal import ROUND_DOWN, Context, Decimal, Inexact, localcontext

import pytest
from pydantic import ValidationError

from baibai_engine.investment_judgment.stock_assessment.scenario import Projection, two_case_balance
from baibai_engine.opportunities.model import (
    OpportunityAssessment,
    OpportunityReview,
    ReviewedOpportunity,
)


def draft(**overrides):
    data = {
        "market": "JP",
        "ticker": "SYN",
        "share_class": "ordinary",
        "currency": "JPY",
        "as_of": "2026-12-09",
        "quote_date": "2026-12-08",
        "quote_price": "100",
        "horizon_end": "2027-12-09",
        "author": "analyst",
        "conclusion": "supported",
        "rationale": "Operating cash flow improves after investment.",
        "countercase": "A fall in margin absorbs the recovery.",
        "revisit_when": "Next filing.",
        "evidence": [{"label": "Synthetic filing"}],
    }
    return OpportunityAssessment.model_validate(data | overrides)


def cleared(a, **overrides):
    r = OpportunityReview.model_validate(
        {
            "assessment_sha256": a.digest(),
            "reviewer": "reader",
            "reviewed_at": "2026-12-09T10:00:00Z",
        }
        | overrides
    )
    return ReviewedOpportunity(assessment=a, review=r)


def case(label, end, probability=None, dividend="0"):
    return {
        "label": label,
        "terminal_value": end,
        "distributions": dividend,
        "probability": probability,
    }


_UNCHANGED_COMPARISON_QUOTE = {
    "excluded_eligible_distribution_pv_per_share": "0",
    "evidence_label": "Synthetic filing",
}


def test_current_discount_and_horizon_return_are_different_quantities():
    a = draft(
        quote_price="80",
        current_value_per_share="100",
        ex_distribution_comparison=_UNCHANGED_COMPARISON_QUOTE,
        scenarios=[case("One conditional terminal outcome", "76", dividend="2")],
    )
    item = cleared(a).public_view().model_dump(mode="json")
    assert item["value_discount"] == "0.2"
    assert item["value_upside"] == "0.25"
    assert item["scenarios"][0]["profit_per_share"] == "-2"
    assert item["scenarios"][0]["return_fraction"] == "-0.025"
    assert item["scenarios"][0]["price_return_fraction"] == "-0.05"
    assert item["expected_return"] is None
    assert item["probability_of_gain"] is None


def test_value_can_be_supported_without_claiming_an_unknown_distribution_comparison():
    a = draft(
        ticker="1234",
        current_value_per_share="120",
        report_context={
            "company_overview": "Sells inspection gear and maintenance.",
            "finance_and_growth": "Cash supports value even without a distribution estimate.",
        },
        rationale="The supported lower bound exceeds the full quote. Distribution PV is unknown.",
        scenarios=[case("No distribution assumed", "125")],
    )
    a.require_new_reviewed_inputs()
    item = cleared(a).public_view()
    assert item.conclusion == "supported"
    assert item.current_value_per_share == "120"
    assert item.comparison_quote_price is item.value_discount is item.value_upside is None
    assert item.scenarios[0].price_return_fraction == "0.25"
    assert item.scenarios[0].return_fraction == "0.25"


def test_price_only_return_uses_signed_quote_and_terminal_not_dividend_adjusted_comparison():
    a = draft(
        quote_price="100",
        current_value_per_share="120",
        ex_distribution_comparison={
            "excluded_eligible_distribution_pv_per_share": "5",
            "evidence_label": "Synthetic filing",
        },
        scenarios=[case("Cash received", "96", dividend="6"), case("Cash excluded", "96")],
    )
    signed = a.digest()
    reviewed = cleared(a)
    public = reviewed.public_view()
    assert public.assessment_id == signed == a.digest()
    assert public.comparison_quote_price == "95"
    assert [row.price_return_fraction for row in public.scenarios] == ["-0.04", "-0.04"]
    assert [row.return_fraction for row in public.scenarios] == ["0.02", "-0.04"]
    assert [row.distributions for row in public.scenarios] == ["6", "0"]
    assert [row.profit_per_share for row in public.scenarios] == ["2", "-4"]
    assert a.draft_public_view() == public


def test_zero_common_residual_is_an_estimate_not_an_unknown_value_or_a_gain_probability():
    a = draft(
        quote_price="80",
        current_value_per_share="0",
        ex_distribution_comparison=_UNCHANGED_COMPARISON_QUOTE,
        conclusion="not_supported",
        rationale="The disclosed distribution waterfall leaves nothing for ordinary shareholders.",
    )
    item = cleared(a).public_view().model_dump(mode="json")
    assert item["current_value_per_share"] == "0"
    assert item["value_discount"] is None
    assert item["value_upside"] == "-1"
    assert item["expected_return"] is None
    assert item["probability_of_gain"] is None


def test_three_weighted_outcomes_do_not_confuse_bull_case_and_profit_probability():
    a = draft(
        market="US",
        currency="USD",
        ticker="SYN.A",
        share_class="A",
        gi_effect="Credit easing reduces refinancing cost in the base and upside cases.",
        scenarios=[
            case("up", "130", "0.2"),
            case("base", "100", "0.6", "2"),
            case("down", "85", "0.2"),
        ],
        probability_kind="subjective",
        probability_basis="Comparison with similar refinancing cycles.",
    )
    item = cleared(a).public_view().model_dump(mode="json")
    assert (
        item["expected_return"],
        item["expected_profit_per_share"],
        item["probability_of_gain"],
    ) == ("0.042", "4.2", "0.8")
    assert item["value_discount"] is None
    assert item["value_upside"] is None
    assert item["probability_kind"] == "subjective"
    assert item["scenarios"][0]["probability"] == "0.2"
    assert item["share_class"] == "A"
    assert item["gi_effect"] == a.gi_effect


def test_exact_finite_profit_distinguishes_gain_from_break_even_in_real_preview():
    # Accepted input precision: a tiny eligible distribution changes the sign,
    # not the economic size of a gain.
    inputs = dict(
        quote_price="10000000000",
        probability_kind="subjective",
        probability_basis="Synthetic scenario weights",
    )
    for distribution, expected in [("0", "0"), ("0.000000000000000001", "0.4")]:
        a = draft(
            **inputs,
            scenarios=[
                case("First", "10000000000", "0.4", distribution),
                case("Second", "9999999999", "0.6"),
            ],
        )
        digest = a.digest()
        view = cleared(a).public_view()
        assert view.assessment_id == digest
        assert a.draft_public_view() == view
        assert view.scenarios[0].profit_per_share == distribution
        assert view.probability_of_gain == expected


def test_exact_weighted_profit_is_not_rounded_to_zero():
    a = draft(
        scenarios=[
            case("Up", "100.999999999999999999", "0.500000000000000001"),
            case("Down", "98.999999999999999997", "0.499999999999999999"),
        ],
        probability_kind="subjective",
        probability_basis="Synthetic finite weights",
    )
    digest = a.digest()
    view = cleared(a).public_view()
    assert view.assessment_id == digest
    assert Decimal(view.expected_profit_per_share) == Decimal("2e-36")
    assert Decimal(view.expected_return) == Decimal("2e-38")
    assert view.probability_of_gain == "0.500000000000000001"


def test_projection_and_digest_preserve_default_ratio_under_other_decimal_context():
    a = draft(
        quote_price="3",
        current_value_per_share="7",
        ex_distribution_comparison=_UNCHANGED_COMPARISON_QUOTE,
        scenarios=[case("Up", "4", "0.4"), case("Equal", "3", "0.6")],
        probability_kind="subjective",
        probability_basis="Synthetic ratio",
    )
    digest = a.digest()
    baseline = cleared(a).public_view()
    # Keep the established repeating decimal serialization, not higher precision.
    assert baseline.scenarios[0].return_fraction == "0.3333333333333333333333333333"
    with localcontext(Context(prec=6, rounding=ROUND_DOWN, traps=[Inexact])):
        assert a.digest() == digest
        assert a.draft_public_view() == baseline == cleared(a).public_view()


@pytest.mark.parametrize("other", ["0.499999999999999999", "0.500000000000000001"])
def test_weight_validation_is_exact_under_low_precision(other):
    with (
        localcontext(Context(prec=6)),
        pytest.raises(ValidationError, match="weights must be complete and sum to one"),
    ):
        draft(
            scenarios=[case("Up", "110", "0.5"), case("Down", "90", other)],
            probability_kind="subjective",
            probability_basis="Synthetic invalid finite weights",
        )


def test_valid_finite_weights_and_amount_carry_survive_ambient_traps():
    amount = "999999999999999999999999999999.999999999999999999"
    # The terminal plus distribution carry an integer digit before subtracting
    # the smallest positive quote. Construction and projection are ambient-independent.
    with localcontext(Context(prec=6, traps=[Inexact])):
        a = draft(
            quote_price="0.000000000000000001",
            scenarios=[
                case("Up", amount, "0.999999999999999999", amount),
                case("Equal", "0.000000000000000001", "0.000000000000000001"),
            ],
            probability_kind="subjective",
            probability_basis="Synthetic valid finite weights",
        )
        view = cleared(a).public_view()
    assert (
        view.scenarios[0].profit_per_share == "1999999999999999999999999999999.999999999999999997"
    )
    assert view.probability_of_gain == "0.999999999999999999"


@pytest.mark.parametrize(
    ("up", "down", "prob", "other", "expected"),
    [("110", "30", "0.8", "0.2", "-0.06"), ("180", "85", "0.4", "0.6", "0.23")],
)
def test_win_probability_alone_does_not_rank_expected_return(up, down, prob, other, expected):
    item = (
        cleared(
            draft(
                scenarios=[case("up", up, prob), case("down", down, other)],
                probability_kind="subjective",
                probability_basis="Named comparable cases.",
            )
        )
        .public_view()
        .model_dump(mode="json")
    )
    assert item["expected_return"] == expected
    assert item["probability_of_gain"] == prob


@pytest.mark.parametrize("base_wins", [True, False])
def test_jp_research_break_even_weight_and_reviewed_expected_return_agree(base_wins):
    # Common quote/horizon: after its distribution one share ends at 130 or 90 yen.
    terminals = ("128", "88") if base_wins else ("88", "128")
    projections = [
        Projection.model_validate(
            dict(
                terminal_value_per_share_yen=v,
                cash_distribution_per_share_yen="2",
                calculation="Synthetic two-case payoff",
                source_ids=["fixture"],
            )
        )
        for v in terminals
    ]
    boundary = two_case_balance(
        *projections,
        price_yen=Decimal(100),
        horizon_months=12,
        required_annual_return_pct=Decimal(8),
    )["nominal_cash"]
    assert boundary["condition"] == ("minimum_base_weight" if base_wins else "maximum_base_weight")
    threshold = Decimal(boundary["break_even_base_weight_pct"]) / 100
    assert threshold == Decimal("0.25" if base_wins else "0.75")
    for offset, expected in [("-0.05", "-0.02"), ("0", "0"), ("0.05", "0.02")]:
        weight = threshold + Decimal(offset) * (1 if base_wins else -1)
        rows = [
            case(name, end, str(p), dividend="2")
            for name, end, p in zip(("base", "other"), terminals, (weight, 1 - weight), strict=True)
        ]
        view = (
            cleared(
                draft(
                    scenarios=rows,
                    probability_kind="subjective",
                    probability_basis="Synthetic scenario weights.",
                )
            )
            .public_view()
            .model_dump(mode="json")
        )
        assert view["expected_return"] == expected
        assert Decimal(view["probability_of_gain"]) == (weight if base_wins else 1 - weight)


def test_perspectives_are_authored_research_not_a_profit_probability_or_an_average():
    neutral = {
        "model_id": "social_trends",
        "strength": 0,
        "confidence": "high",
        "summary": "制度改正の対象外で、売上への直接影響はない。",
    }
    supportive = {
        "model_id": "company_financials",
        "strength": 2,
        "confidence": "low",
        "summary": "設備投資後の現金は増えたが、運転資金の季節性が残る。",
    }
    old = draft()
    # The reviewed digest from before model assessments existed.
    assert old.digest() == "400747c5c29227eeab2ce6027ff2f4cd164bbc6997b4dbf4b3f9e4f2b9e1deae"
    assert draft(model_assessments=[]).digest() == old.digest()
    assert "model_assessments" not in cleared(old).public_view().model_dump(mode="json")
    a = draft(model_assessments=[neutral, supportive])
    reviewed = cleared(a)
    view = reviewed.public_view().model_dump(mode="json")
    assert view["model_assessments"] == [neutral, supportive]
    assert view["probability_of_gain"] is None
    assert view["expected_return"] is None
    assert reviewed.assessment_id != old.digest()
    with pytest.raises(ValidationError, match="exact assessment"):
        ReviewedOpportunity(assessment=draft(model_assessments=[neutral]), review=reviewed.review)
    with pytest.raises(ValidationError, match="one assessment per model"):
        draft(model_assessments=[neutral, neutral])
    with pytest.raises(ValidationError, match="attributed evidence"):
        draft(conclusion="undetermined", evidence=[], model_assessments=[supportive])


@pytest.mark.parametrize(
    "change",
    [{"strength": 3}, {"strength": True}, {"confidence": "0.8"}, {"summary": "   "}],
)
def test_perspective_rejects_invalid_direction_confidence_and_empty_explanation(change):
    row = {
        "model_id": "market_context",
        "strength": -1,
        "confidence": "low",
        "summary": "金利上昇。",
    }
    with pytest.raises(ValidationError):
        draft(model_assessments=[row | change])


def test_reviewing_a_headwind_does_not_reprice_the_same_weighted_scenarios():
    inputs = {
        "quote_price": "80",
        "current_value_per_share": "100",
        "ex_distribution_comparison": _UNCHANGED_COMPARISON_QUOTE,
        "scenarios": [case("up", "100", "0.6"), case("down", "70", "0.4")],
        "probability_kind": "subjective",
        "probability_basis": "Demand assumptions in the issuer outlook.",
    }
    headwind = {
        "model_id": "market_context",
        "strength": -2,
        "confidence": "high",
        "summary": "金利上昇は強い逆風。想定済みのためシナリオは据え置く。",
    }
    before = cleared(draft(**inputs)).public_view().model_dump(mode="json")
    after = (
        cleared(draft(**inputs, model_assessments=[headwind])).public_view().model_dump(mode="json")
    )
    assert (before["value_discount"], before["value_upside"]) == ("0.2", "0.25")
    assert (before["expected_profit_per_share"], before["expected_return"]) == ("8", "0.1")
    assert before["probability_of_gain"] == "0.6"
    assert after.pop("model_assessments") == [headwind]
    assert after.pop("assessment_id") != before.pop("assessment_id")
    assert after == before


def test_no_model_is_unknown_not_a_zero_expectation():
    unknown = (
        cleared(draft(conclusion="undetermined", evidence=[])).public_view().model_dump(mode="json")
    )
    assert unknown["scenarios"] == []
    assert unknown["expected_profit_per_share"] is None
    assert unknown["expected_return"] is None
    assert unknown["probability_of_gain"] is None
    even = (
        cleared(
            draft(
                scenarios=[case("break even", "100", "1")],
                probability_kind="observed",
                probability_basis="Synthetic exhaustive example.",
            )
        )
        .public_view()
        .model_dump(mode="json")
    )
    assert even["expected_return"] == even["probability_of_gain"] == "0"


@pytest.mark.parametrize(
    "estimate",
    [
        {"current_value_per_share": "110"},
        {"current_value_per_share": "0"},
        {"scenarios": [case("recovery", "120")]},
        {
            "scenarios": [case("recovery", "120", "1")],
            "probability_kind": "subjective",
            "probability_basis": "Author judgment.",
        },
    ],
)
def test_undetermined_is_not_a_way_to_publish_unsourced_quantitative_forecasts(estimate):
    with pytest.raises(ValidationError, match="attributed evidence"):
        draft(conclusion="undetermined", evidence=[], **estimate)
    # Uncertain conclusions may still have evidenced conditional outcomes.
    assert (
        cleared(draft(conclusion="undetermined", **estimate))
        .public_view()
        .model_dump(mode="json")["conclusion"]
        == "undetermined"
    )


@pytest.mark.parametrize(
    "changes",
    [
        {"scenarios": [case("up", "120", "0.5"), case("down", "90")]},
        {"scenarios": [case("up", "120", "0.7"), case("down", "90", "0.4")]},
        {"scenarios": [case("up", "120", "1")], "probability_basis": None},
        {"scenarios": [], "probability_kind": "subjective"},
    ],
)
def test_incomplete_or_unsupported_weights_are_not_silently_normalized(changes):
    with pytest.raises(ValidationError, match=r"weights|basis"):
        draft(**({"probability_kind": "subjective", "probability_basis": "Example."} | changes))


@pytest.mark.parametrize(
    "changes",
    [
        {"currency": "USD"},
        {"as_of": 1796774400},
        {"quote_date": "2026-12-08T00:00:00"},
        {"horizon_end": "2026-12-08"},
        {"quote_date": "2026-12-10"},
        {"quote_price": "0"},
        {"quote_price": 100.0},
        {"quote_price": "NaN"},
        {"current_value_per_share": "-1"},
        {"quote_price": "1e+1000000000"},
        {"quote_price": "1e-1000000000"},
        {"quote_price": "1" * 500},
        {"evidence": []},
        {"conclusion": "not_supported", "evidence": []},
        {"cash_balance": "0"},
        {"portfolio": {}},
        {"order_quantity": 5},
    ],
)
def test_incompatible_measurements_and_non_research_contracts_are_rejected(changes):
    with pytest.raises(ValidationError):
        draft(**changes)


@pytest.mark.parametrize(
    "url",
    [
        "https://localhost:8000/object",
        "https://foo.internal/data",
        "https://127.0.0.1/file",
        "https://user:password@www.sec.gov/file",
        "https://www.sec.gov/file?X-Amz-Signature=secret",
        "http://www.sec.gov/file",
        "http://www.mof.go.jp/tax_policy/tax_reform/index.html",
        "https://www.sec.gov/file#token=secret",
        "https://www2.census.gov/retail/releases/historical/marts/adv2610.pdf?format=pdf",
        "https://www2.census.gov/retail/releases/historical/marts/adv2610.pdf#page=5",
        (
            "https://www.jpx.co.jp/automation/markets/statistics-equities/daily/files/"
            "202610/stq_20261022.pdf#page=28"
        ),
    ],
)
def test_only_deliberately_public_source_permalinks_cross_boundary(url):
    with pytest.raises(ValidationError, match="permalink"):
        draft(evidence=[{"label": "Filing", "public_url": url}])


def test_only_digest_matched_independently_reviewed_current_data_is_projected():
    a = draft(
        evidence=[
            {
                "label": "Filing",
                "public_url": "https://www.sec.gov/Archives/edgar/data/1234/report.htm",
            }
        ]
    )
    published = cleared(a)
    item = published.public_view().model_dump(mode="json")
    assert published.assessment_id == a.digest() == item["assessment_id"]
    assert (
        item["evidence"][0]["public_url"]
        == "https://www.sec.gov/Archives/edgar/data/1234/report.htm"
    )
    assert {"author", "review", "reviewer", "assessment_sha256"}.isdisjoint(item)
    assert (
        ReviewedOpportunity.model_validate_json(published.model_dump_json())
        .public_view()
        .model_dump(mode="json")
        == item
    )
    assert (
        OpportunityAssessment.model_validate_json(
            json.dumps(dict(reversed(list(a.model_dump(mode="json").items()))))
        ).digest()
        == a.digest()
    )
    assert draft(quote_price="100.000").digest() == draft(quote_price="100").digest()
    with pytest.raises(ValidationError, match="exact assessment"):
        ReviewedOpportunity(assessment=draft(quote_price="99"), review=published.review)
    with pytest.raises(ValidationError, match="different from the author"):
        cleared(a, reviewer=a.author.upper())
    with pytest.raises(ValidationError, match="timezone"):
        cleared(a, reviewed_at="2026-12-09T10:00:00")
    with pytest.raises(ValidationError, match="frozen"):
        a.conclusion = "not_supported"


def test_review_date_is_checked_in_the_quoted_market_not_utc_or_the_reviewers_zone():
    dt = "2026-12-09T02:00:00Z"  # 11:00 in Tokyo, 21:00 on the previous day in New York.
    assert cleared(draft(), reviewed_at=dt).public_view().model_dump(mode="json")["market"] == "JP"
    with pytest.raises(ValidationError, match="precedes"):
        cleared(draft(market="US", currency="USD"), reviewed_at=dt)


@pytest.mark.parametrize(
    ("field", "label"), [("company_name", "架空精機株式会社"), ("sector", "精密機器")]
)
def test_issuer_label_is_reviewed_not_an_instrument_key_or_a_valuation_input(field, label):
    old = draft()
    named = draft(**{field: f"  {label}  "})
    original = cleared(old).public_view().model_dump(mode="json")
    updated = cleared(named).public_view().model_dump(mode="json")
    assert field not in original
    assert field not in old.model_dump(mode="json")
    assert updated.pop(field) == label
    assert updated.pop("assessment_id") != original.pop("assessment_id")
    assert updated == original
    with pytest.raises(ValidationError, match="exact assessment"):
        ReviewedOpportunity(assessment=named, review=cleared(old).review)
    with pytest.raises(ValidationError, match="attributed evidence"):
        draft(**{field: label}, conclusion="undetermined", evidence=[])
    with pytest.raises(ValidationError):
        draft(**{field: "   "})


def test_us_listing_is_optional_but_bound_to_the_reviewed_class_and_source():
    identity = {"market": "US", "currency": "USD", "ticker": "BRK.B", "share_class": "B"}
    old = draft(**identity)
    assert old.digest() == "dca9a71211f49c501de663d24fe9445bb18d6964c3906cb8fc7d383a4079837d"
    assert "primary_mic" not in cleared(old).public_view().model_dump(mode="json")
    listed = draft(**identity, primary_mic="XNYS")
    item = cleared(listed).public_view().model_dump(mode="json")
    assert (item["ticker"], item["share_class"], item["primary_mic"]) == ("BRK.B", "B", "XNYS")
    with pytest.raises(ValidationError, match="exact assessment"):
        ReviewedOpportunity(assessment=listed, review=cleared(old).review)
    with pytest.raises(ValidationError):
        draft(**identity, primary_mic="NASDAQ")
    with pytest.raises(ValidationError, match="US"):
        draft(primary_mic="XNAS")
    with pytest.raises(ValidationError, match="attributed evidence"):
        draft(**identity, primary_mic="XNYS", conclusion="undetermined", evidence=[])


def test_current_identity_is_market_specific_and_does_not_guess_provider_aliases():
    assert draft(ticker="334A").ticker == "334A"
    assert draft(ticker="BRK.B", share_class="b", market="US", currency="USD").share_class == "B"
    assert draft(ticker="TAP.A", share_class="A", market="US", currency="USD").ticker == "TAP.A"
    assert draft(share_class="ORDINARY").digest() == draft(share_class="ordinary").digest()
    with pytest.raises(ValidationError, match="pattern"):
        draft(ticker="tap.a")
    with pytest.raises(ValidationError, match="source identifier"):
        draft(share_class="common shares class A")


_JPX_DAILY_PDF_DIR = "https://www.jpx.co.jp/automation/markets/statistics-equities/daily/files"
_CENSUS_MARTS_DIR = "https://www2.census.gov/retail/releases/historical/marts"


@pytest.mark.parametrize(
    ("url", "share"),
    [
        ("https://fred.stlouisfed.org/series/DGS10", True),
        (
            "https://www.mof.go.jp/tax_policy/tax_reform/outline/fy2027/shouhizei_seirei_syourei/index.html",
            True,
        ),
        ("https://www.mof.go.jp/tax_policy_private/report.html", False),
        ("https://www.mof.go.jp/tax_policy/%2e%2e/private/report.html", False),
        ("https://www.mof.go.jp.example.com/tax_policy/report.html", False),
        ("https://www.mhlw.go.jp/stf/newpage_77601.html", True),
        ("https://www.mhlw.go.jp/content/11800000/001687558.pdf", True),
        ("https://www.mhlw.go.jp/stf/seisakunitsuite/bunya/0000212398.html", True),
        ("https://www.mhlw.go.jp/stf/newpage_latest.html", False),
        ("https://www.mhlw.go.jp/content/11800000/001687558.zip", False),
        ("https://www.mhlw.go.jp/content/private/report.pdf", False),
        ("https://www.mhlw.go.jp/stf/seisakunitsuite/private/report.html", False),
        ("https://www.mhlw.go.jp/stf/seisakunitsuite/bunya/../private/report.html", False),
        ("https://www.mhlw.go.jp.example.com/stf/newpage_77601.html", False),
        (
            "https://www.pmi.spglobal.com/Public/Home/PressRelease/60d8366918004bd8bcdeb51eae94f575",
            True,
        ),
        ("https://www.pmi.spglobal.com/Public/Home/PressRelease/latest", False),
        (
            "https://www.pmi.spglobal.com/Public/Home/Download/60d8366918004bd8bcdeb51eae94f575",
            False,
        ),
        (
            "https://www.spglobal.com/Public/Home/PressRelease/60d8366918004bd8bcdeb51eae94f575",
            False,
        ),
        ("https://www.jpx.co.jp/markets/equities/suspended/view.html", True),
        ("https://www.jpx.co.jp/private/report.html", False),
        ("https://www2.jpx.co.jp/disc/issuer.pdf", True),
        ("https://www2.jpx.co.jp/private/issuer.pdf", False),
        ("https://www.boj.or.jp/statistics/price.pdf?", False),
        ("https://www.boj.or.jp/statistics/price.pdf#", False),
        ("https://www.boj.or.jp/statistics/a%2f%2e%2e/private.pdf", False),
        ("https://www.boj.or.jp/statistics/%5c..%5cprivate.pdf", False),
        ("https://www.boj.or.jp/statistics/invalid%zz.pdf", False),
        ("https://www.boj.or.jp/statistics/invalid%FF.pdf", False),
        ("https://www.mhlw.go.jp:443/stf/newpage_77601.html", False),
        (f"{_JPX_DAILY_PDF_DIR}/202610/stq_20261022.pdf", True),
        (f"{_JPX_DAILY_PDF_DIR}/202609/stq_20261022.pdf", False),
        (f"{_JPX_DAILY_PDF_DIR}/202610/report.pdf", False),
        ("https://disclosure2dl.edinet-fsa.go.jp/searchdocument/pdf/S100Z7NE.pdf", True),
        ("https://disclosure2dl.edinet-fsa.go.jp/searchdocument/pdf/latest.pdf", False),
        ("https://disclosure2dl.edinet-fsa.go.jp/searchdocument/list/S100Z7NE.pdf", False),
        (
            "https://www.federalregister.gov/documents/2024/02/08/2024-00895/medicare-and-medicaid-programs-patient-protection-and-affordable-care-act-advancing-interoperability",
            True,
        ),
        (
            "https://www.federalregister.gov/documents/2026/11/25/2026-23960/medicare-program-contract-year-2028-policy-and-technical-changes-to-the-medicare-advantage-program",
            True,
        ),
        ("https://www.federalregister.gov/d/2026-23960", False),
        (
            "https://www.federalregister.gov/documents/full_text/html/2026/11/25/2026-23960.html",
            False,
        ),
        (
            "https://www.federalregister.gov:443/documents/2026/11/25/2026-23960/medicare-program-contract-year-2028-policy-and-technical-changes-to-the-medicare-advantage-program",
            False,
        ),
        (
            "https://www.federalregister.gov/documents/2026/11/25/2026-23960/medicare-program-contract-year-2028-policy-and-technical-changes-to-the-medicare-advantage-program/",
            False,
        ),
        (f"{_CENSUS_MARTS_DIR}/adv2610.pdf", True),
        (f"{_CENSUS_MARTS_DIR}/adv2609.pdf", True),
        (f"{_CENSUS_MARTS_DIR}/adv2613.pdf", False),
        (f"{_CENSUS_MARTS_DIR}/rs2609.xlsx", False),
        (f"{_CENSUS_MARTS_DIR}/other/../adv2610.pdf", False),
        (f"{_CENSUS_MARTS_DIR}/adv2610.pdf?", False),
        (f"{_CENSUS_MARTS_DIR}/adv2610.pdf#", False),
        ("https://www2.census.gov:443/retail/releases/historical/marts/adv2610.pdf", False),
        ("https://www.census.gov/retail/marts/www/marts_current.pdf", False),
        ("https://www.sec.gov/private/report", False),
        ("https://www.sec.gov/Archives/edgar/data/../../private/path", False),
        ("https://example.com/opaque/document-id", False),
        ("https://docs.google.com/document/d/nonpublic", False),
        ("https://bucket.r2.cloudflarestorage.com/object", False),
    ],
)
def test_public_evidence_projects_only_known_document_links_and_preserves_authored_source(
    url, share
):
    a = draft(evidence=[{"label": "Cited material", "public_url": url}])
    item = cleared(a).public_view().model_dump(mode="json")
    assert item["evidence"] == [{"label": "Cited material", "public_url": url if share else None}]
    assert a.evidence[0].public_url == url
    if not share:
        assert url not in json.dumps(item)


def test_report_context_is_required_for_new_reviews_and_separate_from_valuation():
    draft(ticker="1234").require_new_reviewed_inputs()  # Unvalued research remains saveable.
    valuation = {
        "ticker": "1234",
        "current_value_per_share": "120",
        "ex_distribution_comparison": _UNCHANGED_COMPARISON_QUOTE,
    }
    previous = draft(**valuation)
    assert "report_context" not in previous.model_dump(mode="json")
    assert "report_context" not in cleared(previous).public_view().model_dump(mode="json")
    with pytest.raises(ValueError, match="valued assessment requires report_context"):
        previous.require_new_reviewed_inputs()

    context = {
        "company_overview": "Sells inspection gear and earns recurring maintenance fees.",
        "finance_and_growth": "Maintenance revenue rose and offset weaker equipment sales.",
    }
    a = draft(**valuation, report_context=context)
    a.require_new_reviewed_inputs()
    view = cleared(a).public_view().model_dump(mode="json")
    assert view["report_context"] == context
    assert view["rationale"] == cleared(previous).public_view().model_dump(mode="json")["rationale"]
    assert a.digest() != previous.digest()

    # Old reviewed JSON keeps exactly the same digest and public projection.
    old_digest = a.digest()
    old_public = cleared(a).public_view().model_dump(mode="json")
    null_background = draft(**valuation, report_context=context | {"company_background": None})
    assert null_background.digest() == old_digest
    assert cleared(null_background).public_view().model_dump(mode="json") == old_public
    assert "company_background" not in a.model_dump(mode="json")["report_context"]

    background = (
        "The company began as a parts maker before developing its own inspection equipment."
    )
    new_context = context | {"company_background": background}
    updated = draft(**valuation, report_context=new_context)
    updated.require_new_reviewed_inputs()
    assert updated.digest() != old_digest
    updated_view = cleared(updated).public_view().model_dump(mode="json")
    assert updated_view["report_context"] == new_context
    assert updated_view["current_value_per_share"] == old_public["current_value_per_share"]
    assert updated_view["value_discount"] == old_public["value_discount"]
    with pytest.raises(ValidationError, match="company_background"):
        draft(**valuation, report_context=context | {"company_background": ""})
    with pytest.raises(ValidationError, match="finance_and_growth"):
        draft(report_context={"company_overview": context["company_overview"]})
