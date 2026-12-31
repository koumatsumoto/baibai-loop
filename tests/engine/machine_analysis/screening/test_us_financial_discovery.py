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

from baibai_engine.data_collection.providers.sec_year_end_release import SecYearEndRelease
from baibai_engine.machine_analysis.observations.financials.sec_companyfacts import (
    SecIssuerUsdObservation,
    SecPublicFilingObservation,
    SecReportedDuration,
    sec_filing_index_url,
)
from baibai_engine.machine_analysis.observations.financials.sec_fiscal_observations import (
    SecFiscalYearInput,
    observe_sec_issuer_financials,
    with_reported_year_end_quarter,
)
from baibai_engine.machine_analysis.screening.financial_discovery_contract import (
    USOperatingRecovery,
)
from baibai_engine.machine_analysis.screening.policies.us_financial_discovery import (
    USIssuerCapitalization,
    USQuarterEndEquity,
    USTTMOperatingIncome,
    evaluate_us_financial_discovery,
)

_SESSION = date(2026, 11, 27)
_CLOSE = datetime(2026, 11, 27, 13, tzinfo=ZoneInfo("America/New_York"))


def _issuer(*, sales=(100, 120), income=(10, 30), replace_revenue_tag=False, alternate_sales=None):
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
    if alternate_sales is not None:
        gaap["RevenueFromContractWithCustomerExcludingAssessedTax"] = {
            "units": {
                "USD": [
                    {**fact, "val": value}
                    for fact, value in zip(
                        (prior_source, current_source), alternate_sales, strict=True
                    )
                ]
            }
        }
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
        "price_ready": True,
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
    values.update(
        annual=replace(values["annual"], amount_usd=Decimal(annual)),
        capitalization=None,
        price_ready=False,
    )
    result = evaluate_us_financial_discovery("GOOGL", **values)

    data = jp.payloads()
    margins = tuple(profit / revenue for profit, revenue in zip(income, sales, strict=True))
    for metric, (before, after) in (
        ("sales", sales),
        ("operating_profit", income),
        ("operating_margin", margins),
    ):
        jp.set_quarter_comparison(data, metric, before=before, after=after)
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
    jp.set_quarter_comparison(data, "sales", before=100, after=120, rate=0.2)
    for metric, prior in (("operating_profit", -15), ("operating_margin", -0.15)):
        jp.prior_observation(data, "quarter")["metrics"][metric]["value"] = prior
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


def test_operating_recovery_uses_observed_improvement_without_claiming_a_price_ratio():
    values = _inputs(_issuer())
    values["annual"] = replace(values["annual"], amount_usd=Decimal(-1))
    values["equity"] = replace(values["equity"], amount_usd=Decimal(-1))
    original = values["capitalization"]
    result = evaluate_us_financial_discovery("GOOG", **values)
    assert result.growth.state == "not_selected"
    expected = USOperatingRecovery(Decimal("20"), Decimal("0.15"))
    assert result.operating_recovery == expected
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
        assert result.operating_recovery == expected
        assert result.recovery_input_gap == "issuer_capitalization_unverified"
        assert result.admits_research
    # Both same-session closes are required for the independent research route;
    # a cap operand alone cannot supply price readiness.
    for cap in (original, None):
        unpriced = evaluate_us_financial_discovery(
            "GOOG", **{**values, "capitalization": cap, "price_ready": False}
        )
        assert unpriced.operating_recovery is None
        assert unpriced.recovery_input_gap is None
        assert not unpriced.admits_research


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
def test_independent_recovery_needs_public_witness_by_exact_ny_close(minutes, witness):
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
    assert missing.operating_recovery == result.operating_recovery
    assert missing.admits_research is (minutes <= 0)
    assert missing.recovery_input_gap == (
        "issuer_capitalization_unverified" if minutes <= 0 else None
    )


@pytest.mark.parametrize("bad_equity", [None, {"accession": "different"}, {"period_end": _SESSION}])
def test_unverified_balance_is_missing_not_zero(bad_equity):
    values = _inputs(_issuer())
    values["equity"] = None if bad_equity is None else replace(values["equity"], **bad_equity)
    values.update(capitalization=None, price_ready=False)
    result = evaluate_us_financial_discovery("GOOGL", **values)
    assert result.growth.state == "input_unresolved"
    assert "positive_net_assets" in result.growth.missing
    assert not result.admits_research


@pytest.mark.parametrize(
    ("sales", "income"),
    [
        ((100, 95), (10, 7)),
        ((21_415, 22_853), (1_804, 1_744)),  # UPS Q3 2026 vs Q3 2025 (USD millions).
        ((942_500, 940_500), (175_400, 174_400)),  # AOS 0000091142-26-000104 (USD thousands).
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


def test_mur_reported_revenue_bases_do_not_look_like_missing_sales_or_operating_income():
    # 0001628280-26-070224: total revenues and other income vs production revenues.
    issuer = _issuer(
        sales=(732_985_000, 854_974_000),
        alternate_sales=(720_966_000, 849_175_000),
        income=(5_793_000, 256_484_000),
    )
    values = _inputs(issuer)
    result = evaluate_us_financial_discovery("GOOGL", **values)
    assert result.growth.state == "input_unresolved"
    assert result.growth.missing == ("quarter_revenue_basis_unresolved",)
    assert result.growth.matched_paths == ()
    assert not result.admits_research
    assert result.operating_recovery is None
    assert result.recovery_input_gap is None

    values["operating_margin_applicable"] = None
    result = evaluate_us_financial_discovery("GOOGL", **values)
    assert result.growth.missing == (
        "quarter_operating_margin_increase",
        "quarter_operating_margin_observed",
        "quarter_sales_increase",
    )


@pytest.mark.parametrize(
    ("prior_revenue", "expected_missing"),
    [
        (None, ("quarter_operating_margin_increase", "quarter_sales_increase")),
        (0, ("quarter_operating_margin_increase",)),
    ],
)
def test_abeo_missing_or_zero_prior_revenue_is_not_conflicting_bases(
    prior_revenue, expected_missing
):
    # 0001493152-26-050738: prior sales fact absent; literal 0 is a separate control.
    values = _inputs(_issuer(sales=(prior_revenue, 13_491_000), income=(-24_018_000, -13_001_000)))
    result = evaluate_us_financial_discovery("GOOGL", **values)
    assert result.growth.state == "input_unresolved"
    assert result.growth.missing == expected_missing
    assert not result.admits_research
    assert result.operating_recovery is None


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


def _adi_annual_release():
    cik = "0000006281"
    quarter = _quarter(cik)
    annual_id, release_id = f"{cik}-26-000089", f"{cik}-26-000087"
    current = SecReportedDuration(date(2025, 11, 2), date(2026, 10, 31))
    prior = SecReportedDuration(date(2024, 11, 3), date(2025, 11, 1))
    accepted = datetime(2026, 11, 24, 12, 3, 22, tzinfo=UTC)
    received = accepted + timedelta(hours=4)
    gaap = {
        tag: {
            "units": {
                "USD": [
                    {
                        "accn": annual_id,
                        "form": "10-K",
                        "start": span.start.isoformat(),
                        "end": span.end.isoformat(),
                        "val": amount,
                    }
                    for span, amount in zip((current, prior), amounts, strict=True)
                ]
            }
        }
        for tag, amounts in (
            (
                "RevenueFromContractWithCustomerExcludingAssessedTax",
                (15_179_047_000, 11_019_707_000),
            ),
            ("OperatingIncomeLoss", (5_858_189_000, 2_932_496_000)),
        )
    }
    raw = dumps({"cik": int(cik), "facts": {"us-gaap": gaap}}).encode()
    capture = replace(quarter.capture, body=raw, body_sha256=sha256(raw).hexdigest())
    annual = SecFiscalYearInput(
        capture,
        replace(
            quarter.filing,
            form="10-K",
            accession=annual_id,
            accepted_at=received,
            published_at=None,
            publication_ref=None,
        ),
        current,
        prior,
        SecPublicFilingObservation(
            cik,
            annual_id,
            _CUTOFF,
            "annual-index",
            sec_filing_index_url(cik, annual_id),
            current.end,
        ),
    )
    (issuer,) = observe_sec_issuer_financials(_subjects(cik, "ADI"), {cik: annual}, cutoff=_CUTOFF)
    assert isinstance(issuer.periodic, tuple)
    assert all(row.basis == "annual" for row in issuer.periodic)
    release = SecYearEndRelease(
        issuer_cik=cik,
        annual_accession=annual_id,
        release_accession=release_id,
        current_end=current.end,
        prior_end=prior.end,
        current_revenue_usd=4_373_420_000,
        prior_revenue_usd=3_076_117_000,
        current_operating_income_usd=1_868_514_000,
        prior_operating_income_usd=945_212_000,
        accepted_at=accepted,
        received_at=received,
        index_receipt_id="release-index",
        index_sha256="a" * 64,
        exhibit_receipt_id="exhibit",
        exhibit_sha256="b" * 64,
        exhibit_url=(
            "https://www.sec.gov/Archives/edgar/data/6281/000000628126000087/adiq426exhibit991.htm"
        ),
    )
    return issuer, annual, release


def test_direct_adi_q4_uses_existing_discovery_rules_without_rewriting_annual_rows():
    issuer, annual, release = _adi_annual_release()
    values = _inputs(issuer)
    values.update(
        equity=replace(values["equity"], amount_usd=Decimal(33_908_669_000)),
        annual=USTTMOperatingIncome(issuer.issuer_cik, annual.current_year, Decimal(5_858_189_000)),
        capitalization=None,
    )
    old = evaluate_us_financial_discovery("ADI", **values)
    assert old.growth.missing == ("quarter_comparatives_missing",)
    assert not old.admits_research

    fixed = with_reported_year_end_quarter(issuer, annual, release, cutoff=_CUTOFF)
    assert fixed.periodic == issuer.periodic
    assert fixed.periodic_accession == "0000006281-26-000089"
    assert fixed.year_end_release == release
    values["issuer"] = fixed
    observed = evaluate_us_financial_discovery("ADI", **values)
    assert observed.growth.matched_paths == ("profit_growth", "operating_recovery")
    assert observed.operating_recovery is None
    assert observed.admits_research
    assert fixed.year_end_release.prior_operating_income_usd == 945_212_000


def test_after_close_year_end_release_does_not_use_the_earlier_price_for_a_coordinate():
    issuer, annual, release = _adi_annual_release()
    late = replace(release, received_at=_CLOSE + timedelta(minutes=1))
    values = _inputs(issuer)
    # Remove the equity needed for the unpriced route; the independent, priced
    # route would otherwise still admit a public improvement.
    values.update(
        issuer=with_reported_year_end_quarter(issuer, annual, release, cutoff=_CUTOFF),
        equity=None,
        annual=None,
    )
    earlier = evaluate_us_financial_discovery("ADI", **values)
    assert earlier.operating_recovery is not None
    values["issuer"] = with_reported_year_end_quarter(issuer, annual, late, cutoff=_CUTOFF)
    after = evaluate_us_financial_discovery("ADI", **values)
    assert after.operating_recovery is None
    assert not after.admits_research


@pytest.mark.parametrize("mismatch", ["prior", "annual_accession", "issuer", "late"])
def test_direct_q4_cannot_advance_or_replace_the_chosen_annual_evidence(mismatch):
    issuer, annual, release = _adi_annual_release()
    change = {
        "prior": {"prior_end": date(2025, 10, 31)},
        "annual_accession": {"annual_accession": "0000006281-26-000090"},
        "issuer": {"issuer_cik": "0000001234"},
        "late": {"received_at": _CUTOFF + timedelta(microseconds=1)},
    }[mismatch]
    assert (
        with_reported_year_end_quarter(issuer, annual, replace(release, **change), cutoff=_CUTOFF)
        == issuer
    )
    assert (
        with_reported_year_end_quarter(
            issuer, replace(annual, prior_year=None), release, cutoff=_CUTOFF
        )
        == issuer
    )


def test_annual_cadence_transition_does_not_admit_a_year_end_release():
    issuer, annual, release = _adi_annual_release()
    # Different 53/52-week durations even when the year ends agree with the exhibit.
    current = SecReportedDuration(
        annual.current_year.start - timedelta(days=7), annual.current_year.end
    )
    prior = SecReportedDuration(
        annual.prior_year.start - timedelta(days=7), annual.prior_year.end - timedelta(days=7)
    )
    annual = replace(annual, current_year=current, prior_year=prior)
    release = replace(release, prior_end=prior.end)
    assert with_reported_year_end_quarter(issuer, annual, release, cutoff=_CUTOFF) == issuer


def test_primary_current_quarter_keeps_its_comparison_when_the_release_would_disagree():
    issuer, annual, release = _adi_annual_release()
    source = _issuer()
    assert isinstance(source.periodic, tuple)
    primary_quarter = tuple(
        replace(
            row,
            current_period=SecReportedDuration(date(2026, 8, 2), release.current_end),
            prior_period=SecReportedDuration(date(2025, 8, 3), release.prior_end),
        )
        for row in source.periodic
        if row.basis == "quarter"
    )
    fixed = replace(issuer, periodic=primary_quarter)
    assert with_reported_year_end_quarter(fixed, annual, release, cutoff=_CUTOFF) == fixed


@pytest.mark.parametrize(
    ("sales", "income", "applicable", "expected"),
    [
        # ATYR FY2026 Q3 (10-Q 0001339970-26-000081): actual reported columns, fixture clocks.
        ((190_000, 0), (-26_745_000, -18_792_000), True, "not_selected"),
        # RLYB Q3 (10-Q 0001628280-26-067422) is the same failure with another standard tag.
        ((212_000, 0), (-6_925_000, -3_423_000), True, "not_selected"),
        ((190_000, -1), (-26_745_000, -18_792_000), True, "not_selected"),
        ((190_000, None), (-26_745_000, -18_792_000), True, "input_unresolved"),
        ((190_000, 0), (-26_745_000, -18_792_000), None, "input_unresolved"),
        ((190_000, 0), (-26_745_000, None), True, "input_unresolved"),
        ((190_000, 0), (-26_745_000, 1), True, "not_selected"),
        ((0, 190_000), (-26_745_000, -18_792_000), True, "input_unresolved"),
        ((190_000, 190_000), (-26_745_000, 0), True, "research_candidate"),
    ],
)
def test_us_current_nonpositive_revenue_distinguishes_unavailable_margin_from_missing_fact(
    sales, income, applicable, expected
):
    values = _inputs(_issuer(sales=sales, income=income))
    values.update(operating_margin_applicable=applicable, capitalization=None, annual=None)
    result = evaluate_us_financial_discovery("GOOGL", **values)
    assert result.growth.state == expected
    assert result.admits_research == (expected == "research_candidate")
    assert result.operating_recovery is None


def test_nonpositive_current_revenue_does_not_rule_out_an_independent_profit_growth_route():
    values = _inputs(_issuer(sales=(-20, 0), income=(-7, 50)))
    result = evaluate_us_financial_discovery("GOOGL", **values)
    assert result.growth.matched_paths == ("profit_growth",)
    assert result.operating_recovery is None
    values["annual"] = None
    unresolved = evaluate_us_financial_discovery("GOOGL", **values)
    assert unresolved.growth.state == "input_unresolved"
    assert unresolved.growth.missing == ("annual_quarter_basis", "positive_annual_operating_profit")
