"""Accepted US filing inputs admit the same independent hypotheses as JP."""

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from json import dumps, loads
from zoneinfo import ZoneInfo

import pytest
from tests.engine.machine_analysis.observations.financials.test_sec_fiscal_observations import (
    _ALPHABET,
    _CUTOFF,
    _quarter,
    _subjects,
)
from tests.engine.machine_analysis.screening import test_financial_growth as jp

from baibai_engine.machine_analysis.observations.financials.sec_companyfacts import (
    SecIssuerUsdObservation,
    SecPublicFilingObservation,
    SecReportedDuration,
)
from baibai_engine.machine_analysis.observations.financials.sec_fiscal_observations import (
    observe_sec_issuer_financials,
)
from baibai_engine.machine_analysis.screening.policies.us_financial_discovery import (
    USIssuerCapitalization,
    USOperatingRecovery,
    USQuarterEndEquity,
    USTTMOperatingIncome,
    evaluate_us_financial_discovery,
)

_SESSION = date(2026, 11, 27)
_CLOSE = datetime(2026, 11, 27, 13, tzinfo=ZoneInfo("America/New_York"))


def _issuer(*, sales=(100, 120), income=(10, 30), replace_revenue_tag=False):
    source = _quarter(_ALPHABET)
    inputs = loads(source.capture.body)
    gaap = inputs["facts"]["us-gaap"]
    new_revenue, old_revenue, *_ = gaap["Revenues"]["units"]["USD"]
    current_source = {k: v for k, v in new_revenue.items() if k != "val"}
    prior_source = {k: v for k, v in old_revenue.items() if k != "val"}
    gaap["Revenues"]["units"]["USD"] = [
        {**fact, "val": value}
        for fact, value in ((prior_source, sales[0]), (current_source, sales[1]))
        if value is not None
    ]
    if replace_revenue_tag:
        prior = gaap["Revenues"]["units"]["USD"].pop(0)
        gaap["RevenueFromContractWithCustomerExcludingAssessedTax"] = {"units": {"USD": [prior]}}
    gaap["OperatingIncomeLoss"] = {
        "units": {
            "USD": [
                {**fact, "val": value}
                for fact, value in ((prior_source, income[0]), (current_source, income[1]))
                if value is not None
            ]
        }
    }
    body = dumps(inputs).encode()
    source = replace(
        source, capture=replace(source.capture, body=body, body_sha256=sha256(body).hexdigest())
    )
    (issuer,) = observe_sec_issuer_financials(
        _subjects(_ALPHABET, "GOOG", "GOOGL"), {_ALPHABET: source}, cutoff=_CUTOFF
    )
    assert issuer.periodic_accession is not None
    assert issuer.periodic_period_end is not None
    return issuer


def _inputs(issuer):
    end = issuer.periodic_period_end
    return {
        "issuer": issuer,
        "common_stock": True,
        "operating_margin_applicable": True,
        "equity": USQuarterEndEquity(
            issuer.issuer_cik, issuer.periodic_accession, end, Decimal(500)
        ),
        "annual": USTTMOperatingIncome(
            issuer.issuer_cik,
            SecReportedDuration(end - timedelta(days=363), end),
            Decimal(90),
        ),
        "capitalization": USIssuerCapitalization(issuer.issuer_cik, _SESSION, Decimal(1000)),
        "price_close_at": _CLOSE,
    }


@pytest.mark.parametrize(
    ("sales", "income", "annual", "paths"),
    [
        ((100, 120), (10, 30), 90, ("profit_growth", "operating_recovery")),
        ((100, 120), (10, 12), 90, ("profit_growth",)),
        ((100, 120), (10, 30), -90, ("operating_recovery",)),
        ((100, 120), (10, 12), -90, ()),
        ((100, 120), (-15, -5), -90, ("operating_recovery",)),
        ((100, 120), (-15, 0), -90, ("operating_recovery",)),
    ],
)
def test_growth_hypotheses_match_jp_without_any_technical_or_price_data(
    sales, income, annual, paths
):
    values = _inputs(_issuer(sales=sales, income=income))
    values.update(annual=replace(values["annual"], amount_usd=Decimal(annual)), capitalization=None)
    result = evaluate_us_financial_discovery("GOOGL", **values)

    data = jp.payloads()
    margins = tuple(profit / revenue for profit, revenue in zip(income, sales, strict=True))
    for metric, (before, after) in (
        ("sales", sales),
        ("operating_profit", income),
        ("operating_margin", margins),
    ):
        jp.current(data, "quarter")["metrics"][metric]["value"] = after
        jp.change(data, metric).update(from_value=before, to_value=after, difference=after - before)
    jp.current(data, "annual_ttm")["metrics"]["operating_profit"]["value"] = annual
    assert result.growth == jp.evaluate(data)
    assert result.growth.matched_paths == paths
    assert result.admits_research is bool(paths)
    assert result.operating_recovery is None
    assert result.recovery_input_gap is None


@pytest.mark.parametrize("equity", [-1, 0])
def test_observed_nonpositive_equity_keeps_profit_growth_but_not_growth_recovery(equity):
    values = _inputs(_issuer())
    values.update(equity=replace(values["equity"], amount_usd=Decimal(equity)), capitalization=None)
    result = evaluate_us_financial_discovery("GOOGL", **values)

    data = jp.payloads()
    jp.current(data, "balance")["metrics"]["net_assets"]["value"] = equity
    assert result.growth == jp.evaluate(data)
    assert result.growth.matched_paths == ("profit_growth",)
    assert result.admits_research
    assert result.operating_recovery is None
    assert result.recovery_input_gap is None


def test_missing_operating_profit_is_not_break_even_in_either_market():
    values = _inputs(_issuer(sales=(100, 120), income=(-15, None)))
    values.update(annual=replace(values["annual"], amount_usd=Decimal(-90)), capitalization=None)
    result = evaluate_us_financial_discovery("GOOGL", **values)

    data = jp.payloads()
    jp.current(data, "annual_ttm")["metrics"]["operating_profit"]["value"] = -90
    quarter = jp.current(data, "quarter")["metrics"]
    quarter["sales"]["value"] = 120
    jp.change(data, "sales").update(from_value=100, to_value=120, difference=20, rate=0.2)
    for metric, prior in (("operating_profit", -15), ("operating_margin", -0.15)):
        quarter[metric].update(value=None, reason="operand_unavailable")
        jp.change(data, metric).update(
            from_value=prior,
            to_value=None,
            difference=None,
            rate=None,
            reason="operand_unavailable",
        )
    assert result.growth == jp.evaluate(data)
    assert result.growth.state == "input_unresolved"
    assert not result.growth.matched_paths
    assert "quarter_operating_profit_observed" in result.growth.missing
    assert result.operating_recovery is None
    assert not result.admits_research


def test_operating_recovery_is_independent_of_growth_and_uses_only_same_session_issuer_cap():
    values = _inputs(_issuer())
    values["annual"] = replace(values["annual"], amount_usd=Decimal(-1))
    values["equity"] = replace(values["equity"], amount_usd=Decimal(-1))
    original = values["capitalization"]
    result = evaluate_us_financial_discovery("GOOG", **values)
    assert result.growth.state == "not_selected"
    assert result.operating_recovery == USOperatingRecovery(Decimal("0.02"), Decimal("0.15"))
    assert result.admits_research
    assert result.recovery_input_gap is None
    for wrong in (
        None,
        replace(original, price_session=_SESSION - timedelta(days=1)),
        replace(original, issuer_cik="0000000000"),
        replace(original, amount_usd=Decimal(0)),
        replace(original, amount_usd=Decimal("NaN")),
    ):
        result = evaluate_us_financial_discovery("GOOG", **{**values, "capitalization": wrong})
        assert result.operating_recovery is None
        assert result.recovery_input_gap == "issuer_capitalization_unverified"
        assert not result.admits_research


def test_older_price_does_not_gain_a_quarter_published_after_that_session():
    values = _inputs(_issuer(sales=(100, 100)))
    # The fiscal quarter had already ended but the filing was not published until Aug 26.
    session = date(2026, 8, 25)
    values.update(
        price_close_at=datetime(2026, 8, 25, 20, tzinfo=UTC),
        capitalization=replace(values["capitalization"], price_session=session),
    )
    values["equity"] = replace(values["equity"], amount_usd=Decimal(-1))
    for cap in (values["capitalization"], None):
        result = evaluate_us_financial_discovery("GOOG", **{**values, "capitalization": cap})
        assert result.operating_recovery is None
        assert result.recovery_input_gap is None


@pytest.mark.parametrize("minutes", [-1, 0, 1], ids=["before-close", "at-close", "after-close"])
@pytest.mark.parametrize("witness", ["release", "public-index"])
def test_price_relative_recovery_needs_public_witness_by_exact_ny_close(minutes, witness):
    available = _CLOSE.astimezone(UTC) + timedelta(minutes=minutes)
    issuer = _issuer(sales=(100, 100))

    def revised(amount):
        if not isinstance(amount, SecIssuerUsdObservation):
            return amount
        filing = replace(
            amount.filing,
            accepted_at=available - timedelta(minutes=1),
            published_at=available if witness == "release" else None,
            publication_ref="exact-publication" if witness == "release" else None,
        )
        index = (
            SecPublicFilingObservation(
                filing.issuer_cik,
                filing.accession,
                available,
                "fixture-index",
                "https://www.sec.gov/Archives/edgar/daily-index/2026/QTR4/master.20261127.idx",
                issuer.periodic_period_end,
            )
            if witness == "public-index"
            else None
        )
        return replace(amount, filing=filing, publicly_observed_by=index)

    assert not isinstance(issuer.periodic, str)
    issuer = replace(
        issuer,
        periodic=tuple(
            replace(row, current=revised(row.current), prior=revised(row.prior))
            for row in issuer.periodic
        ),
    )
    values = _inputs(issuer)
    growth = evaluate_us_financial_discovery("GOOG", **values).growth
    assert growth.state == "research_candidate"  # Later information is valid without a price.
    values["equity"] = replace(values["equity"], amount_usd=Decimal(-1))
    result = evaluate_us_financial_discovery("GOOG", **values)
    assert (result.operating_recovery is not None) is (minutes <= 0)
    assert result.admits_research is (minutes <= 0)
    missing = evaluate_us_financial_discovery("GOOG", **{**values, "capitalization": None})
    assert missing.recovery_input_gap == (
        "issuer_capitalization_unverified" if minutes <= 0 else None
    )


@pytest.mark.parametrize("bad_equity", [None, {"accession": "different"}, {"period_end": _SESSION}])
def test_unverified_balance_is_missing_not_zero(bad_equity):
    values = _inputs(_issuer())
    values["equity"] = None if bad_equity is None else replace(values["equity"], **bad_equity)
    values["capitalization"] = None
    result = evaluate_us_financial_discovery("GOOGL", **values)
    assert result.growth.state == "input_unresolved"
    assert "positive_net_assets" in result.growth.missing
    assert not result.admits_research


@pytest.mark.parametrize(
    ("sales", "income"),
    [
        ((100, 95), (10, 7)),
        ((21_415, 22_853), (1_804, 1_744)),  # UPS Q3 2026 vs Q3 2025 (USD millions).
    ],
)
def test_known_decline_is_not_a_missing_value(sales, income):
    values = _inputs(_issuer(sales=sales, income=income))
    result = evaluate_us_financial_discovery("GOOGL", **values)
    assert result.growth.state == "not_selected"
    assert result.growth.missing == ()
    assert not result.admits_research


@pytest.mark.parametrize("issuer_kwargs", [{"sales": (None, 120)}, {"replace_revenue_tag": True}])
def test_missing_or_nonsubstitutable_revenue_cannot_be_used_for_margin(issuer_kwargs):
    values = _inputs(_issuer(**issuer_kwargs))
    result = evaluate_us_financial_discovery("GOOGL", **values)
    assert result.growth.state == "input_unresolved"
    assert "quarter_sales_increase" in result.growth.missing
    assert result.operating_recovery is None
    assert not result.admits_research


def test_comparable_quarters_do_not_establish_margin_applicability():
    # CLF 2026-09-30 の実額と同じ構成。直近12か月の営業赤字で増益成長の経路は成立しない。
    issuer = _issuer(
        sales=(4_734_000_000, 5_612_000_000),
        income=(-204_000_000, 311_000_000),
    )
    values = _inputs(issuer)
    values.update(
        operating_margin_applicable=None,
        annual=replace(values["annual"], amount_usd=Decimal(-282_000_000)),
        equity=replace(values["equity"], amount_usd=Decimal(5_687_000_000)),
        capitalization=None,
    )
    result = evaluate_us_financial_discovery("GOOGL", **values)
    assert result.growth.state == "input_unresolved"
    assert result.growth.missing == ("operating_margin_applicability_unverified",)
    assert not result.admits_research
    assert result.operating_recovery is None
    assert result.recovery_input_gap is None

    values["operating_margin_applicable"] = True
    confirmed = evaluate_us_financial_discovery("GOOGL", **values)
    assert confirmed.growth.matched_paths == ("operating_recovery",)


@pytest.mark.parametrize(
    "inputs",
    [
        {"sales": (None, 120)},
        {"sales": (0, 120)},
        {"income": (10, None)},
        {"replace_revenue_tag": True},
    ],
)
def test_unknown_margin_applicability_does_not_hide_incomplete_comparisons(inputs):
    values = _inputs(_issuer(**inputs))
    values.update(operating_margin_applicable=None, annual=None, capitalization=None)
    result = evaluate_us_financial_discovery("GOOGL", **values)
    assert result.growth.state == "input_unresolved"
    assert "quarter_operating_margin_increase" in result.growth.missing
    assert "operating_margin_applicability_unverified" not in result.growth.missing
    assert not result.admits_research


def test_inapplicable_margin_and_unknown_company_type_are_distinct():
    values = _inputs(_issuer())
    values.update(operating_margin_applicable=False, annual=None)
    result = evaluate_us_financial_discovery("GOOGL", **values)
    assert result.growth.state == "input_unresolved"
    assert "quarter_operating_margin_increase" not in result.growth.missing
    assert result.operating_recovery is None
    result = evaluate_us_financial_discovery("GOOGL", **{**values, "common_stock": False})
    assert result.growth.state == "not_selected"
    result = evaluate_us_financial_discovery("GOOGL", **{**values, "common_stock": None})
    assert result.growth.state == "input_unresolved"
    assert result.growth.missing == ("common_stock_unverified",)


def test_same_issuer_classes_keep_distinct_symbols_and_other_issuers_do_not_gain_evidence():
    values = _inputs(_issuer())
    assert evaluate_us_financial_discovery("GOOG", **values) == evaluate_us_financial_discovery(
        "GOOGL", **values
    )
    with pytest.raises(ValueError, match="does not identify"):
        evaluate_us_financial_discovery("DIFFERENT", **values)
