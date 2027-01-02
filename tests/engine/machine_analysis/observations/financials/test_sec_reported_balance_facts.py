"""Reduced public balance examples with synthetic CompanyFacts receipts."""

from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from json import dumps, loads

import pytest
from tests.engine.machine_analysis.observations.financials.test_sec_fiscal_observations import (
    _ALPHABET,
    _CUTOFF,
    _quarter,
    _subjects,
)

from baibai_engine.machine_analysis.observations.financials import sec_fiscal_observations
from baibai_engine.machine_analysis.observations.financials.sec_companyfacts import (
    SecPublicFilingObservation,
    SecReportedDuration,
    observe_sec_reported_balance_facts,
    sec_filing_index_url,
)
from baibai_engine.machine_analysis.observations.financials.sec_fiscal_observations import (
    SecFiscalYearInput,
    observe_sec_issuer_financials,
)

CASH = "CashAndCashEquivalentsAtCarryingValue"
CASH_WITH_RESTRICTED = "CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents"
RESTRICTED = "RestrictedCashAndCashEquivalents"
RESTRICTED_AT_CARRY = "RestrictedCashAndCashEquivalentsAtCarryingValue"
RESTRICTED_CURRENT = "RestrictedCashCurrent"
RESTRICTED_NONCURRENT = "RestrictedCashNoncurrent"
AFS_DEBT_CURRENT = "AvailableForSaleSecuritiesDebtSecuritiesCurrent"
RESTRICTED_TAGS = (
    CASH_WITH_RESTRICTED,
    RESTRICTED,
    RESTRICTED_AT_CARRY,
    RESTRICTED_CURRENT,
    RESTRICTED_NONCURRENT,
)
DEBT_C = "LongTermDebtCurrent"
DEBT_NC = "LongTermDebtNoncurrent"
LONG_TERM_DEBT = "LongTermDebt"
NOTES_NC = "LongTermNotesPayable"
DEBT_LEASE_NC = "LongTermDebtAndCapitalLeaseObligations"
DEBT_LEASE_C = "LongTermDebtAndCapitalLeaseObligationsCurrent"
DEBT_LEASE_TOTAL = "LongTermDebtAndCapitalLeaseObligationsIncludingCurrentMaturities"
DEBT_LEASE_TAGS = (DEBT_LEASE_NC, DEBT_LEASE_C, DEBT_LEASE_TOTAL)
CURRENT_DEBT = "DebtCurrent"
CP = "CommercialPaper"
REDEEMABLE_NCI = "RedeemableNoncontrollingInterestEquityCarryingAmount"
NCI = "MinorityInterest"
FINANCE_C = "FinanceLeaseLiabilityCurrent"
FINANCE_NC = "FinanceLeaseLiabilityNoncurrent"
OPERATING_C = "OperatingLeaseLiabilityCurrent"
OPERATING_NC = "OperatingLeaseLiabilityNoncurrent"
TAGS = (CASH, DEBT_C, DEBT_NC, FINANCE_C, FINANCE_NC, OPERATING_C, OPERATING_NC)


def _with_index(source):
    return replace(
        source,
        publicly_observed_by=SecPublicFilingObservation(
            source.filing.issuer_cik,
            source.filing.accession,
            _CUTOFF,
            "public:index",
            sec_filing_index_url(source.filing.issuer_cik, source.filing.accession),
            source.report_end,
        ),
    )


def _row(source, amount, **updates):
    return {
        "accn": source.filing.accession,
        "form": source.filing.form,
        "end": source.report_end.isoformat(),
        "val": amount,
        **updates,
    }


def _with_facts(source, rows_by_tag):
    data = loads(source.capture.body)
    for key, units in rows_by_tag.items():
        data["facts"]["us-gaap"][key] = {"units": units}
    raw = dumps(data).encode()
    return replace(
        source,
        capture=replace(source.capture, body=raw, body_sha256=sha256(raw).hexdigest()),
    )


def _annual(period_end):
    quarter = _quarter(_ALPHABET)
    # Calendar annual and explicit 52-week annual use the issuer's own reported dates.
    if period_end == date(2026, 9, 26):
        current = SecReportedDuration(date(2025, 9, 28), period_end)
        prior = SecReportedDuration(date(2024, 9, 29), date(2025, 9, 27))
    elif period_end == date(2026, 11, 1):
        current = SecReportedDuration(date(2025, 11, 3), period_end)
        prior = SecReportedDuration(date(2024, 11, 4), date(2025, 11, 2))
    elif period_end == date(2026, 10, 31):
        current = SecReportedDuration(date(2025, 11, 1), period_end)
        prior = SecReportedDuration(date(2024, 11, 1), date(2025, 10, 31))
    else:
        current = SecReportedDuration(date(2025, 10, 1), period_end)
        prior = SecReportedDuration(date(2024, 10, 1), date(2025, 9, 30))
    accepted = datetime.fromisoformat("2026-11-15T19:00:00Z")
    filing = replace(quarter.filing, form="10-K", accepted_at=accepted, published_at=accepted)
    raw = dumps({"cik": int(_ALPHABET), "facts": {"us-gaap": {}}}).encode()
    capture = replace(quarter.capture, body=raw, body_sha256=sha256(raw).hexdigest())
    return _with_index(SecFiscalYearInput(capture, filing, current, prior))


def _observe(source, *, cutoff=_CUTOFF, expected_cik=_ALPHABET):
    return observe_sec_reported_balance_facts(
        source.capture,
        source.filing,
        expected_cik=expected_cik,
        report_end=source.report_end,
        cutoff=cutoff,
        publicly_observed_by=source.publicly_observed_by,
    )


@pytest.mark.parametrize(
    ("end", "amounts"),
    [
        # NGVC FY2026, issuer-wide exact standard facts.
        (date(2026, 9, 30), (32076000, 58000, 1394000, 4310000, 40421000, 37925000, 236183000)),
        # ASYS: missing long-term debt amounts are not a zero finding.
        (date(2026, 9, 30), (83471000, None, None, 111000, 93000, 2086000, 15092000)),
        # IMKTA: the requested cash concept is absent, although the legal filing displays cash.
        (date(2026, 9, 26), (None, 17481301, 479808116, 891169, 1479758, 4638890, 17730097)),
    ],
    ids=["ngvc-seven", "asys-no-debt-concept", "imkta-no-cash-concept"],
)
def test_current_annual_reports_preserve_only_their_exact_observed_concepts(end, amounts):
    source = _annual(end)
    source = _with_facts(
        source,
        {
            tag: {
                "USD": [
                    _row(source, val, end=source.prior_year.end.isoformat()),
                    _row(source, val),
                    _row(source, val + 100, accn=f"{_ALPHABET}-26-000088", form="8-K"),
                ]
            }
            for tag, val in zip(TAGS, amounts, strict=True)
            if val is not None
        },
    )
    if amounts[0] is None:
        # IMKTA's displayed cash uses the narrower CashEquivalentsAtCarryingValue
        # tag and the CF aggregate including restricted cash, not this exact concept.
        source = _with_facts(
            source,
            {
                tag: {"USD": [_row(source, 459257393)]}
                for tag in (
                    "CashEquivalentsAtCarryingValue",
                    CASH_WITH_RESTRICTED,
                )
            },
        )
    actual = _observe(source)
    assert actual is not None
    assert actual.measurement_date == end
    assert actual.filing == source.filing
    assert actual.companyfacts_receipt_id == source.capture.receipt_id
    assert actual.companyfacts_received_at == source.capture.received_at
    assert actual.companyfacts_body_sha256 == source.capture.body_sha256
    assert actual.publicly_observed_by == source.publicly_observed_by
    assert actual.scope == "filing_entity"
    assert actual.unit == "USD"
    expected = [
        (f"us-gaap:{tag}", Decimal(val), (f"/facts/us-gaap/{tag}/units/USD/1",))
        for tag, val in zip(TAGS, amounts, strict=True)
        if val is not None
    ]
    if amounts[0] is None:
        expected.append(
            (
                f"us-gaap:{CASH_WITH_RESTRICTED}",
                Decimal(459257393),
                (f"/facts/us-gaap/{CASH_WITH_RESTRICTED}/units/USD/0",),
            )
        )
    assert [(row.concept, row.amount, row.fact_paths) for row in actual.facts] == expected


@pytest.mark.parametrize(
    ("end", "observed"),
    [
        # DE: the current debt aggregate already includes current finance leases.
        (
            date(2026, 11, 1),
            ((FINANCE_C, 41000000, 39000000), (CURRENT_DEBT, 15102000000, 13796000000)),
        ),
        # NDSN: newly reported commercial paper with explicit zero in the previous column.
        (date(2026, 10, 31), ((DEBT_C, 36598000, 315000000), (CP, 218500000, 0))),
        # ADBE-like separate generic long-term debt and current debt.
        (
            date(2026, 10, 31),
            ((CURRENT_DEBT, 1597000000, 0), (LONG_TERM_DEBT, 4766000000, 6210000000)),
        ),
        # CSL-like aggregate overlap, and MGM-like equality with the
        # noncurrent line. Neither establishes disjoint debt components.
        (
            date(2026, 10, 31),
            (
                (DEBT_C, 5300000, 5300000),
                (DEBT_NC, 2887400000, 2887400000),
                (LONG_TERM_DEBT, 2892700000, 2892700000),
            ),
        ),
        (
            date(2026, 10, 31),
            ((DEBT_NC, 5668986000, 5668986000), (LONG_TERM_DEBT, 5668986000, 5668986000)),
        ),
        # FSS Q3 amounts in a reduced annual fixture: disclosed total differs
        # from the carrying amounts, and current finance leases already overlap.
        (
            date(2026, 10, 31),
            (
                (FINANCE_C, 400000, 400000),
                (DEBT_LEASE_NC, 419900000, 419900000),
                (DEBT_LEASE_C, 400000, 400000),
                (DEBT_LEASE_TOTAL, 421500000, 421500000),
            ),
        ),
    ],
    ids=[
        "de-current-aggregate-overlap",
        "ndsn-commercial-paper",
        "adbe-generic-long-term-debt",
        "csl-debt-aggregate-overlap",
        "mgm-debt-noncurrent-overlap",
        "fss-combined-debt-lease-overlap",
    ],
)
def test_reported_debt_lines_remain_separate_report_end_facts(end, observed):
    source = _annual(end)
    source = _with_facts(
        source,
        {
            tag: {
                "USD": [
                    _row(source, prior, end=source.prior_year.end.isoformat()),
                    _row(source, current),
                    _row(source, current + 100, accn=f"{_ALPHABET}-26-000088"),
                ]
            }
            for tag, current, prior in observed
        },
    )
    # Neither an unselected broad borrowing concept nor a missing literal supplies
    # a component of an inferred debt total.
    source = _with_facts(source, {"ShortTermBorrowings": {"USD": [_row(source, 1000)]}})
    result = _observe(source)
    assert result is not None
    assert result.measurement_date == end
    assert result.filing == source.filing
    assert result.companyfacts_receipt_id == source.capture.receipt_id
    assert result.companyfacts_body_sha256 == source.capture.body_sha256
    assert [(row.concept, row.amount, row.fact_paths) for row in result.facts] == [
        (f"us-gaap:{tag}", Decimal(current), (f"/facts/us-gaap/{tag}/units/USD/1",))
        for tag, current, _ in observed
    ]


def test_gme_notes_payable_is_separate_from_other_debt():
    # GME 2026-10-31 10-Q (0001326380-26-000075), exact reported amounts
    # and instant dates in a synthetic annual receipt, with an overlap control.
    source = _annual(date(2026, 10, 31))
    older = [
        _row(source, 4162600000, end="2025-11-01"),
        _row(source, 4164300000, end="2026-01-31"),
    ]
    source = _with_facts(
        source,
        {
            CASH: {"USD": [_row(source, 5139900000)]},
            LONG_TERM_DEBT: {"USD": [_row(source, 2779500000)]},
            NOTES_NC: {
                "USD": [
                    *older,
                    _row(source, 2779500000),
                    _row(source, 1, accn=f"{_ALPHABET}-26-000088"),
                ],
            },
        },
    )
    actual = _observe(source)
    assert actual is not None
    assert actual.measurement_date == source.report_end
    assert actual.filing == source.filing
    assert actual.companyfacts_body_sha256 == source.capture.body_sha256
    assert [(row.concept, row.amount, row.fact_paths) for row in actual.facts] == [
        (f"us-gaap:{tag}", Decimal(amount), (f"/facts/us-gaap/{tag}/units/USD/{index}",))
        for tag, amount, index in (
            (CASH, 5139900000, 0),
            (LONG_TERM_DEBT, 2779500000, 0),
            (NOTES_NC, 2779500000, 2),
        )
    ]
    previous = _observe(_with_facts(source, {NOTES_NC: {"USD": older}}))
    assert previous is not None
    assert previous.facts == actual.facts[:-1]


@pytest.mark.parametrize(
    "tag",
    [
        CURRENT_DEBT,
        CP,
        REDEEMABLE_NCI,
        NCI,
        LONG_TERM_DEBT,
        *DEBT_LEASE_TAGS,
        *RESTRICTED_TAGS,
        AFS_DEBT_CURRENT,
        NOTES_NC,
    ],
)
def test_optional_instant_explicit_zero_is_not_a_prior_or_missing_value(tag):
    source = _annual(date(2026, 10, 31))
    source = _with_facts(
        source,
        {tag: {"USD": [_row(source, 0), _row(source, 100, end=source.prior_year.end.isoformat())]}},
    )
    result = _observe(source)
    assert result is not None
    assert [(row.concept, row.amount) for row in result.facts] == [(f"us-gaap:{tag}", Decimal(0))]
    # Conflicting current values are unknown; neither prior nor another concept fills them.
    conflict = _with_facts(source, {tag: {"USD": [_row(source, 0), _row(source, 1)]}})
    assert _observe(conflict) is None
    foreign = _with_facts(source, {tag: {"EUR": [_row(source, 0)]}})
    assert _observe(foreign) is None


@pytest.mark.parametrize(
    ("start", "end", "previous_end", "current_amount", "previous_amount"),
    [
        # BOOM: same carrying value at two report dates, not the cash settlement.
        (date(2026, 7, 1), date(2026, 9, 30), date(2025, 12, 31), 187080000, 187080000),
        # CPB: redeemable and permanent noncontrolling interests are separate.
        (date(2026, 8, 3), date(2026, 11, 1), date(2026, 8, 2), 309000000, 304000000),
    ],
    ids=["boom-redeemable-nci", "cpb-redeemable-nci"],
)
def test_redeemable_nci_carrying_amount_is_the_selected_instant_only(
    start, end, previous_end, current_amount, previous_amount
):
    quarter = _quarter(_ALPHABET)
    accepted = datetime.fromisoformat("2026-11-15T19:00:00Z")
    source = _with_index(
        replace(
            quarter,
            current_quarter=SecReportedDuration(start, end),
            filing=replace(quarter.filing, accepted_at=accepted, published_at=accepted),
        )
    )
    older = _row(source, previous_amount, end=previous_end.isoformat())
    current = _row(source, current_amount)
    other = _row(source, current_amount + 1, accn=f"{_ALPHABET}-26-000088")
    competitors = {
        NCI: {"USD": [_row(source, 2000000)]},
        "OtherLiabilitiesCurrent": {"USD": [_row(source, 87400000)]},
    }
    source = _with_facts(source, {**competitors, REDEEMABLE_NCI: {"USD": [older, current, other]}})
    result = _observe(source)
    assert result is not None
    assert result.measurement_date == end
    assert result.filing == source.filing
    assert result.companyfacts_receipt_id == source.capture.receipt_id
    assert result.companyfacts_body_sha256 == source.capture.body_sha256
    assert [(row.concept, row.amount, row.fact_paths) for row in result.facts] == [
        (
            f"us-gaap:{REDEEMABLE_NCI}",
            Decimal(current_amount),
            (f"/facts/us-gaap/{REDEEMABLE_NCI}/units/USD/1",),
        ),
        (f"us-gaap:{NCI}", Decimal(2000000), (f"/facts/us-gaap/{NCI}/units/USD/0",)),
    ]
    # Permanent equity or current liabilities after a redemption reclassification
    # do not establish the current temporary-equity carrying amount.
    prior_only = _with_facts(source, {REDEEMABLE_NCI: {"USD": [older]}})
    permanent_only = _observe(prior_only)
    assert permanent_only is not None
    assert permanent_only.facts == result.facts[1:]


def test_veev_current_available_for_sale_debt_is_not_cash():
    # Reduced SEC CompanyFacts 2026-10-31 VEEV balance and synthetic receipt binding.
    cik = "0001393052"
    quarter = _quarter(cik)
    end = date(2026, 10, 31)
    accepted = datetime.fromisoformat("2026-12-04T21:06:36Z")
    received = datetime.fromisoformat("2026-12-10T04:38:09Z")
    filing = replace(
        quarter.filing,
        accession="0001393052-26-000050",
        accepted_at=accepted,
        published_at=None,
        publication_ref=None,
        received_at=received,
    )
    source = replace(
        quarter,
        filing=filing,
        capture=replace(quarter.capture, received_at=received),
        reporting_quarter="Q3",
        current_quarter=SecReportedDuration(date(2026, 8, 1), end),
        prior_quarter=SecReportedDuration(date(2025, 8, 1), date(2025, 10, 31)),
        current_fiscal_start=date(2026, 2, 1),
        prior_fiscal_start=date(2025, 2, 1),
        publicly_observed_by=SecPublicFilingObservation(
            cik,
            filing.accession,
            received,
            "public:index",
            sec_filing_index_url(cik, filing.accession),
            end,
        ),
    )
    source = _with_facts(
        source,
        {
            CASH: {"USD": [_row(source, 1869028000)]},
            CASH_WITH_RESTRICTED: {"USD": [_row(source, 1871337000)]},
            RESTRICTED: {"USD": [_row(source, 2309000)]},
            AFS_DEBT_CURRENT: {
                "USD": [
                    _row(source, 5139581000, end="2026-01-31"),
                    _row(
                        source, 5858175000, fy=2027, fp="Q3", filed="2026-12-04", frame="CY2026Q3I"
                    ),
                    _row(source, 2, accn=f"{cik}-26-000088"),
                ],
            },
            # Synthetic competitors do not supply or override the named concept.
            "ShortTermInvestments": {"USD": [_row(source, 5858175000)]},
            "AvailableForSaleDebtSecuritiesAmortizedCostBasis": {
                "USD": [_row(source, 5928529000)],
            },
        },
    )
    result = _observe(source, expected_cik=cik, cutoff=received)
    assert result is not None
    assert result.measurement_date == end
    assert result.filing == filing
    assert result.companyfacts_received_at == received
    assert result.companyfacts_body_sha256 == source.capture.body_sha256
    assert result.publicly_observed_by == source.publicly_observed_by
    assert [(row.concept, row.amount, row.fact_paths) for row in result.facts] == [
        (f"us-gaap:{tag}", Decimal(amount), (f"/facts/us-gaap/{tag}/units/USD/{index}",))
        for tag, amount, index in (
            (CASH, 1869028000, 0),
            (CASH_WITH_RESTRICTED, 1871337000, 0),
            (RESTRICTED, 2309000, 0),
            (AFS_DEBT_CURRENT, 5858175000, 1),
        )
    ]
    prior_only = _with_facts(
        source, {AFS_DEBT_CURRENT: {"USD": [_row(source, 5139581000, end="2026-01-31")]}}
    )
    older = _observe(prior_only, expected_cik=cik, cutoff=received)
    assert older is not None
    assert older.facts == result.facts[:-1]
    assert _observe(source, expected_cik=cik, cutoff=received - timedelta(microseconds=1)) is None


def test_permanent_nci_is_pinned_to_the_report_end_not_a_cash_distribution():
    source = _annual(date(2026, 10, 31))
    source = _with_facts(
        source,
        {
            # IMMR 10-Q at 2026-10-31 reports these amounts; reduced synthetic binding.
            NCI: {
                "USD": [
                    _row(source, 270240000, end="2026-04-30"),
                    _row(source, 282546000),
                    _row(source, 999, accn=f"{_ALPHABET}-26-000088"),
                ]
            },
            "PaymentsOfDividendsMinorityInterest": {
                "USD": [_row(source, 3776000, start="2026-05-01")]
            },
        },
    )
    result = _observe(source)
    assert result is not None
    assert [(row.concept, row.amount, row.fact_paths) for row in result.facts] == [
        (f"us-gaap:{NCI}", Decimal(282546000), (f"/facts/us-gaap/{NCI}/units/USD/1",))
    ]
    assert result.measurement_date == date(2026, 10, 31)
    assert result.companyfacts_body_sha256 == source.capture.body_sha256


def test_quarter_keeps_independent_instant_evidence_without_merging_stock_classes(monkeypatch):
    source = _with_index(_quarter(_ALPHABET))
    source = _with_facts(
        source,
        {
            CASH: {"USD": [_row(source, 0), _row(source, 0)]},
            FINANCE_NC: {"USD": [_row(source, 12.25)]},
            DEBT_C: {"USD": [_row(source, 10), _row(source, 11)]},
            DEBT_NC: {"USD": [_row(source, 30, start="2026-01-01")]},
            FINANCE_C: {"USD": [_row(source, 40, end="2026-01-25")]},
            OPERATING_C: {"EUR": [_row(source, 20)]},
            OPERATING_NC: {"USD": [_row(source, -1)]},
            # The exact combined concepts are independent of the near alias and
            # unavailable debt-only or separate finance-lease components.
            "LongTermDebtAndFinanceLeaseObligationsCurrent": {"USD": [_row(source, 90)]},
            DEBT_LEASE_NC: {"USD": [_row(source, 419900000)]},
            DEBT_LEASE_C: {"USD": [_row(source, 400000)]},
            DEBT_LEASE_TOTAL: {"USD": [_row(source, 421500000)]},
            CASH_WITH_RESTRICTED: {"USD": [_row(source, 100)]},
        },
    )
    result = _observe(source)
    assert result is not None
    assert [(row.concept, row.amount, row.fact_paths) for row in result.facts] == [
        (
            "us-gaap:" + CASH,
            Decimal(0),
            tuple(f"/facts/us-gaap/{CASH}/units/USD/{i}" for i in (0, 1)),
        ),
        ("us-gaap:" + FINANCE_NC, Decimal("12.25"), (f"/facts/us-gaap/{FINANCE_NC}/units/USD/0",)),
        *(
            (f"us-gaap:{tag}", Decimal(value), (f"/facts/us-gaap/{tag}/units/USD/0",))
            for tag, value in zip(DEBT_LEASE_TAGS, (419900000, 400000, 421500000), strict=True)
        ),
        (
            f"us-gaap:{CASH_WITH_RESTRICTED}",
            Decimal(100),
            (f"/facts/us-gaap/{CASH_WITH_RESTRICTED}/units/USD/0",),
        ),
    ]
    subjects = _subjects(_ALPHABET, "GOOG", "GOOGL")
    (issuer,) = observe_sec_issuer_financials(subjects, {_ALPHABET: source}, cutoff=_CUTOFF)
    assert issuer.symbols == ("GOOG", "GOOGL")
    assert issuer.reported_balance_facts == result
    assert issuer.periodic_accession == source.filing.accession

    # Same source bytes and old periodic path: only the optional evidence differs.
    monkeypatch.setattr(
        sec_fiscal_observations, "observe_sec_reported_balance_facts", lambda *a, **k: None
    )
    (baseline,) = observe_sec_issuer_financials(subjects, {_ALPHABET: source}, cutoff=_CUTOFF)
    assert replace(issuer, reported_balance_facts=None) == baseline


@pytest.mark.parametrize(
    "updates",
    [
        {"accn": f"{_ALPHABET}-26-000088", "form": "8-K"},
        {"form": "10-K"},
        {"end": "2026-01-25"},
        {"start": "2026-01-01"},
        {"val": None},
        {"val": "42"},
    ],
)
@pytest.mark.parametrize(
    "tag",
    [
        CASH,
        CURRENT_DEBT,
        CP,
        REDEEMABLE_NCI,
        NCI,
        CASH_WITH_RESTRICTED,
        *DEBT_LEASE_TAGS,
        AFS_DEBT_CURRENT,
        NOTES_NC,
    ],
)
def test_missing_or_malformed_exact_balance_row_is_not_zero(updates, tag):
    source = _with_index(_quarter(_ALPHABET))
    source = _with_facts(source, {tag: {"USD": [_row(source, 42, **updates)]}})
    assert _observe(source) is None


@pytest.mark.parametrize(
    "observed",
    [
        # IMMR-like combined amount is not the exact arithmetic sum of these two literals.
        ((CASH, 99289000), (CASH_WITH_RESTRICTED, 121611000), (RESTRICTED, 22300000)),
        # RVTY-like separately reported current and noncurrent restricted cash.
        (
            (CASH, 592799000),
            (CASH_WITH_RESTRICTED, 593966000),
            (RESTRICTED_CURRENT, 600000),
            (RESTRICTED_NONCURRENT, 567000),
        ),
        # POR-like combined amount must not fill unobserved cash-only.
        ((CASH_WITH_RESTRICTED, 69000000),),
        # COO-like explicit zero is separate from an unobserved restricted concept.
        ((CASH, 118300000), (CASH_WITH_RESTRICTED, 118300000), (RESTRICTED_AT_CARRY, 0)),
    ],
)
def test_restricted_cash_reported_concepts_are_separate_not_inferred_availability(observed):
    source = _annual(date(2026, 10, 31))
    source = _with_facts(
        source,
        {
            tag: {
                "USD": [
                    _row(source, value + 1, end=source.prior_year.end.isoformat()),
                    _row(source, value),
                    _row(source, value + 2, accn=f"{_ALPHABET}-26-000088"),
                ]
            }
            for tag, value in observed
        },
    )
    result = _observe(source)
    assert result is not None
    assert result.measurement_date == source.report_end
    assert result.scope == "filing_entity"
    assert result.companyfacts_body_sha256 == source.capture.body_sha256
    assert [(row.concept, row.amount, row.fact_paths) for row in result.facts] == [
        (f"us-gaap:{tag}", Decimal(value), (f"/facts/us-gaap/{tag}/units/USD/1",))
        for tag, value in observed
    ]


@pytest.mark.parametrize(
    "tag",
    [
        CASH,
        CURRENT_DEBT,
        CP,
        REDEEMABLE_NCI,
        NCI,
        LONG_TERM_DEBT,
        *DEBT_LEASE_TAGS,
        OPERATING_NC,
        CASH_WITH_RESTRICTED,
        AFS_DEBT_CURRENT,
        NOTES_NC,
    ],
)
def test_only_ordinary_noncontrolling_equity_accepts_a_negative_instant_amount(tag):
    source = _with_index(_quarter(_ALPHABET))
    source = _with_facts(source, {tag: {"USD": [_row(source, -2000)]}})
    observed = _observe(source)
    if tag != NCI:
        assert observed is None
    else:
        assert observed is not None
        assert [(fact.concept, fact.amount, fact.fact_paths) for fact in observed.facts] == [
            (f"us-gaap:{NCI}", Decimal(-2000), (f"/facts/us-gaap/{NCI}/units/USD/0",))
        ]


@pytest.mark.parametrize("tag", [CASH, AFS_DEBT_CURRENT, NOTES_NC])
def test_wrong_binding_or_clock_cannot_impute_report_end_balances(tag):
    source = _with_index(_quarter(_ALPHABET))
    assert _observe(source) is None
    source = _with_facts(source, {tag: {"USD": [_row(source, 42)]}})
    assert _observe(source) is not None
    assert _observe(source, expected_cik="0001045810") is None
    assert _observe(source, cutoff=_CUTOFF - timedelta(microseconds=1)) is None
    assert _observe(replace(source, publicly_observed_by=None)) is None
    assert (
        _observe(
            replace(
                source,
                publicly_observed_by=replace(
                    source.publicly_observed_by, report_end=date(2026, 7, 25)
                ),
            )
        )
        is None
    )
    assert _observe(replace(source, capture=replace(source.capture, body_sha256="0" * 64))) is None
