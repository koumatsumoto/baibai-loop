"""Scope, calendar, and signed arithmetic at the fixed SEC operand boundary."""

from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from hashlib import sha256
from json import dumps, loads

import pytest

from baibai_engine.machine_analysis.observations.financials.sec_companyfacts import (
    SecFilingWitness,
    SecPublicFilingObservation,
    SecReportedDuration,
)
from baibai_engine.machine_analysis.observations.financials.sec_fiscal_observations import (
    SecFiscalQuarterInput,
    SecFiscalYearInput,
)
from baibai_engine.machine_analysis.observations.financials.sec_operands import (
    SecParentEquity,
    SecTTMOperatingIncome,
    observe_sec_financial_operands,
    observe_sec_quarter_inputs,
    observe_sec_year_end_equity,
)
from baibai_engine.machine_analysis.observations.financials.sec_period_selection import (
    select_sec_fiscal_periods,
)
from baibai_engine.primitives.sec_companyfacts import SecCompanyFactsCapture

_CIK = "0001652044"
_Q_ACCESSION = "0001652044-26-000030"
_Y_ACCESSION = "0001652044-26-000010"


def _toward_utc(day):
    return datetime.combine(day, time(22), tzinfo=UTC)


def _share_witness(accession, form, end, cutoff):
    stamp = _toward_utc(end + timedelta(days=7))
    filing = SecFilingWitness(_CIK, accession, form, f"filing-{form}", stamp, None, None, stamp)
    index = SecPublicFilingObservation(
        _CIK,
        accession,
        cutoff,
        f"index-{form}",
        f"https://www.sec.gov/Archives/edgar/data/1652044/{accession.replace('-', '')}/"
        f"{accession}-index.htm",
        end,
    )
    return filing, index


def _amount(value, *, filing, period):
    return {
        "accn": filing.accession,
        "form": filing.form,
        "end": (period if isinstance(period, date) else period.end).isoformat(),
        **({"start": period.start.isoformat()} if isinstance(period, SecReportedDuration) else {}),
        "val": value,
    }


def _packet(*, cadence="52", equity=80, current=30, previous=20, prior_year=100):
    if cadence == "civil":
        fiscal_start, fiscal_end = date(2023, 3, 1), date(2024, 2, 29)
        curr_start, curr_end = date(2024, 3, 1), date(2024, 5, 31)
        prev_q_end = date(2023, 5, 31)
        first_fiscal_start = date(2022, 3, 1)
    else:
        fiscal_start = date(2025, 2, 2)
        curr_start = fiscal_start + timedelta(weeks=int(cadence))
        fiscal_end = curr_start - timedelta(days=1)
        curr_end = curr_start + timedelta(days=90)
        prev_q_end = fiscal_start + timedelta(days=90)
        first_fiscal_start = fiscal_start - timedelta(weeks=52)

    cutoff = _toward_utc(curr_end + timedelta(days=60))
    quarter, quarter_seen = _share_witness(_Q_ACCESSION, "10-Q", curr_end, cutoff)
    year, year_seen = _share_witness(_Y_ACCESSION, "10-K", fiscal_end, cutoff)
    current_q = SecReportedDuration(curr_start, curr_end)
    prior_q = SecReportedDuration(fiscal_start, prev_q_end)
    fiscal_year = SecReportedDuration(fiscal_start, fiscal_end)
    body = {
        "cik": int(_CIK),
        "facts": {
            "us-gaap": {
                "StockholdersEquity": {
                    "units": {"USD": [_amount(equity, filing=quarter, period=curr_end)]}
                },
                "OperatingIncomeLoss": {
                    "units": {
                        "USD": [
                            _amount(current, filing=quarter, period=current_q),
                            _amount(previous, filing=quarter, period=prior_q),
                            _amount(prior_year, filing=year, period=fiscal_year),
                        ]
                    },
                },
            },
        },
    }
    raw = dumps(body).encode()
    capture = SecCompanyFactsCapture("one-companyfacts", cutoff, sha256(raw).hexdigest(), raw)
    return (
        SecFiscalQuarterInput(
            capture, quarter, "Q1", current_q, prior_q, curr_start, fiscal_start, quarter_seen
        ),
        SecFiscalYearInput(
            capture,
            year,
            fiscal_year,
            SecReportedDuration(first_fiscal_start, fiscal_start - timedelta(days=1)),
            year_seen,
        ),
        cutoff,
    )


def _edit(q, y, revise):
    body = loads(q.capture.body)
    revise(body["facts"]["us-gaap"])
    payload = dumps(body).encode()
    capture = replace(q.capture, body=payload, body_sha256=sha256(payload).hexdigest())
    return replace(q, capture=capture), replace(y, capture=capture)


def _calendar_interim_packet(position, current_end, prior_end, amounts):
    # Reduced same-source fixtures use reported dates and integer USD amounts
    # with synthetic receipt identities.
    fiscal_start, fiscal_end = date(2025, 1, 1), date(2025, 12, 31)
    current_fiscal_start = date(2026, 1, 1)
    current_q = SecReportedDuration(
        current_fiscal_start if position == "Q1" else current_end - timedelta(days=90),
        current_end,
    )
    prior_q = SecReportedDuration(
        fiscal_start if position == "Q1" else prior_end - timedelta(days=90), prior_end
    )
    fiscal_year = SecReportedDuration(fiscal_start, fiscal_end)
    current_ytd = SecReportedDuration(current_fiscal_start, current_end)
    prior_ytd = SecReportedDuration(fiscal_start, prior_end)
    cutoff = _toward_utc(current_end + timedelta(days=60))
    quarter, quarter_seen = _share_witness(_Q_ACCESSION, "10-Q", current_end, cutoff)
    year, year_seen = _share_witness(_Y_ACCESSION, "10-K", fiscal_end, cutoff)
    year_op, current_op, prior_op, current_q_op, prior_q_op = amounts
    body = {
        "cik": int(_CIK),
        "facts": {
            "us-gaap": {
                "StockholdersEquity": {
                    "units": {"USD": [_amount(80, filing=quarter, period=current_end)]}
                },
                "OperatingIncomeLoss": {
                    "units": {
                        "USD": [
                            _amount(year_op, filing=year, period=fiscal_year),
                            _amount(current_op, filing=quarter, period=current_ytd),
                            _amount(prior_op, filing=quarter, period=prior_ytd),
                            _amount(current_q_op, filing=quarter, period=current_q),
                            _amount(prior_q_op, filing=quarter, period=prior_q),
                        ]
                    }
                },
            },
        },
    }
    raw = dumps(body).encode()
    capture = SecCompanyFactsCapture("one-companyfacts", cutoff, sha256(raw).hexdigest(), raw)
    return (
        SecFiscalQuarterInput(
            capture,
            quarter,
            position,
            current_q,
            prior_q,
            current_fiscal_start,
            fiscal_start,
            quarter_seen,
        ),
        SecFiscalYearInput(capture, year, fiscal_year, None, year_seen),
        cutoff,
    )


@pytest.mark.parametrize(
    ("revenue", "cost"),
    [
        ("Revenues", "CostOfRevenue"),
        ("RevenueFromContractWithCustomerIncludingAssessedTax", "CostOfGoodsAndServicesSold"),
        ("Revenues", "CostOfGoodsAndServicesSold"),
        ("RevenueFromContractWithCustomerExcludingAssessedTax", "CostOfGoodsAndServicesSold"),
    ],
)
def test_paired_reported_gross_profit_proves_margin_without_an_industry_code(revenue, cost):
    q, annual, cutoff = _packet()
    periods = (q.current_quarter, q.prior_quarter)

    def add(gaap):
        for tag, values in ((revenue, (120, 100)), (cost, (70, 65)), ("GrossProfit", (50, 35))):
            gaap[tag] = {
                "units": {
                    "USD": [
                        _amount(value, filing=q.filing, period=period)
                        for value, period in zip(values, periods, strict=True)
                    ]
                }
            }

    q, annual = _edit(q, annual, add)
    comparison = q.observe(issuer_cik=_CIK, cutoff=cutoff)[0]
    assert comparison.metric == "revenue"
    assert (comparison.current.concept, comparison.prior.concept) == (f"us-gaap:{revenue}",) * 2
    assert (comparison.current.amount, comparison.prior.amount) == (120, 100)
    for known, expected in ((None, True), (True, True), (False, False)):
        amounts, applicable = observe_sec_quarter_inputs(
            q, annual, expected_cik=_CIK, cutoff=cutoff, operating_margin_applicable=known
        )
        assert applicable is expected
        assert amounts == observe_sec_financial_operands(
            q, annual, expected_cik=_CIK, cutoff=cutoff
        )


@pytest.mark.parametrize(
    ("scenario", "expected"),
    [
        ("prior_mismatch", None),
        ("pro_forma_only", None),
        ("primary", "Revenues"),
        ("one_primary", None),
    ],
)
def test_tax_inclusive_sales_are_never_a_proxy_for_unrelated_or_mixed_columns(scenario, expected):
    quarter, annual, cutoff = _packet()
    periods = (quarter.current_quarter, quarter.prior_quarter)

    def add(gaap):
        inclusive = "RevenueFromContractWithCustomerIncludingAssessedTax"
        for tag, pair in {
            inclusive: (120, 100),
            "BusinessAcquisitionsProFormaRevenue": (120, 90),
            "CostOfGoodsAndServicesSold": (70, 65),
            "GrossProfit": (50, 34 if scenario == "prior_mismatch" else 35),
        }.items():
            gaap[tag] = {
                "units": {
                    "USD": [
                        _amount(value, filing=quarter.filing, period=period)
                        for value, period in zip(pair, periods, strict=True)
                    ]
                }
            }
        if scenario == "pro_forma_only":
            del gaap[inclusive]
        if scenario in ("primary", "one_primary"):
            facts = gaap[inclusive]["units"]["USD"]
            gaap["Revenues"] = {"units": {"USD": facts if scenario == "primary" else facts[:1]}}

    q, _ = _edit(quarter, annual, add)
    row = q.observe(issuer_cik=_CIK, cutoff=cutoff)[0]
    if expected is None:
        assert isinstance(row.prior, str)
    else:
        assert row.current.concept == row.prior.concept == f"us-gaap:{expected}"


@pytest.mark.parametrize(
    "case",
    [
        "one_sided_second_tag",
        "mixed_cost",
        "conflicting_cost",
        "other_period",
        "does_not_reconcile",
    ],
)
def test_unknown_margin_is_not_inferred_from_unmatched_accounting_presentation(case):
    q, annual, cutoff = _packet()
    periods = (q.current_quarter, q.prior_quarter)

    def add(gaap):
        for tag, values in (
            ("Revenues", (120, 100)),
            ("CostOfRevenue", (70, 65)),
            ("GrossProfit", (50, 35)),
        ):
            gaap[tag] = {
                "units": {
                    "USD": [
                        _amount(value, filing=q.filing, period=period)
                        for value, period in zip(values, periods, strict=True)
                    ]
                }
            }
        if case == "one_sided_second_tag":
            gaap["RevenueFromContractWithCustomerExcludingAssessedTax"] = {
                "units": {"USD": gaap["Revenues"]["units"]["USD"][:1]}
            }
        if case == "mixed_cost":
            prior = gaap["CostOfRevenue"]["units"]["USD"].pop()
            gaap["CostOfGoodsAndServicesSold"] = {"units": {"USD": [prior]}}
        if case == "conflicting_cost":
            gaap["CostOfGoodsAndServicesSold"] = {
                "units": {"USD": [_amount(80, filing=q.filing, period=periods[0])]}
            }
        if case == "other_period":
            gaap["GrossProfit"]["units"]["USD"][1]["end"] = "2024-06-01"
        if case == "does_not_reconcile":
            gaap["GrossProfit"]["units"]["USD"][1]["val"] = 36

    q, annual = _edit(q, annual, add)
    amounts, applicable = observe_sec_quarter_inputs(
        q, annual, expected_cik=_CIK, cutoff=cutoff, operating_margin_applicable=None
    )
    assert applicable is None
    assert isinstance(amounts.equity, SecParentEquity)


@pytest.mark.parametrize(("cadence", "trailing_days"), [("52", 364), ("53", 371), ("civil", 366)])
def test_same_reporting_basis_retains_all_three_ttm_sources(cadence, trailing_days):
    q, annual, cutoff = _packet(cadence=cadence)
    operands = observe_sec_financial_operands(q, annual, expected_cik=_CIK, cutoff=cutoff)
    parent = operands.equity
    income = operands.ttm_operating_income
    assert isinstance(parent, SecParentEquity)
    assert parent.amount_usd == Decimal(80)
    assert (parent.issuer_cik, parent.accession, parent.period_end) == (
        _CIK,
        _Q_ACCESSION,
        q.report_end,
    )
    assert parent.companyfacts_body_sha256 == q.capture.body_sha256
    assert parent.fact_paths == ("/facts/us-gaap/StockholdersEquity/units/USD/0",)
    assert isinstance(income, SecTTMOperatingIncome)
    assert (income.issuer_cik, income.unit, income.amount_usd) == (_CIK, "USD", Decimal(110))
    assert (income.period.end - income.period.start).days + 1 == trailing_days
    assert (income.period.start, income.period.end) == (
        q.prior_quarter.end + timedelta(days=1),
        q.report_end,
    )
    assert (
        income.prior_year.filing.accession,
        income.current_ytd.filing.accession,
        income.prior_ytd.filing.accession,
    ) == (_Y_ACCESSION, _Q_ACCESSION, _Q_ACCESSION)
    assert (
        len(
            {
                obs.companyfacts_body_sha256
                for obs in (income.prior_year, income.current_ytd, income.prior_ytd)
            }
        )
        == 1
    )


@pytest.mark.parametrize(
    ("position", "current_end", "prior_end", "amounts", "expected", "trailing_days"),
    [
        # 10-Q 0000040533-26-000038; 10-K 0000040533-26-000006 (GD).
        (
            "Q3",
            date(2026, 10, 4),
            date(2025, 9, 28),
            (5_356_000_000, 4_407_000_000, 3_904_000_000, 1_527_000_000, 1_331_000_000),
            5_859_000_000,
            371,
        ),
        # 10-Q 0000216228-26-000076; 10-K 0000216228-26-000012 (ITT).
        (
            "Q3",
            date(2026, 10, 3),
            date(2025, 9, 27),
            (684_500_000, 548_400_000, 505_800_000, 226_800_000, 179_800_000),
            727_100_000,
            371,
        ),
        # 10-Q 0000088205-26-000061; 10-K 0000088205-26-000008 (SPXC).
        (
            "Q3",
            date(2026, 9, 26),
            date(2025, 9, 27),
            (350_400_000, 318_000_000, 250_300_000, 115_300_000, 97_100_000),
            418_100_000,
            364,
        ),
        # GD Q2 has the same actual calendar/weekly distinction (0000040533-26-000032).
        (
            "Q2",
            date(2026, 7, 5),
            date(2025, 6, 29),
            (5_356_000_000, 2_880_000_000, 2_573_000_000, 1_460_000_000, 1_305_000_000),
            5_663_000_000,
            371,
        ),
    ],
)
def test_calendar_fiscal_year_with_weekly_interims_keeps_exact_trailing_income(
    position, current_end, prior_end, amounts, expected, trailing_days
):
    q, annual, cutoff = _calendar_interim_packet(position, current_end, prior_end, amounts)
    selected = select_sec_fiscal_periods(
        q.capture,
        ((q.filing, q.publicly_observed_by), (annual.filing, annual.publicly_observed_by)),
        expected_cik=_CIK,
        cutoff=cutoff,
    )
    assert selected is not None
    assert (selected.periodic, selected.preceding_year) == (q, annual)
    result = observe_sec_financial_operands(q, annual, expected_cik=_CIK, cutoff=cutoff)
    income = result.ttm_operating_income
    assert isinstance(income, SecTTMOperatingIncome)
    assert income.amount_usd == Decimal(expected)
    assert income.period == SecReportedDuration(prior_end + timedelta(days=1), current_end)
    assert (income.period.end - income.period.start).days + 1 == trailing_days
    facts = (income.prior_year, income.current_ytd, income.prior_ytd)
    assert tuple(fact.amount for fact in facts) == amounts[:3]
    assert tuple(fact.filing.accession for fact in facts) == (
        _Y_ACCESSION,
        _Q_ACCESSION,
        _Q_ACCESSION,
    )
    assert {fact.companyfacts_body_sha256 for fact in facts} == {q.capture.body_sha256}
    rows = q.observe(issuer_cik=_CIK, cutoff=cutoff)
    assert isinstance(rows, tuple)
    operating = next(row for row in rows if row.metric == "operating_income")
    assert (operating.current.amount, operating.prior.amount) == amounts[3:]


@pytest.mark.parametrize(
    "mismatch",
    ["unequal_weeks", "short_quarters", "shifted_ends", "wrong_position", "fiscal_gap"],
)
def test_calendar_weekly_interim_requires_exact_quarter_and_continuous_fiscal_bridge(mismatch):
    q, annual, cutoff = _calendar_interim_packet(
        "Q3", date(2026, 10, 3), date(2025, 9, 27), (100, 70, 40, 30, 20)
    )
    current, prior = q.current_quarter, q.prior_quarter
    if mismatch == "unequal_weeks":
        q = replace(
            q,
            current_quarter=replace(current, start=current.start - timedelta(days=7)),
        )
    elif mismatch == "short_quarters":
        q = replace(
            q,
            current_quarter=replace(current, start=current.start + timedelta(days=1)),
            prior_quarter=replace(prior, start=prior.start + timedelta(days=1)),
        )
    elif mismatch == "shifted_ends":
        q = replace(
            q,
            prior_quarter=SecReportedDuration(
                prior.start + timedelta(days=1), prior.end + timedelta(days=1)
            ),
        )
    elif mismatch == "wrong_position":
        q = replace(q, reporting_quarter="Q2")
    elif mismatch == "fiscal_gap":
        q = replace(q, current_fiscal_start=q.current_fiscal_start + timedelta(days=1))
    result = observe_sec_financial_operands(q, annual, expected_cik=_CIK, cutoff=cutoff)
    assert result.ttm_operating_income == "incomparable_periods"


def test_calendar_weekly_interim_does_not_extend_variable_first_quarters():
    # Both standalone first quarters are within the ordinary period bounds,
    # but neither a 95/89-day pair nor unequal lengths qualify for the new branch.
    q, annual, cutoff = _calendar_interim_packet(
        "Q1", date(2026, 4, 5), date(2025, 3, 30), (100, 70, 40, 70, 40)
    )
    result = observe_sec_financial_operands(q, annual, expected_cik=_CIK, cutoff=cutoff)
    assert result.ttm_operating_income == "incomparable_periods"


@pytest.mark.parametrize("broken", ["missing_ytd", "annual_recut"])
def test_calendar_weekly_interim_does_not_relax_exact_amount_or_recut_checks(broken):
    q, annual, cutoff = _calendar_interim_packet(
        "Q3", date(2026, 10, 3), date(2025, 9, 27), (100, 70, 40, 30, 20)
    )

    def alter(gaap):
        rows = gaap["OperatingIncomeLoss"]["units"]["USD"]
        if broken == "missing_ytd":
            rows.pop(1)
        else:
            rows.append(
                _amount(
                    41,
                    filing=annual.filing,
                    period=SecReportedDuration(q.prior_fiscal_start, q.prior_quarter.end),
                )
            )

    q, annual = _edit(q, annual, alter)
    result = observe_sec_financial_operands(q, annual, expected_cik=_CIK, cutoff=cutoff)
    assert result.ttm_operating_income == (
        "no_fact_for_scope" if broken == "missing_ytd" else "incomparable_periods"
    )


def test_negative_parent_equity_and_observed_zero_ttm_are_not_missing():
    q, annual, cutoff = _packet(equity=-3, current=-10, previous=0, prior_year=10)
    res = observe_sec_financial_operands(q, annual, expected_cik=_CIK, cutoff=cutoff)
    assert res.equity.amount_usd == Decimal(-3)
    assert res.ttm_operating_income.amount_usd == Decimal(0)


def test_parent_balance_is_independent_of_missing_annual_or_wrong_accession():
    q, annual, cutoff = _packet(equity=0)
    res = observe_sec_financial_operands(q, None, expected_cik=_CIK, cutoff=cutoff)
    assert res.equity.amount_usd == Decimal(0)
    assert res.ttm_operating_income == "prior_fiscal_year_missing"
    res = observe_sec_financial_operands(
        q, replace(annual, publicly_observed_by=None), expected_cik=_CIK, cutoff=cutoff
    )
    assert res.equity.amount_usd == Decimal(0)
    assert res.ttm_operating_income == "publication_unverified"
    res = observe_sec_financial_operands(
        q,
        replace(annual, filing=replace(annual.filing, issuer_cik="0000000001")),
        expected_cik=_CIK,
        cutoff=cutoff,
    )
    assert res.equity.amount_usd == Decimal(0)
    assert res.ttm_operating_income == "invalid_fact"


def test_report_date_and_cutoff_are_required_without_inventing_publication():
    q, annual, cutoff = _packet()
    res = observe_sec_financial_operands(
        q, annual, expected_cik=_CIK, cutoff=cutoff - timedelta(seconds=1)
    )
    assert res.equity == res.ttm_operating_income == "not_yet_received"
    res = observe_sec_financial_operands(
        replace(q, publicly_observed_by=None), annual, expected_cik=_CIK, cutoff=cutoff
    )
    assert res.equity == res.ttm_operating_income == "publication_unverified"
    res = observe_sec_financial_operands(
        replace(
            q, publicly_observed_by=replace(q.publicly_observed_by, report_end=q.prior_quarter.end)
        ),
        annual,
        expected_cik=_CIK,
        cutoff=cutoff,
    )
    assert res.equity == res.ttm_operating_income == "filing_period_mismatch"


@pytest.mark.parametrize("substitute", ["includes_minority", "foreign_currency"])
def test_including_minority_or_other_currency_is_not_parent_equity(substitute):
    q, annual, cutoff = _packet()

    def replace_tag(gaap):
        if substitute == "includes_minority":
            gaap["StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest"] = (
                gaap.pop("StockholdersEquity")
            )
        else:
            units = gaap["StockholdersEquity"]["units"]
            units["EUR"] = units.pop("USD")

    q, annual = _edit(q, annual, replace_tag)
    res = observe_sec_financial_operands(q, annual, expected_cik=_CIK, cutoff=cutoff)
    assert res.equity == "unmapped_concept_or_unit"
    assert res.ttm_operating_income.amount_usd == Decimal(110)


def test_duration_labeled_equity_is_not_an_instant():
    q, annual, cutoff = _packet()

    def add_start(gaap):
        gaap["StockholdersEquity"]["units"]["USD"][0]["start"] = q.current_quarter.start.isoformat()

    q, annual = _edit(q, annual, add_start)
    res = observe_sec_financial_operands(q, annual, expected_cik=_CIK, cutoff=cutoff)
    assert res.equity == "invalid_fact"
    assert res.ttm_operating_income.amount_usd == Decimal(110)


def test_other_currency_prior_ytd_is_missing_not_zero():
    q, annual, cutoff = _packet()

    def keep_only_eur(gaap):
        units = gaap["OperatingIncomeLoss"]["units"]
        units["EUR"] = [units["USD"].pop(1)]

    q, annual = _edit(q, annual, keep_only_eur)
    res = observe_sec_financial_operands(q, annual, expected_cik=_CIK, cutoff=cutoff)
    assert res.ttm_operating_income == "no_fact_for_scope"


@pytest.mark.parametrize(("annual_ytd", "can_bridge"), [(20, True), (25, False)])
def test_detected_recut_of_a_comparative_period_never_mixes_annual_bases(annual_ytd, can_bridge):
    q, annual, cutoff = _packet()

    def add_reported_bridge(gaap):
        gaap["OperatingIncomeLoss"]["units"]["USD"].append(
            _amount(annual_ytd, filing=annual.filing, period=q.prior_quarter)
        )

    q, annual = _edit(q, annual, add_reported_bridge)
    res = observe_sec_financial_operands(q, annual, expected_cik=_CIK, cutoff=cutoff)
    if can_bridge:
        assert res.ttm_operating_income.amount_usd == Decimal(110)
    else:
        assert res.ttm_operating_income == "incomparable_periods"
    assert res.equity.amount_usd == Decimal(80)


@pytest.mark.parametrize(
    ("variant", "withheld"),
    [
        ("exact_recut", True),
        ("same_revenue", False),
        ("different_revenue_concept", False),
        ("missing_discontinued", False),
        ("different_total", False),
        ("same_continuing", False),
        ("revenue_conflict", False),
        ("different_currency", False),
        ("wrong_period", False),
        ("complete_income_bridge", False),
    ],
)
def test_exact_continuing_discontinued_reallocation_without_ytd_operating_bridge(variant, withheld):
    # HON 2026-Q3: a reduced synthetic receipt with the exact reported values
    # observed in the prior 10-K and latest 10-Q (USD millions).
    q, annual, cutoff = _calendar_interim_packet(
        "Q3", date(2026, 9, 30), date(2025, 9, 30), (8127, 2991, 2563, 1062, 866)
    )
    revenue = "RevenueFromContractWithCustomerExcludingAssessedTax"
    continuing = (
        "IncomeLossFromContinuingOperationsIncludingPortionAttributableToNoncontrollingInterest"
    )
    discontinued = "IncomeLossFromDiscontinuedOperationsNetOfTax"

    def report_recut(gaap):
        for tag, old, new in (
            (revenue, 9437, 4929),
            (continuing, 1895, 954),
            (discontinued, -36, 905),
        ):
            gaap[tag] = {
                "units": {
                    "USD": [
                        _amount(old, filing=annual.filing, period=q.prior_quarter),
                        _amount(new, filing=q.filing, period=q.prior_quarter),
                    ]
                }
            }
        revenues = gaap[revenue]["units"]["USD"]
        revenues.append(_amount(4994, filing=q.filing, period=q.current_quarter))
        discontinued_rows = gaap[discontinued]["units"]["USD"]
        continuing_rows = gaap[continuing]["units"]["USD"]
        if variant == "same_revenue":
            revenues[1]["val"] = 9437
        elif variant == "different_revenue_concept":
            gaap["Revenues"] = {"units": {"USD": [revenues.pop(1)]}}
        elif variant == "missing_discontinued":
            discontinued_rows.pop(1)
        elif variant == "different_total":
            discontinued_rows[1]["val"] = 900
        elif variant == "same_continuing":
            continuing_rows[1]["val"] = 1895
            discontinued_rows[1]["val"] = -36
        elif variant == "revenue_conflict":
            revenues.append(dict(revenues[0], val=9438))
        elif variant == "different_currency":
            gaap[discontinued]["units"]["EUR"] = [discontinued_rows.pop(1)]
        elif variant == "wrong_period":
            discontinued_rows[1]["start"] = q.prior_fiscal_start.isoformat()
        elif variant == "complete_income_bridge":
            gaap["OperatingIncomeLoss"]["units"]["USD"].append(
                _amount(
                    2563,
                    filing=annual.filing,
                    period=SecReportedDuration(q.prior_fiscal_start, q.prior_quarter.end),
                )
            )

    q, annual = _edit(q, annual, report_recut)
    result = observe_sec_financial_operands(q, annual, expected_cik=_CIK, cutoff=cutoff)
    if withheld:
        assert result.ttm_operating_income == "incomparable_periods"
    else:
        assert result.ttm_operating_income.amount_usd == Decimal(8555)
    assert result.equity.amount_usd == Decimal(80)
    # Reported current and comparative quarters and the original annual amount remain facts.
    rows = q.observe(issuer_cik=_CIK, cutoff=cutoff)
    op = next(row for row in rows if row.metric == "operating_income")
    assert (op.current.amount, op.prior.amount) == (1062, 866)


def test_mixed_ytd_periods_fiscal_gap_and_capture_vintages_are_not_ttm():
    q, annual, cutoff = _packet(cadence="53")
    res = observe_sec_financial_operands(
        replace(
            q, prior_quarter=replace(q.prior_quarter, end=q.prior_quarter.end + timedelta(weeks=1))
        ),
        annual,
        expected_cik=_CIK,
        cutoff=cutoff,
    )
    assert res.ttm_operating_income == "incomparable_periods"
    res = observe_sec_financial_operands(
        replace(q, prior_fiscal_start=q.prior_fiscal_start + timedelta(days=1)),
        annual,
        expected_cik=_CIK,
        cutoff=cutoff,
    )
    assert res.ttm_operating_income == "incomparable_periods"
    res = observe_sec_financial_operands(
        q,
        replace(annual, capture=replace(q.capture, receipt_id="new-vintage")),
        expected_cik=_CIK,
        cutoff=cutoff,
    )
    assert res.ttm_operating_income == "companyfacts_capture_mismatch"


@pytest.mark.parametrize("has_ytd", [True, False])
def test_fiscal_ytd_must_not_be_substituted_by_the_same_quarter_duration(has_ytd):
    q, annual, cutoff = _packet()
    start = q.current_quarter.start + timedelta(weeks=13)
    prev_start = q.prior_quarter.start + timedelta(weeks=13)
    later_cutoff = cutoff + timedelta(weeks=13)
    q = replace(
        q,
        reporting_quarter="Q2",
        current_quarter=SecReportedDuration(start, start + timedelta(days=90)),
        prior_quarter=SecReportedDuration(prev_start, prev_start + timedelta(days=90)),
        publicly_observed_by=replace(
            q.publicly_observed_by, report_end=start + timedelta(days=90), observed_at=later_cutoff
        ),
        filing=replace(
            q.filing,
            accepted_at=q.filing.accepted_at + timedelta(weeks=13),
            received_at=q.filing.received_at + timedelta(weeks=13),
        ),
    )
    capture = replace(q.capture, received_at=later_cutoff)
    q = replace(q, capture=capture)
    annual = replace(annual, capture=capture)

    def add_quarter_and_optional_ytd(gaap):
        rows = gaap["OperatingIncomeLoss"]["units"]["USD"]
        rows[:2] = [
            _amount(30, filing=q.filing, period=q.current_quarter),
            _amount(20, filing=q.filing, period=q.prior_quarter),
        ]
        if has_ytd:
            rows.extend(
                (
                    _amount(
                        70,
                        filing=q.filing,
                        period=SecReportedDuration(q.current_fiscal_start, q.current_quarter.end),
                    ),
                    _amount(
                        40,
                        filing=q.filing,
                        period=SecReportedDuration(q.prior_fiscal_start, q.prior_quarter.end),
                    ),
                )
            )

    q, annual = _edit(q, annual, add_quarter_and_optional_ytd)
    res = observe_sec_financial_operands(q, annual, expected_cik=_CIK, cutoff=later_cutoff)
    if has_ytd:
        assert res.ttm_operating_income.amount_usd == Decimal(130)
    else:
        assert res.ttm_operating_income == "no_fact_for_scope"


def test_conflicting_equity_facts_and_inexact_annual_amounts_stay_unavailable():
    q, annual, cutoff = _packet(prior_year=10**40)

    def duplicate(gaap):
        rows = gaap["StockholdersEquity"]["units"]["USD"]
        rows.append({**rows[0], "val": rows[0]["val"] + 1})

    q, annual = _edit(q, annual, duplicate)
    res = observe_sec_financial_operands(q, annual, expected_cik=_CIK, cutoff=cutoff)
    assert res.equity == "invalid_fact"
    assert res.ttm_operating_income == "inexact_ttm"


_TOTAL_EQUITY = "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest"
_MINORITY = "MinorityInterest"


@pytest.mark.parametrize(
    ("total", "minority", "expected"),
    [(95, 15, 80), (95, 0, 95), (95, -5, 100), (5, 8, -3), (0, 0, 0)],
)
def test_explicit_same_instant_total_less_minority_recovers_parent_equity(
    total, minority, expected
):
    q, annual, cutoff = _packet()

    def add(gaap):
        del gaap["StockholdersEquity"]
        for tag, value in ((_TOTAL_EQUITY, total), (_MINORITY, minority)):
            gaap[tag] = {"units": {"USD": [_amount(value, filing=q.filing, period=q.report_end)]}}

    q, annual = _edit(q, annual, add)
    result = observe_sec_financial_operands(q, annual, expected_cik=_CIK, cutoff=cutoff)
    parent = result.equity
    assert isinstance(parent, SecParentEquity)
    assert parent.amount_usd == Decimal(expected)
    assert parent.period_end == q.report_end
    assert parent.filing == q.filing
    assert parent.companyfacts_body_sha256 == q.capture.body_sha256
    assert parent.fact_paths == (
        f"/facts/us-gaap/{_TOTAL_EQUITY}/units/USD/0",
        f"/facts/us-gaap/{_MINORITY}/units/USD/0",
    )
    assert result.ttm_operating_income.amount_usd == Decimal(110)


@pytest.mark.parametrize("direct", [80, 0, -3])
def test_valid_direct_parent_is_preferred_to_implied_subtotal(direct):
    q, annual, cutoff = _packet(equity=direct)

    def add(gaap):
        for tag, value in ((_TOTAL_EQUITY, 95), (_MINORITY, 15)):
            gaap[tag] = {"units": {"USD": [_amount(value, filing=q.filing, period=q.report_end)]}}

    q, annual = _edit(q, annual, add)
    result = observe_sec_financial_operands(q, annual, expected_cik=_CIK, cutoff=cutoff)
    assert result.equity.amount_usd == Decimal(direct)
    assert result.equity.fact_paths == ("/facts/us-gaap/StockholdersEquity/units/USD/0",)


@pytest.mark.parametrize(
    ("case", "reason"),
    [
        ("missing_total", "unmapped_concept_or_unit"),
        ("missing_minority", "unmapped_concept_or_unit"),
        ("other_unit", "unmapped_concept_or_unit"),
        ("other_period", "unmapped_concept_or_unit"),
        ("other_accession", "unmapped_concept_or_unit"),
        ("different_form", "invalid_fact"),
        ("duration", "invalid_fact"),
        ("conflicting_minority", "invalid_fact"),
        ("conflicting_total", "invalid_fact"),
        ("invalid_direct", "invalid_fact"),
        ("conflicting_direct", "invalid_fact"),
        ("inexact_difference", "invalid_fact"),
    ],
)
def test_parent_equity_pair_cannot_override_invalid_or_incomparable_source(case, reason):
    q, annual, cutoff = _packet()

    def add(gaap):
        direct = gaap.pop("StockholdersEquity")
        total = _amount(95, filing=q.filing, period=q.report_end)
        minority = _amount(15, filing=q.filing, period=q.report_end)
        gaap[_TOTAL_EQUITY] = {"units": {"USD": [total]}}
        gaap[_MINORITY] = {"units": {"USD": [minority]}}
        if case == "missing_total":
            del gaap[_TOTAL_EQUITY]
        elif case == "missing_minority":
            del gaap[_MINORITY]
        elif case == "other_unit":
            gaap[_MINORITY] = {"units": {"EUR": [minority]}}
        elif case == "other_period":
            minority["end"] = str(q.prior_quarter.end)
        elif case == "other_accession":
            minority["accn"] = annual.filing.accession
        elif case == "different_form":
            minority["form"] = "10-K"
        elif case == "duration":
            minority["start"] = str(q.current_quarter.start)
        elif case == "conflicting_minority":
            gaap[_MINORITY]["units"]["USD"].append({**minority, "val": 16})
        elif case == "conflicting_total":
            gaap[_TOTAL_EQUITY]["units"]["USD"].append({**total, "val": 96})
        elif case == "invalid_direct":
            direct["units"]["USD"][0]["val"] = "80"
            gaap["StockholdersEquity"] = direct
        elif case == "conflicting_direct":
            direct["units"]["USD"].append({**direct["units"]["USD"][0], "val": 81})
            gaap["StockholdersEquity"] = direct
        elif case == "inexact_difference":
            total["val"] = 10**40

    q, annual = _edit(q, annual, add)
    result = observe_sec_financial_operands(q, annual, expected_cik=_CIK, cutoff=cutoff)
    assert result.equity == reason
    assert result.ttm_operating_income.amount_usd == Decimal(110)


def test_year_end_equity_uses_same_exact_pair_not_another_filing_or_instant():
    q, annual, cutoff = _packet()

    def add(gaap):
        for tag, value in ((_TOTAL_EQUITY, 95), (_MINORITY, 15)):
            gaap[tag] = {
                "units": {
                    "USD": [
                        _amount(value + 1, filing=q.filing, period=annual.report_end),
                        _amount(value, filing=annual.filing, period=annual.report_end),
                        _amount(value + 2, filing=annual.filing, period=annual.prior_year.end),
                    ]
                }
            }

    q, annual = _edit(q, annual, add)
    result = observe_sec_year_end_equity(annual, expected_cik=_CIK, cutoff=cutoff)
    assert isinstance(result, SecParentEquity)
    assert result.amount_usd == Decimal(80)
    assert result.fact_paths == (
        f"/facts/us-gaap/{_TOTAL_EQUITY}/units/USD/1",
        f"/facts/us-gaap/{_MINORITY}/units/USD/1",
    )
    assert result.period_end == annual.report_end
