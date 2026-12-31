"""Automated SEC period selection uses reported dates and retained filing anchors."""

from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from hashlib import sha256
from json import dumps
from unittest.mock import Mock

import pytest

from baibai_engine.machine_analysis.observations.financials.sec_companyfacts import (
    SecFilingWitness,
    SecPublicFilingObservation,
    SecReportedDuration,
    sec_filing_index_url,
)
from baibai_engine.machine_analysis.observations.financials.sec_fiscal_observations import (
    SecFiscalQuarterInput,
    SecFiscalYearInput,
    observe_sec_issuer_financials,
    with_preceding_annual_cash,
)
from baibai_engine.machine_analysis.observations.financials.sec_operands import (
    SecParentEquity,
    SecTTMOperatingIncome,
    observe_sec_financial_operands,
    observe_sec_year_end_equity,
)
from baibai_engine.machine_analysis.observations.financials.sec_period_selection import (
    select_sec_fiscal_periods,
)
from baibai_engine.primitives import sec_companyfacts
from baibai_engine.primitives.sec_companyfacts import SecCompanyFactsCapture

_CIK = "0000123456"
_CUTOFF = datetime(2027, 1, 31, 23, tzinfo=UTC)
_ANNUAL_END = date(2025, 12, 31)
_QUARTER_END = date(2026, 9, 30)


def _evidence(form, *, sequence, end, accepted=None):
    accession = f"0001234567-26-{sequence:06d}"
    accepted = accepted or datetime.combine(end + timedelta(days=15), time(18), tzinfo=UTC)
    filing = SecFilingWitness(
        _CIK, accession, form, f"filing:{sequence}", accepted, None, None, accepted
    )
    public = SecPublicFilingObservation(
        _CIK,
        accession,
        accepted + timedelta(hours=1),
        f"index:{sequence}",
        sec_filing_index_url(_CIK, accession),
        end,
    )
    return filing, public


def _row(evidence, start, end, val):
    filing, _ = evidence
    return {
        "accn": filing.accession,
        "form": filing.form,
        "start": start.isoformat(),
        "end": end.isoformat(),
        "val": val,
        # These metadata are not evidence that a dated CompanyFacts row is a fiscal column.
        "fy": 1999,
        "fp": "Q1",
        "frame": "CY1999Q1",
    }


def _packet():
    quarter = _evidence("10-Q", sequence=3, end=_QUARTER_END)
    annual = _evidence("10-K", sequence=1, end=_ANNUAL_END)
    rows = [
        _row(annual, date(2025, 1, 1), _ANNUAL_END, 100),
        _row(annual, date(2024, 1, 1), date(2024, 12, 31), 90),
        _row(quarter, date(2026, 7, 1), _QUARTER_END, 25),
        _row(quarter, date(2025, 7, 1), date(2025, 9, 30), 20),
        _row(quarter, date(2026, 1, 1), _QUARTER_END, 80),
        _row(quarter, date(2025, 1, 1), date(2025, 9, 30), 70),
    ]
    return quarter, annual, rows


def _select(filings, rows, *, cutoff=_CUTOFF, other_facts=None):
    facts = {"OperatingIncomeLoss": {"units": {"USD": rows}}}
    facts.update(other_facts or {})
    body = dumps({"cik": int(_CIK), "facts": {"us-gaap": facts}}).encode()
    captured = SecCompanyFactsCapture(
        "companyfacts:capture",
        cutoff - timedelta(microseconds=1),
        sha256(body).hexdigest(),
        body,
    )
    return select_sec_fiscal_periods(captured, filings, expected_cik=_CIK, cutoff=cutoff)


def _twelve_week_packet(*, quarter, fiscal_days=364, drift=0, current_days=84):
    prior_start = date(2024, 12, 29)
    current_start = prior_start + timedelta(days=fiscal_days)
    annual_end = current_start - timedelta(days=1)
    elapsed = timedelta(weeks=12 * (quarter - 1) + drift)
    current_quarter = current_start + elapsed
    prior_quarter = prior_start + elapsed
    current_end = current_quarter + timedelta(days=current_days - 1)
    prior_end = prior_quarter + timedelta(weeks=12, days=-1)
    annual = _evidence("10-K", sequence=11, end=annual_end)
    report = _evidence("10-Q", sequence=13, end=current_end)
    rows = [
        _row(annual, prior_start, annual_end, 100),
        _row(annual, prior_start - timedelta(weeks=52), prior_start - timedelta(days=1), 90),
        _row(report, current_quarter, current_end, 22),
        _row(report, prior_quarter, prior_end, 20),
    ]
    if quarter != 1:
        rows.extend(
            (_row(report, current_start, current_end, 80), _row(report, prior_start, prior_end, 70))
        )
    return annual, report, rows


@pytest.mark.parametrize(("quarter", "fiscal_days"), [(1, 364), (2, 371), (3, 364)])
def test_twelve_week_quarters_use_paired_actual_weekly_fiscal_columns(quarter, fiscal_days):
    annual, report, rows = _twelve_week_packet(quarter=quarter, fiscal_days=fiscal_days)
    result = _select((annual, report), rows)
    assert result is not None
    periodic = result.periodic
    assert isinstance(periodic, SecFiscalQuarterInput)
    assert periodic.reporting_quarter == f"Q{quarter}"
    assert periodic.current_quarter.is_twelve_week_quarter
    assert periodic.prior_quarter.is_twelve_week_quarter
    income = observe_sec_financial_operands(
        periodic, result.preceding_year, expected_cik=_CIK, cutoff=_CUTOFF
    ).ttm_operating_income
    assert isinstance(income, SecTTMOperatingIncome)
    assert income.amount_usd == Decimal(102 if quarter == 1 else 110)
    assert (income.period.end - income.period.start).days + 1 == fiscal_days
    comparable = periodic.observe(issuer_cik=_CIK, cutoff=_CUTOFF)
    assert isinstance(comparable, tuple)
    op = next(row for row in comparable if row.metric == "operating_income")
    assert op.current.amount == Decimal(22)
    assert op.prior.amount == Decimal(20)


@pytest.mark.parametrize(
    "inputs",
    [
        {"quarter": 3, "drift": -1},
        {"quarter": 1, "current_days": 89},
        {"quarter": 3, "fiscal_days": 365},
    ],
    ids=["misaligned-YTD", "mixed-cadences", "civil-year"],
)
def test_short_quarters_do_not_admit_period_transitions(inputs):
    annual, report, rows = _twelve_week_packet(**inputs)
    assert _select((annual, report), rows) is None


def test_twelve_week_ttm_keeps_prior_ytd_restatement_conflict():
    annual, report, rows = _twelve_week_packet(quarter=3)
    annual_prior_ytd = dict(rows[-1], accn=annual[0].accession, form="10-K", val=71)
    result = _select((annual, report), [*rows, annual_prior_ytd])
    assert result is not None
    assert isinstance(result.periodic, SecFiscalQuarterInput)
    income = observe_sec_financial_operands(
        result.periodic, result.preceding_year, expected_cik=_CIK, cutoff=_CUTOFF
    ).ttm_operating_income
    assert income == "incomparable_periods"


def test_quarter_and_ytd_replay_against_one_exact_preceding_full_year(monkeypatch):
    read = Mock(wraps=sec_companyfacts._read_companyfacts)
    monkeypatch.setattr(sec_companyfacts, "_read_companyfacts", read)
    quarter, annual, rows = _packet()
    result = _select((annual, quarter), rows)
    assert result is not None
    periodic = result.periodic
    assert isinstance(periodic, SecFiscalQuarterInput)
    assert periodic.filing == quarter[0]
    assert periodic.publicly_observed_by == quarter[1]
    assert periodic.reporting_quarter == "Q3"
    assert periodic.current_quarter == SecReportedDuration(date(2026, 7, 1), _QUARTER_END)
    assert periodic.prior_quarter == SecReportedDuration(date(2025, 7, 1), date(2025, 9, 30))
    assert (periodic.current_fiscal_start, periodic.prior_fiscal_start) == (
        date(2026, 1, 1),
        date(2025, 1, 1),
    )
    assert result.preceding_year is not None
    assert result.preceding_year.current_year == SecReportedDuration(date(2025, 1, 1), _ANNUAL_END)
    assert result.preceding_year.prior_year == SecReportedDuration(
        date(2024, 1, 1), date(2024, 12, 31)
    )
    comparable = periodic.observe(issuer_cik=_CIK, cutoff=_CUTOFF)
    assert isinstance(comparable, tuple)
    operating = next(row for row in comparable if row.metric == "operating_income")
    assert operating.current.amount == Decimal(25)
    assert operating.prior.amount == Decimal(20)
    ttm = observe_sec_financial_operands(
        periodic, result.preceding_year, expected_cik=_CIK, cutoff=_CUTOFF
    ).ttm_operating_income
    assert isinstance(ttm, SecTTMOperatingIncome)
    assert ttm.amount_usd == Decimal(110)
    assert read.call_count == 1
    assert ttm.prior_year.filing.accession == annual[0].accession
    assert (
        ttm.current_ytd.filing.accession == ttm.prior_ytd.filing.accession == quarter[0].accession
    )


def test_preceding_annual_cash_uses_the_same_once_decoded_source_without_changing_current_facts(
    monkeypatch,
):
    read = Mock(wraps=sec_companyfacts._read_companyfacts)
    monkeypatch.setattr(sec_companyfacts, "_read_companyfacts", read)
    quarter, annual, rows = _packet()
    annual_rows, ytd_rows = rows[:2], rows[-2:]
    other = {
        tag: {
            "units": {
                "USD": [
                    {**point, "val": value} for point, value in zip(points, values, strict=True)
                ]
            }
        }
        for tag, points, values in (
            ("Revenues", rows, (1000, 900, 250, 200, 800, 700)),
            (
                "NetCashProvidedByUsedInOperatingActivities",
                [*annual_rows, *ytd_rows],
                (100, 90, -5, 25),
            ),
            (
                "PaymentsToAcquirePropertyPlantAndEquipment",
                [*annual_rows, ytd_rows[1]],
                (20, 10, 8),
            ),
            ("ShareBasedCompensation", annual_rows, (70, 65)),
            ("FinanceLeasePrincipalPayments", annual_rows, (8, 9)),
            ("PaymentsOfDividendsMinorityInterest", annual_rows, (3, 4)),
            ("PaymentsOfDividendsPreferredStockAndPreferenceStock", annual_rows, (5, 6)),
        )
    }
    other["CashAndCashEquivalentsAtCarryingValue"] = {
        "units": {
            "USD": [
                {"accn": quarter[0].accession, "form": "10-Q", "end": str(_QUARTER_END), "val": 42},
                {"accn": annual[0].accession, "form": "10-K", "end": str(_ANNUAL_END), "val": 100},
            ]
        }
    }
    selected = _select((annual, quarter), rows, other_facts=other)
    assert selected is not None
    periodic, year = selected.periodic, selected.preceding_year
    assert isinstance(periodic, SecFiscalQuarterInput)
    assert year is not None
    (issuer,) = observe_sec_issuer_financials((), {_CIK: periodic}, cutoff=_CUTOFF)
    observed = with_preceding_annual_cash(issuer, periodic, year, cutoff=_CUTOFF)
    assert replace(observed, preceding_annual_cash=None) == issuer
    assert observed.periodic_accession == quarter[0].accession
    assert observed.reported_balance_facts.measurement_date == _QUARTER_END
    assert observed.reported_balance_facts.facts[0].amount == 42
    comparisons = observed.preceding_annual_cash
    assert comparisons is not None
    assert {row.metric: (row.current.amount, row.prior.amount) for row in comparisons} == {
        "revenue": (1000, 900),
        "operating_cash_flow": (100, 90),
        "ppe_cash_paid": (20, 10),
        "share_based_compensation_non_cash": (70, 65),
        "finance_lease_principal_paid": (8, 9),
        "noncontrolling_dividends_cash_paid": (3, 4),
        "preferred_dividends_cash_paid": (5, 6),
    }
    for row in comparisons:
        assert row.basis == "annual"
        assert row.current_period.end == _ANNUAL_END
        assert row.current.filing.accession == row.prior.filing.accession == annual[0].accession
        assert row.current.companyfacts_body_sha256 == periodic.capture.body_sha256
    assert read.call_count == 1

    for invalid in (
        None,
        replace(year, capture=replace(year.capture, receipt_id="different:receipt")),
        replace(year, publicly_observed_by=None),
        replace(year, filing=replace(year.filing, accepted_at=periodic.filing.accepted_at)),
        replace(year, current_year=SecReportedDuration(date(2025, 1, 1), date(2025, 12, 30))),
    ):
        assert with_preceding_annual_cash(issuer, periodic, invalid, cutoff=_CUTOFF) == issuer
    assert (
        with_preceding_annual_cash(
            issuer, periodic, year, cutoff=periodic.capture.received_at - timedelta(microseconds=1)
        )
        == issuer
    )
    assert read.call_count == 1


def test_original_annual_itself_uses_the_adjacent_comparative_not_an_older_third_year():
    _, annual, rows = _packet()
    older = _row(annual, date(2023, 1, 1), date(2023, 12, 31), 80)
    result = _select((annual,), [older, *rows])
    assert result is not None
    assert isinstance(result.periodic, SecFiscalYearInput)
    assert result.periodic.prior_year.end == date(2024, 12, 31)
    assert result.preceding_year is None


@pytest.mark.parametrize("invalid_operating_row", [False, True])
def test_annual_replay_keeps_sales_and_cashflow_without_operating_income(invalid_operating_row):
    _, annual, rows = _packet()
    operating = [{**rows[0], "val": None}] if invalid_operating_row else []
    result = _select(
        (annual,),
        operating,
        other_facts={
            "Revenues": {"units": {"USD": [{**rows[0], "val": 250}, {**rows[1], "val": 200}]}},
            "NetCashProvidedByUsedInOperatingActivities": {
                "units": {"USD": [{**rows[0], "val": 0}, {**rows[1], "val": -5}]},
            },
        },
    )
    assert result is not None
    assert isinstance(result.periodic, SecFiscalYearInput)
    observations = result.periodic.observe(issuer_cik=_CIK, cutoff=_CUTOFF)
    assert isinstance(observations, tuple)
    by_metric = {row.metric: row for row in observations}
    assert by_metric["revenue"].current.amount == Decimal(250)
    assert by_metric["revenue"].prior.amount == Decimal(200)
    assert by_metric["operating_cash_flow"].current.amount == Decimal(0)
    assert by_metric["operating_cash_flow"].prior.amount == Decimal(-5)
    assert by_metric["operating_income"].current == (
        "invalid_fact" if invalid_operating_row else "no_fact_for_scope"
    )


def test_alternative_annual_columns_do_not_resolve_competing_dates_or_accept_foreign_units():
    _, annual, rows = _packet()
    dates = rows[:2]
    other_start = [{**rows[0], "start": "2025-01-02"}, rows[1]]
    assert (
        _select(
            (annual,),
            [],
            other_facts={
                "Revenues": {"units": {"USD": dates}},
                "NetCashProvidedByUsedInOperatingActivities": {"units": {"USD": other_start}},
            },
        )
        is None
    )
    assert _select((annual,), [], other_facts={"Revenues": {"units": {"JPY": dates}}}) is None


def test_annual_dates_allow_quarterly_replay_without_inventing_prior_fy_operating_income():
    quarter, annual, rows = _packet()
    result = _select(
        (quarter, annual),
        rows[2:],
        other_facts={"Revenues": {"units": {"USD": rows[:2]}}},
    )
    assert result is not None
    assert isinstance(result.periodic, SecFiscalQuarterInput)
    assert result.periodic.reporting_quarter == "Q3"
    assert (
        observe_sec_financial_operands(
            result.periodic, result.preceding_year, expected_cik=_CIK, cutoff=_CUTOFF
        ).ttm_operating_income
        == "no_fact_for_scope"
    )


def test_known_annual_dates_can_gain_an_independent_prior_column_without_inventing_prior_income():
    quarter, annual, rows = _packet()
    alternatives = {"Revenues": {"units": {"USD": rows[:2]}}}
    selected_year = _select((annual,), [{**rows[0], "val": 0}], other_facts=alternatives)
    assert selected_year is not None
    assert isinstance(selected_year.periodic, SecFiscalYearInput)
    observations = selected_year.periodic.observe(issuer_cik=_CIK, cutoff=_CUTOFF)
    assert isinstance(observations, tuple)
    operating = next(row for row in observations if row.metric == "operating_income")
    assert operating.current.amount == Decimal(0)
    assert operating.prior == "no_fact_for_scope"

    selected_quarter = _select((annual, quarter), [rows[0], *rows[2:]], other_facts=alternatives)
    assert selected_quarter is not None
    assert isinstance(selected_quarter.periodic, SecFiscalQuarterInput)
    ttm = observe_sec_financial_operands(
        selected_quarter.periodic,
        selected_quarter.preceding_year,
        expected_cik=_CIK,
        cutoff=_CUTOFF,
    ).ttm_operating_income
    assert isinstance(ttm, SecTTMOperatingIncome)
    assert ttm.amount_usd == Decimal(110)


@pytest.mark.parametrize("supplement", ["different_current", "invalid_value", "competing_priors"])
def test_unsound_annual_supplement_does_not_displace_the_verified_current_anchor(supplement):
    quarter, annual, rows = _packet()
    supplemental = rows[:2]
    if supplement == "different_current":
        supplemental[0] = {**rows[0], "start": "2025-01-02"}
    elif supplement == "invalid_value":
        supplemental[1] = {**rows[1], "val": None}
    else:
        supplemental.append({**rows[1], "start": "2024-01-02"})
    result = _select(
        (annual, quarter),
        [rows[0], *rows[2:]],
        other_facts={"Revenues": {"units": {"USD": supplemental}}},
    )
    assert result is not None
    assert isinstance(result.periodic, SecFiscalQuarterInput)
    assert result.preceding_year is not None
    assert result.preceding_year.current_year == SecReportedDuration(date(2025, 1, 1), _ANNUAL_END)
    assert result.preceding_year.prior_year is None


def test_alternative_revenue_concepts_can_confirm_dates_without_choosing_conflicting_amounts():
    _, annual, rows = _packet()
    combined = {
        "Revenues": {"units": {"USD": rows[:2]}},
        "RevenueFromContractWithCustomerExcludingAssessedTax": {
            "units": {"USD": [{**rows[0], "val": 101}, rows[1]]},
        },
        "NetCashProvidedByUsedInOperatingActivities": {"units": {"USD": rows[:2]}},
    }
    result = _select((annual,), [rows[0]], other_facts=combined)
    assert result is not None
    assert isinstance(result.periodic, SecFiscalYearInput)
    observations = result.periodic.observe(issuer_cik=_CIK, cutoff=_CUTOFF)
    assert isinstance(observations, tuple)
    by_metric = {row.metric: row for row in observations}
    assert by_metric["revenue"].current.reason == "conflicting_amounts"
    assert by_metric["operating_cash_flow"].prior.amount == Decimal(90)


def test_other_concept_cannot_select_one_of_two_competing_operating_prior_periods():
    quarter, annual, rows = _packet()
    other_prior = {**rows[1], "start": "2024-01-02"}
    result = _select(
        (annual, quarter),
        [*rows, other_prior],
        other_facts={"Revenues": {"units": {"USD": rows[:2]}}},
    )
    assert result is not None
    assert isinstance(result.periodic, SecFiscalQuarterInput)
    assert result.preceding_year is not None
    assert result.preceding_year.current_year == SecReportedDuration(date(2025, 1, 1), _ANNUAL_END)
    assert result.preceding_year.prior_year is None


def test_a_complete_operating_pair_keeps_its_dates_despite_a_competing_other_concept():
    _, annual, rows = _packet()
    alternate_prior = {**rows[1], "start": "2024-01-02"}
    result = _select(
        (annual,),
        rows[:2],
        other_facts={"Revenues": {"units": {"USD": [rows[0], alternate_prior]}}},
    )
    assert result is not None
    assert isinstance(result.periodic, SecFiscalYearInput)
    assert result.periodic.prior_year.start == date(2024, 1, 1)


@pytest.mark.parametrize("bad_amount", [None, False, "90"])
@pytest.mark.parametrize("alternate_dates", ["matching", "shifted_prior", "shifted_both"])
def test_annual_operating_fact_keeps_its_period_even_when_its_amount_is_invalid(
    bad_amount, alternate_dates
):
    _, annual, rows = _packet()
    alternate = rows[:2]
    if alternate_dates != "matching":
        alternate[1] = {**alternate[1], "start": "2024-01-02"}
    if alternate_dates == "shifted_both":
        alternate[0] = {**alternate[0], "start": "2025-01-02"}
        alternate[1] = {**alternate[1], "end": "2025-01-01"}

    result = _select(
        (annual,),
        [rows[0], {**rows[1], "val": bad_amount}],
        other_facts={"Revenues": {"units": {"USD": alternate}}},
    )
    assert result is not None
    assert isinstance(result.periodic, SecFiscalYearInput)
    assert result.periodic.current_year.start == date(2025, 1, 1)
    assert result.periodic.prior_year.start == date(2024, 1, 1)
    observations = result.periodic.observe(issuer_cik=_CIK, cutoff=_CUTOFF)
    assert isinstance(observations, tuple)
    by_metric = {row.metric: row for row in observations}
    assert by_metric["operating_income"].current.amount == Decimal(100)
    assert by_metric["operating_income"].prior == "invalid_fact"
    if alternate_dates == "matching":
        assert by_metric["revenue"].prior.amount == Decimal(90)
    else:
        assert by_metric["revenue"].prior == "no_fact_for_scope"


def test_year_end_parent_equity_survives_a_short_comparative_without_becoming_growth():
    # Greif 2026 10-K, 0001628280-26-074759: 12 months vs an 11-month transition.
    end = date(2026, 9, 30)
    annual = _evidence("10-K", sequence=74759, end=end)
    rows = [
        _row(annual, date(2025, 10, 1), end, 436_300_000),
        _row(annual, date(2024, 11, 1), date(2025, 9, 30), 167_600_000),
    ]
    fact = {"accn": annual[0].accession, "form": "10-K", "end": str(end)}
    result = _select(
        (annual,),
        rows,
        other_facts={
            "StockholdersEquity": {"units": {"USD": [{**fact, "val": 2_870_100_000}]}},
            "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest": {
                "units": {"USD": [{**fact, "val": 2_908_700_000}]}
            },
        },
    )
    assert result is not None
    assert isinstance(result.periodic, SecFiscalYearInput)
    assert result.periodic.prior_year is None
    assert result.periodic.observe(issuer_cik=_CIK, cutoff=_CUTOFF) == ()
    equity = observe_sec_year_end_equity(result.periodic, expected_cik=_CIK, cutoff=_CUTOFF)
    assert isinstance(equity, SecParentEquity)
    assert (equity.amount_usd, equity.period_end) == (2_870_100_000, end)


def _assert_current_year_only(result):
    assert result is not None
    assert isinstance(result.periodic, SecFiscalYearInput)
    assert result.periodic.current_year.end == _ANNUAL_END
    assert result.periodic.prior_year is None
    assert result.periodic.observe(issuer_cik=_CIK, cutoff=_CUTOFF) == ()


def test_a_competing_operating_period_is_not_discarded_just_because_its_amount_is_invalid():
    _, annual, rows = _packet()
    _assert_current_year_only(
        _select(
            (annual,),
            [*rows[:2], {**rows[1], "start": "2024-01-02", "val": None}],
            other_facts={"Revenues": {"units": {"USD": rows[:2]}}},
        )
    )


def test_the_10k_metadata_rule_does_not_admit_invalid_quarterly_operands():
    quarter, annual, rows = _packet()
    invalid = [*rows[:5], {**rows[5], "val": None}]
    assert _select((annual, quarter), invalid) is None


@pytest.mark.parametrize("missing_operating", [True, False])
def test_one_complete_quarterly_sales_concept_preserves_independent_facts(missing_operating):
    quarter, annual, rows = _packet()
    operating = rows[:2] if missing_operating else [*rows[:3], {**rows[3], "val": None}, *rows[4:]]
    equity = {
        "accn": quarter[0].accession,
        "form": "10-Q",
        "end": _QUARTER_END.isoformat(),
        "val": 80,
    }
    selected = _select(
        (annual, quarter),
        operating,
        other_facts={
            "Revenues": {"units": {"USD": rows[2:]}},
            "StockholdersEquity": {"units": {"USD": [equity]}},
        },
    )
    assert selected is not None
    periodic = selected.periodic
    assert isinstance(periodic, SecFiscalQuarterInput)
    assert periodic.reporting_quarter == "Q3"
    assert periodic.current_quarter == SecReportedDuration(date(2026, 7, 1), _QUARTER_END)
    observations = periodic.observe(issuer_cik=_CIK, cutoff=_CUTOFF)
    assert isinstance(observations, tuple)
    income = {row.metric: row for row in observations}
    assert (income["revenue"].current.amount, income["revenue"].prior.amount) == (25, 20)
    if missing_operating:
        assert income["operating_income"].current == "no_fact_for_scope"
        assert income["operating_income"].prior == "no_fact_for_scope"
    else:
        assert income["operating_income"].current.amount == 25
        assert income["operating_income"].prior == "invalid_fact"
    operands = observe_sec_financial_operands(
        periodic, selected.preceding_year, expected_cik=_CIK, cutoff=_CUTOFF
    )
    assert isinstance(operands.equity, SecParentEquity)
    assert operands.equity.amount_usd == 80
    if missing_operating:
        assert operands.ttm_operating_income == "no_fact_for_scope"
    else:
        assert isinstance(operands.ttm_operating_income, SecTTMOperatingIncome)
        assert operands.ttm_operating_income.amount_usd == 110


def test_first_quarter_can_use_the_same_reported_dates_for_quarter_and_ytd():
    _, annual, rows = _packet()
    current_end = date(2026, 3, 31)
    quarter = _evidence("10-Q", sequence=2, end=current_end)
    sales = [
        _row(quarter, date(2026, 1, 1), current_end, 20),
        _row(quarter, date(2025, 1, 1), date(2025, 3, 31), 15),
    ]
    result = _select(
        (annual, quarter), rows[:2], other_facts={"Revenues": {"units": {"USD": sales}}}
    )
    assert result is not None
    assert isinstance(result.periodic, SecFiscalQuarterInput)
    assert result.periodic.reporting_quarter == "Q1"
    assert result.periodic.current_fiscal_start == result.periodic.current_quarter.start
    assert result.periodic.prior_fiscal_start == result.periodic.prior_quarter.start


@pytest.mark.parametrize(
    "partial", ["Revenues", "RevenueFromContractWithCustomerExcludingAssessedTax"]
)
def test_tax_inclusive_dates_do_not_complete_a_partial_primary_sales_series(partial):
    quarter, annual, rows = _packet()
    revenue = {
        partial: {"units": {"USD": rows[2:4]}},
        "RevenueFromContractWithCustomerIncludingAssessedTax": {"units": {"USD": rows[2:]}},
    }
    assert _select((annual, quarter), rows[:4], other_facts=revenue) is None


def test_complete_quarterly_operating_dates_do_not_move_when_sales_uses_a_different_column():
    quarter, annual, rows = _packet()
    revenue = [{**rows[2], "start": "2026-07-02"}, *rows[3:]]
    selected = _select(
        (annual, quarter), rows, other_facts={"Revenues": {"units": {"USD": revenue}}}
    )
    assert selected is not None
    assert isinstance(selected.periodic, SecFiscalQuarterInput)
    assert selected.periodic.current_quarter.start == date(2026, 7, 1)


@pytest.mark.parametrize(
    "problem",
    [
        "missing_ytd",
        "nil_ytd",
        "mixed",
        "cashflow",
        "foreign_unit",
        "different_accession",
        "different_form",
    ],
)
def test_quarterly_sales_cannot_make_up_an_independently_unproved_period(problem):
    quarter, annual, rows = _packet()
    name = "NetCashProvidedByUsedInOperatingActivities" if problem == "cashflow" else "Revenues"
    unit = "EUR" if problem == "foreign_unit" else "USD"
    revenue = rows[2:]
    other_facts = {name: {"units": {unit: revenue}}}
    if problem in {"missing_ytd", "mixed"}:
        missing = revenue.pop()
        if problem == "mixed":
            other_facts["RevenueFromContractWithCustomerExcludingAssessedTax"] = {
                "units": {"USD": [missing]}
            }
    elif problem == "nil_ytd":
        revenue[-1] = {**revenue[-1], "val": None}
    elif problem == "different_accession":
        revenue[-1] = {**revenue[-1], "accn": "0001234567-26-999999"}
    elif problem == "different_form":
        revenue[-1] = {**revenue[-1], "form": "10-K"}
    assert _select((annual, quarter), rows[:2], other_facts=other_facts) is None


@pytest.mark.parametrize("where", ["operating", "other_revenue"])
@pytest.mark.parametrize("outside_comparison", [False, True])
def test_an_incomplete_concept_can_still_dispute_a_candidate_quarter_date(
    where, outside_comparison
):
    quarter, annual, rows = _packet()
    shifted = {**rows[2], "start": "2026-07-02", "val": None}
    revenue = rows[2:]
    if outside_comparison:
        revenue[0] = {**revenue[0], "start": "2026-07-03"}
        revenue[1] = {**revenue[1], "start": "2025-07-04"}
    operating = rows[:2]
    evidence = {"Revenues": {"units": {"USD": revenue}}}
    if where == "operating":
        operating.append(shifted)
    else:
        evidence["RevenueFromContractWithCustomerExcludingAssessedTax"] = {
            "units": {"USD": [shifted]}
        }
    assert _select((annual, quarter), operating, other_facts=evidence) is None


def test_dated_prior_ytd_disputes_fallback_even_without_its_own_standalone_quarter():
    quarter, annual, rows = _packet()
    competing = {**rows[-1], "end": "2025-10-01", "val": None}
    evidence = {"Revenues": {"units": {"USD": rows[2:]}}}
    assert _select((annual, quarter), [*rows[:2], competing], other_facts=evidence) is None


def test_equivalent_revenue_dates_prove_the_quarter_without_silently_picking_an_amount():
    quarter, annual, rows = _packet()
    first = rows[2:]
    second = [{**rows[2], "val": 21}, *rows[3:]]
    result = _select(
        (annual, quarter),
        rows[:2],
        other_facts={
            "Revenues": {"units": {"USD": first}},
            "RevenueFromContractWithCustomerExcludingAssessedTax": {"units": {"USD": second}},
        },
    )
    assert result is not None
    assert isinstance(result.periodic, SecFiscalQuarterInput)
    observations = result.periodic.observe(issuer_cik=_CIK, cutoff=_CUTOFF)
    assert observations[0].current.reason == "conflicting_amounts"


@pytest.mark.parametrize("reported_operating_current", [False, True])
@pytest.mark.parametrize("cash_flow_dates", ["matching", "shifted_prior", "shifted_both"])
def test_other_annual_concepts_cannot_hide_an_invalid_amount_by_shifting_its_dates(
    reported_operating_current, cash_flow_dates
):
    _, annual, rows = _packet()
    revenue = [{**rows[0], "val": 250}, {**rows[1], "val": None}]
    cash_flow = [{**rows[0], "val": 0}, {**rows[1], "val": -5}]
    if cash_flow_dates != "matching":
        cash_flow[1]["start"] = "2024-01-02"
    if cash_flow_dates == "shifted_both":
        cash_flow[0]["start"] = "2025-01-02"
        cash_flow[1]["end"] = "2025-01-01"
    result = _select(
        (annual,),
        [rows[0]] if reported_operating_current else [],
        other_facts={
            "Revenues": {"units": {"USD": revenue}},
            "NetCashProvidedByUsedInOperatingActivities": {"units": {"USD": cash_flow}},
        },
    )
    if cash_flow_dates != "matching":
        if cash_flow_dates == "shifted_both" and not reported_operating_current:
            assert result is None  # The current year itself is ambiguous.
        else:
            _assert_current_year_only(result)
        return
    assert result is not None
    assert isinstance(result.periodic, SecFiscalYearInput)
    observations = result.periodic.observe(issuer_cik=_CIK, cutoff=_CUTOFF)
    assert isinstance(observations, tuple)
    by_metric = {item.metric: item for item in observations}
    assert by_metric["revenue"].current.amount == Decimal(250)
    assert by_metric["revenue"].prior == "invalid_fact"
    assert by_metric["operating_cash_flow"].current.amount == Decimal(0)
    assert by_metric["operating_cash_flow"].prior.amount == Decimal(-5)


@pytest.mark.parametrize("invalid_column", [0, 1])
def test_a_non_numeric_alternative_cannot_be_the_only_support_for_an_annual_period(invalid_column):
    _, annual, rows = _packet()
    revenue = rows[:2]
    revenue[invalid_column] = {**revenue[invalid_column], "val": None}
    result = _select((annual,), [], other_facts={"Revenues": {"units": {"USD": revenue}}})
    if invalid_column == 0:
        assert result is None
    else:
        _assert_current_year_only(result)


@pytest.mark.parametrize("wrong_scope", ["accession", "currency"])
def test_wrong_scope_does_not_veto_supported_same_filing_annual_dates(wrong_scope):
    _, annual, rows = _packet()
    invalid = {**rows[1], "start": "2024-01-02", "val": None}
    if wrong_scope == "accession":
        invalid["accn"] = "0001234567-26-999999"
    result = _select(
        (annual,),
        [],
        other_facts={
            "Revenues": {
                "units": {"JPY" if wrong_scope == "currency" else "USD": [rows[0], invalid]}
            },
            "NetCashProvidedByUsedInOperatingActivities": {"units": {"USD": rows[:2]}},
        },
    )
    assert result is not None
    assert isinstance(result.periodic, SecFiscalYearInput)
    assert result.periodic.prior_year.start == date(2024, 1, 1)


def test_later_amendment_of_older_quarter_never_becomes_the_latest_period():
    quarter, annual, rows = _packet()
    older = _evidence(
        "10-Q/A",
        sequence=4,
        end=date(2026, 6, 30),
        accepted=datetime(2026, 11, 1, 18, tzinfo=UTC),
    )
    result = _select((older, quarter, annual), rows)
    assert result is not None
    assert result.periodic.filing == quarter[0]


def test_same_period_amendment_without_columns_is_not_silently_replaced_by_original():
    quarter, annual, rows = _packet()
    amended = _evidence(
        "10-Q/A",
        sequence=4,
        end=_QUARTER_END,
        accepted=datetime(2026, 11, 1, 18, tzinfo=UTC),
    )
    assert _select((amended, quarter, annual), rows) is None
    amended_rows = [
        {**row, "accn": amended[0].accession, "form": "10-Q/A"}
        for row in rows
        if row["accn"] == quarter[0].accession
    ]
    result = _select((amended, quarter, annual), [*rows, *amended_rows])
    assert result is not None
    assert result.periodic.filing == amended[0]


def test_future_public_index_does_not_hide_a_proved_current_period():
    quarter, annual, rows = _packet()
    amended = _evidence(
        "10-Q/A",
        sequence=4,
        end=_QUARTER_END,
        accepted=_CUTOFF - timedelta(seconds=1),
    )
    result = _select((annual, amended, quarter), rows)
    assert result is not None
    assert result.periodic.filing == quarter[0]


@pytest.mark.parametrize("index", [4, 5])
def test_missing_cumulative_column_cannot_turn_standalone_third_quarter_into_first(index):
    quarter, annual, rows = _packet()
    rows.pop(index)
    assert _select((quarter, annual), rows) is None


def test_exact_quarter_facts_without_an_admitted_annual_anchor_do_not_prove_fiscal_start():
    quarter, year, rows = _packet()
    assert _select((quarter,), rows) is None
    assert (
        _select(
            (quarter, (year[0], replace(year[1], observed_at=_CUTOFF + timedelta(seconds=1)))), rows
        )
        is None
    )


def test_visible_fiscal_calendar_shift_cannot_be_bridged_with_old_full_year():
    quarter, annual, rows = _packet()
    rows[4] = _row(quarter, date(2026, 4, 1), _QUARTER_END, 50)
    rows[5] = _row(quarter, date(2025, 4, 1), date(2025, 9, 30), 45)
    assert _select((quarter, annual), rows) is None


def test_short_transition_year_is_never_a_full_year_anchor_even_when_dates_are_adjacent():
    quarter, annual, rows = _packet()
    transition = _evidence("10-K", sequence=2, end=date(2026, 3, 31))
    rows.append(_row(transition, date(2026, 1, 1), date(2026, 3, 31), 9))
    rows[4] = _row(quarter, date(2026, 4, 1), _QUARTER_END, 50)
    rows[5] = _row(quarter, date(2025, 4, 1), date(2025, 9, 30), 45)
    assert _select((quarter, annual, transition), rows) is None


@pytest.mark.parametrize("current", ["quarter", "annual"])
def test_different_qualifying_spans_are_not_disambiguated_by_native_order(current):
    quarter, annual, rows = _packet()
    second = (
        _row(quarter, date(2026, 7, 2), _QUARTER_END, 25)
        if current == "quarter"
        else _row(annual, date(2025, 1, 2), _ANNUAL_END, 100)
    )
    assert _select((quarter, annual), [*rows, second]) is None
    assert _select((annual, quarter), [second, *reversed(rows)]) is None


def test_exact_duplicate_source_spans_and_receipts_are_not_ambiguous():
    quarter, annual, rows = _packet()
    clean = _select((quarter, annual), rows)
    repeated = _select((quarter, annual, quarter), [*rows, *rows])
    assert repeated is not None
    assert clean is not None
    assert isinstance(repeated.periodic, SecFiscalQuarterInput)
    assert isinstance(clean.periodic, SecFiscalQuarterInput)
    assert repeated.periodic.current_quarter == clean.periodic.current_quarter


def test_quarterly_ttm_after_transition_year_uses_only_its_three_reported_amounts():
    # Rigetti's FY2022 10-K compares 12 months with 11. Only the full year enters Q1 2023 TTM.
    annual_end, quarter_end = date(2022, 12, 31), date(2023, 3, 31)
    annual = _evidence("10-K", sequence=1, end=annual_end)
    quarter = _evidence("10-Q", sequence=2, end=quarter_end)
    rows = [
        _row(annual, date(2022, 1, 1), annual_end, -109_080_000),
        _row(annual, date(2021, 2, 1), date(2021, 12, 31), -34_129_000),
        _row(quarter, date(2023, 1, 1), quarter_end, -22_020_000),
        _row(quarter, date(2022, 1, 1), date(2022, 3, 31), -25_272_000),
    ]
    result = _select((quarter, annual), rows)
    assert result is not None
    assert isinstance(result.periodic, SecFiscalQuarterInput)
    assert result.preceding_year is not None
    assert result.preceding_year.prior_year is None
    income = observe_sec_financial_operands(
        result.periodic, result.preceding_year, expected_cik=_CIK, cutoff=_CUTOFF
    ).ttm_operating_income
    assert isinstance(income, SecTTMOperatingIncome)
    assert income.amount_usd == Decimal(-105_828_000)
    assert (income.period.start, income.period.end) == (date(2022, 4, 1), quarter_end)


@pytest.mark.parametrize("weeks", [52, 53])
@pytest.mark.parametrize("quarter_number", [1, 2])
def test_week_based_fiscal_year_starts_and_complete_trailing_duration_are_native(
    weeks, quarter_number
):
    prior_start = date(2025, 2, 2)
    start = prior_start + timedelta(weeks=weeks)
    prior_end = start - timedelta(days=1)
    quarter_end = start + timedelta(weeks=13 * quarter_number, days=-1)
    previous_quarter_end = prior_start + timedelta(weeks=13 * quarter_number, days=-1)
    annual = _evidence("10-K", sequence=1, end=prior_end)
    quarter = _evidence("10-Q", sequence=3, end=quarter_end)
    rows = [
        _row(annual, prior_start, prior_end, 100),
        _row(annual, prior_start - timedelta(weeks=52), prior_start - timedelta(days=1), 90),
        _row(quarter, start, quarter_end, 40),
        _row(quarter, prior_start, previous_quarter_end, 30),
    ]
    if quarter_number == 2:
        rows.extend(
            [
                _row(quarter, start + timedelta(weeks=13), quarter_end, 22),
                _row(quarter, prior_start + timedelta(weeks=13), previous_quarter_end, 18),
            ]
        )
    result = _select((quarter, annual), rows)
    assert result is not None
    assert isinstance(result.periodic, SecFiscalQuarterInput)
    assert result.periodic.reporting_quarter == f"Q{quarter_number}"
    assert (result.periodic.current_fiscal_start, result.periodic.prior_fiscal_start) == (
        start,
        prior_start,
    )
    ttm = observe_sec_financial_operands(
        result.periodic, result.preceding_year, expected_cik=_CIK, cutoff=_CUTOFF
    ).ttm_operating_income
    assert isinstance(ttm, SecTTMOperatingIncome)
    assert ttm.amount_usd == Decimal(110)
    assert (ttm.period.end - ttm.period.start).days + 1 == 7 * weeks
