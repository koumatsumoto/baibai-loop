from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from json import dumps

import pytest

from baibai_engine.machine_analysis.models.company_financials.reported_comparisons import (
    sec_reported_change,
)
from baibai_engine.machine_analysis.observations.financials.sec_companyfacts import (
    SecFilingWitness,
    SecIssuerUsdObservation,
    SecPublicFilingObservation,
    SecReportedDuration,
    SecRevenueAmbiguity,
    observe_sec_annual_comparatives,
    observe_sec_comparatives,
    observe_sec_revenue,
    sec_filing_index_url,
)
from baibai_engine.machine_analysis.observations.financials.sec_fiscal_observations import (
    SecFiscalQuarterInput,
    SecIssuerFinancialObservations,
)
from baibai_engine.machine_analysis.observations.financials.sec_operands import (
    SecParentEquity,
    observe_sec_quarter_inputs,
)
from baibai_engine.machine_analysis.observations.financials.sec_period_selection import (
    select_sec_fiscal_periods,
)
from baibai_engine.machine_analysis.screening.policies.us_financial_discovery import (
    USQuarterEndEquity,
    USTTMOperatingIncome,
    evaluate_us_financial_discovery,
)
from baibai_engine.primitives.sec_companyfacts import SecCompanyFactsCapture

_CIK = "0000000042"
_ACCESSION = "0000000042-26-000019"
_OTHER = "0000000042-26-000021"
_REVENUE = "Revenues"
_OTHER_REVENUE = "RevenueFromContractWithCustomerExcludingAssessedTax"
_INCOME = "OperatingIncomeLoss"
_CFO = "NetCashProvidedByUsedInOperatingActivities"
_CONTINUING_CFO = "NetCashProvidedByUsedInOperatingActivitiesContinuingOperations"
_PPE = "PaymentsToAcquirePropertyPlantAndEquipment"
_PRODUCTIVE_ASSETS = "PaymentsToAcquireProductiveAssets"
_OTHER_ASSETS = "PaymentsToAcquireOtherProductiveAssets"
_SOFTWARE = "PaymentsToDevelopSoftware"
_SOFTWARE_CASH = "PaymentsForSoftware"
_LEASE_EQUIPMENT = "PaymentsToAcquireEquipmentOnLease"
_SBC = "ShareBasedCompensation"
_FINANCE_LEASE_PRINCIPAL = "FinanceLeasePrincipalPayments"
_NCI_DIVIDENDS = "PaymentsOfDividendsMinorityInterest"
_PREFERRED_DIVIDENDS = "PaymentsOfDividendsPreferredStockAndPreferenceStock"
_COMMON_REPURCHASE = "PaymentsForRepurchaseOfCommonStock"
_COMMON_DIVIDENDS = "PaymentsOfDividendsCommonStock"
_LT_DEBT_REPAYMENTS = "RepaymentsOfLongTermDebt"
_LT_DEBT_ISSUANCE = "ProceedsFromIssuanceOfLongTermDebt"
_NET_TAXES_PAID = "IncomeTaxesPaidNet"
_NET_INTEREST_PAID = "InterestPaidNet"
_INVESTMENT_PURCHASE = "PaymentsToAcquireInvestments"
_INVESTMENT_PROCEEDS = "ProceedsFromSaleMaturityAndCollectionsOfInvestments"
_COMMON_ISSUANCE = "ProceedsFromIssuanceOfCommonStock"
_EQUITY_ISSUANCE_OR_SALE = "ProceedsFromIssuanceOrSaleOfEquity"
_Q = SecReportedDuration(date(2026, 7, 1), date(2026, 9, 30))
_PRIOR_Q = SecReportedDuration(date(2025, 7, 1), date(2025, 9, 30))
_YTD = SecReportedDuration(date(2026, 1, 1), _Q.end)
_PRIOR_YTD = SecReportedDuration(date(2025, 1, 1), _PRIOR_Q.end)
_ACCEPTED = datetime.fromisoformat("2026-10-29T00:10:00Z")
_PUBLIC = _ACCEPTED + timedelta(seconds=20)
_RECEIPT = _PUBLIC + timedelta(days=1)
_FILING = SecFilingWitness(
    _CIK, _ACCESSION, "10-Q", "filing", _ACCEPTED, _PUBLIC, "public", _RECEIPT
)


def _fact(period, value, **overrides):
    return {
        "accn": _ACCESSION,
        "form": "10-Q",
        "start": period.start.isoformat(),
        "end": period.end.isoformat(),
        "val": value,
        "fy": 2026,
        "fp": "Q3",
        **overrides,
    }


def _sample():
    return {
        _REVENUE: [_fact(_YTD, 31), _fact(_Q, 12), _fact(_PRIOR_Q, 10)],
        _INCOME: [_fact(_YTD, 22), _fact(_PRIOR_Q, 7), _fact(_Q, 9)],
        _CFO: [_fact(_Q, 88), _fact(_YTD, -2), _fact(_PRIOR_YTD, 14)],
        _PPE: [_fact(_PRIOR_YTD, 3), _fact(_YTD, 15), _fact(_Q, 89)],
    }


def _capture(facts, *, cik=42):
    body = dumps(
        {
            "cik": cik,
            "facts": {
                "us-gaap": {
                    tag: {"units": amounts if isinstance(amounts, dict) else {"USD": amounts}}
                    for tag, amounts in facts.items()
                }
            },
        }
    ).encode()
    return SecCompanyFactsCapture("companyfacts", _RECEIPT, sha256(body).hexdigest(), body)


def _observe(source, *, filing=_FILING, **kwargs):
    return observe_sec_comparatives(
        source,
        filing,
        **{
            "expected_cik": _CIK,
            "reporting_quarter": "Q3",
            "current_quarter": _Q,
            "prior_quarter": _PRIOR_Q,
            "current_fiscal_start": _YTD.start,
            "prior_fiscal_start": _PRIOR_YTD.start,
            "cutoff": _RECEIPT,
            **kwargs,
        },
    )


def _by_metric(result):
    assert isinstance(result, tuple)
    return {row.metric: row for row in result}


@pytest.mark.parametrize("reverse", [False, True])
def test_exact_scope_and_sign_ignore_filing_fy_label_and_row_order(reverse):
    raw = _sample()
    if reverse:
        raw = {tag: rows[::-1] for tag, rows in raw.items()}
    capture = _capture(raw)
    result = _by_metric(_observe(capture))
    for metric, tag, periods, values, basis in (
        ("revenue", _REVENUE, (_Q, _PRIOR_Q), (12, 10), "quarter"),
        ("operating_income", _INCOME, (_Q, _PRIOR_Q), (9, 7), "quarter"),
        ("operating_cash_flow", _CFO, (_YTD, _PRIOR_YTD), (-2, 14), "year_to_date"),
        ("ppe_cash_paid", _PPE, (_YTD, _PRIOR_YTD), (15, 3), "year_to_date"),
    ):
        row = result[metric]
        assert (row.current_period, row.prior_period, row.basis) == (*periods, basis)
        for fact, period, value in zip((row.current, row.prior), periods, values, strict=True):
            assert isinstance(fact, SecIssuerUsdObservation)
            assert (fact.amount, fact.unit, fact.scope) == (Decimal(value), "USD", "filing_entity")
            assert fact.concept == f"us-gaap:{tag}"
            assert (fact.period_start, fact.period_end) == (period.start, period.end)
            assert (fact.filing, fact.companyfacts_body_sha256) == (_FILING, capture.body_sha256)
            assert fact.fact_paths == (
                f"/facts/us-gaap/{tag}/units/USD/{raw[tag].index(_fact(period, value))}",
            )


@pytest.mark.parametrize(
    ("metric", "tag"),
    [
        ("operating_cash_flow_continuing_operations", _CONTINUING_CFO),
        ("productive_assets_cash_paid", _PRODUCTIVE_ASSETS),
        ("other_productive_assets_cash_paid", _OTHER_ASSETS),
        ("software_development_cash_paid", _SOFTWARE),
        ("software_cash_paid", _SOFTWARE_CASH),
        ("lease_equipment_acquisition_cash_paid", _LEASE_EQUIPMENT),
        ("share_based_compensation_non_cash", _SBC),
        ("finance_lease_principal_paid", _FINANCE_LEASE_PRINCIPAL),
        ("noncontrolling_dividends_cash_paid", _NCI_DIVIDENDS),
        ("preferred_dividends_cash_paid", _PREFERRED_DIVIDENDS),
        ("common_stock_repurchases_cash_paid", _COMMON_REPURCHASE),
        ("common_stock_dividends_cash_paid", _COMMON_DIVIDENDS),
        ("long_term_debt_repayments_cash_paid", _LT_DEBT_REPAYMENTS),
        ("long_term_debt_issuance_cash_received", _LT_DEBT_ISSUANCE),
        ("income_taxes_paid_net", _NET_TAXES_PAID),
        ("interest_paid_excluding_capitalized", _NET_INTEREST_PAID),
        ("investment_purchase_cash_paid", _INVESTMENT_PURCHASE),
        ("investment_sale_maturity_collection_cash_received", _INVESTMENT_PROCEEDS),
        ("common_stock_issuance_cash_received", _COMMON_ISSUANCE),
        ("equity_issuance_or_sale_cash_received", _EQUITY_ISSUANCE_OR_SALE),
    ],
)
def test_supplemental_period_facts_use_exact_native_scope_without_replacing_cfo_or_ppe(metric, tag):
    raw = _sample()
    baseline = _by_metric(_observe(_capture(raw)))
    assert metric not in baseline
    raw[tag] = [
        _fact(_YTD, 12),
        _fact(_PRIOR_YTD, 9),
        _fact(_Q, 88),
        _fact(_YTD, 99, accn=_OTHER),
    ]
    capture = _capture(raw)
    rows = _by_metric(_observe(capture))
    assert set(rows) == {*baseline, metric}
    for base_metric in ("operating_cash_flow", "ppe_cash_paid"):
        for column in ("current", "prior"):
            assert (
                getattr(rows[base_metric], column).amount
                == getattr(baseline[base_metric], column).amount
            )
    for fact, index, period, amount in (
        (rows[metric].current, 0, _YTD, 12),
        (rows[metric].prior, 1, _PRIOR_YTD, 9),
    ):
        assert isinstance(fact, SecIssuerUsdObservation)
        assert (fact.amount, fact.concept, fact.scope, fact.unit) == (
            Decimal(amount),
            f"us-gaap:{tag}",
            "filing_entity",
            "USD",
        )
        assert (fact.period_start, fact.period_end) == (period.start, period.end)
        assert fact.filing == _FILING
        assert fact.companyfacts_body_sha256 == capture.body_sha256
        assert fact.fact_paths == (f"/facts/us-gaap/{tag}/units/USD/{index}",)
    raw[tag] = {"EUR": [_fact(_YTD, 15)], "USD": [_fact(_PRIOR_YTD, 0)]}
    row = _by_metric(_observe(_capture(raw)))[metric]
    assert row.current == "no_fact_for_scope"
    assert row.prior.amount == 0
    raw[tag] = [_fact(_Q, 1), _fact(_YTD, 2, accn=_OTHER)]
    assert metric not in _by_metric(_observe(_capture(raw)))
    raw[tag] = [_fact(_YTD, 3), _fact(_YTD, 4), _fact(_PRIOR_YTD, 5)]
    row = _by_metric(_observe(_capture(raw)))[metric]
    assert row.current == "invalid_fact"
    assert row.prior.amount == 5


@pytest.mark.parametrize(
    ("metric", "tag"),
    [
        ("share_based_compensation_non_cash", _SBC),
        ("finance_lease_principal_paid", _FINANCE_LEASE_PRINCIPAL),
        ("noncontrolling_dividends_cash_paid", _NCI_DIVIDENDS),
        ("preferred_dividends_cash_paid", _PREFERRED_DIVIDENDS),
        ("common_stock_repurchases_cash_paid", _COMMON_REPURCHASE),
        ("common_stock_dividends_cash_paid", _COMMON_DIVIDENDS),
        ("long_term_debt_repayments_cash_paid", _LT_DEBT_REPAYMENTS),
        ("long_term_debt_issuance_cash_received", _LT_DEBT_ISSUANCE),
        ("income_taxes_paid_net", _NET_TAXES_PAID),
        ("interest_paid_excluding_capitalized", _NET_INTEREST_PAID),
        ("investment_purchase_cash_paid", _INVESTMENT_PURCHASE),
        ("investment_sale_maturity_collection_cash_received", _INVESTMENT_PROCEEDS),
        ("common_stock_issuance_cash_received", _COMMON_ISSUANCE),
        ("equity_issuance_or_sale_cash_received", _EQUITY_ISSUANCE_OR_SALE),
    ],
)
def test_reported_supplemental_reversals_keep_the_original_sign(metric, tag):
    raw = _sample()
    baseline = _by_metric(_observe(_capture(raw)))
    raw[tag] = [_fact(_YTD, -7), _fact(_PRIOR_YTD, 5)]
    rows = _by_metric(_observe(_capture(raw)))
    row = rows.pop(metric)
    for fact, amount in ((row.current, -7), (row.prior, 5)):
        assert isinstance(fact, SecIssuerUsdObservation)
        assert fact.amount == amount
        assert fact.concept == f"us-gaap:{tag}"
    assert set(rows) == set(baseline)
    for metric in ("operating_cash_flow", "ppe_cash_paid"):
        assert rows[metric].current.amount == baseline[metric].current.amount
        assert rows[metric].prior.amount == baseline[metric].prior.amount


@pytest.mark.parametrize("components", [False, True])
def test_productive_assets_are_not_ppe_or_sum_of_payment_components(components):
    raw = _sample()
    raw[_PRODUCTIVE_ASSETS] = [_fact(_YTD, 20), _fact(_PRIOR_YTD, 10)]
    if components:
        raw[_OTHER_ASSETS] = [_fact(_YTD, 3), _fact(_PRIOR_YTD, 4)]
        raw[_SOFTWARE] = [_fact(_YTD, 2), _fact(_PRIOR_YTD, 2)]
        raw[_SOFTWARE_CASH] = [_fact(_YTD, 6), _fact(_PRIOR_YTD, 4)]
        raw[_LEASE_EQUIPMENT] = [_fact(_YTD, 8), _fact(_PRIOR_YTD, 7)]
    else:
        del raw[_PPE]
    comparisons = _observe(_capture(raw))
    rows = _by_metric(comparisons)
    assert rows["productive_assets_cash_paid"].current.amount == 20
    assert rows["productive_assets_cash_paid"].prior.amount == 10
    if components:
        assert rows["ppe_cash_paid"].current.amount == 15
        assert rows["other_productive_assets_cash_paid"].current.amount == 3
        assert rows["software_development_cash_paid"].current.amount == 2
        assert rows["software_cash_paid"].current.amount == 6
        assert rows["lease_equipment_acquisition_cash_paid"].current.amount == 8
    else:
        assert rows["ppe_cash_paid"].current == "unmapped_concept_or_unit"
        assert "other_productive_assets_cash_paid" not in rows
        assert "software_development_cash_paid" not in rows
        assert "software_cash_paid" not in rows
        assert "lease_equipment_acquisition_cash_paid" not in rows
    assert (
        rows["operating_cash_flow"].current.amount,
        rows["operating_cash_flow"].prior.amount,
    ) == (-2, 14)

    del raw[_CFO]
    without_cash = _by_metric(_observe(_capture(raw)))
    assert without_cash["productive_assets_cash_paid"].current.amount == 20
    if components:
        assert without_cash["software_cash_paid"].current.amount == 6
        assert without_cash["lease_equipment_acquisition_cash_paid"].current.amount == 8
    assert without_cash["operating_cash_flow"].current == "unmapped_concept_or_unit"


def test_common_repurchase_cash_is_literal_not_other_equity_or_tax_withholding():
    raw = _sample()
    baseline = _by_metric(_observe(_capture(raw)))
    raw["PaymentsForRepurchaseOfEquity"] = [_fact(_YTD, 200), _fact(_PRIOR_YTD, 100)]
    raw["PaymentsRelatedToTaxWithholdingForShareBasedCompensation"] = [
        _fact(_YTD, 10),
        _fact(_PRIOR_YTD, 5),
    ]
    assert set(_by_metric(_observe(_capture(raw)))) == set(baseline)

    raw[_COMMON_REPURCHASE] = [_fact(_YTD, 80), _fact(_PRIOR_YTD, 100)]
    row = _by_metric(_observe(_capture(raw)))["common_stock_repurchases_cash_paid"]
    assert (row.current.amount, row.prior.amount) == (80, 100)


def test_common_dividend_cash_payment_excludes_aggregate_and_per_share_facts():
    raw = _sample()
    baseline = _by_metric(_observe(_capture(raw)))
    raw["PaymentsOfDividends"] = [_fact(_YTD, 30), _fact(_PRIOR_YTD, 20)]
    raw["DividendsCommonStock"] = [_fact(_YTD, 25), _fact(_PRIOR_YTD, 15)]
    raw["CommonStockDividendsPerShareDeclared"] = {
        "USD/shares": [_fact(_YTD, 2), _fact(_PRIOR_YTD, 1)]
    }
    raw["CommonStockDividendsPerShareCashPaid"] = {
        "USD/shares": [_fact(_YTD, 2), _fact(_PRIOR_YTD, 1)]
    }
    assert set(_by_metric(_observe(_capture(raw)))) == set(baseline)
    raw[_COMMON_DIVIDENDS] = [_fact(_YTD, 0), _fact(_PRIOR_YTD, 3)]
    row = _by_metric(_observe(_capture(raw)))["common_stock_dividends_cash_paid"]
    assert (row.current.amount, row.prior.amount) == (0, 3)


def test_long_term_financing_flows_are_not_other_debt_or_lease_facts():
    raw = _sample()
    baseline = _by_metric(_observe(_capture(raw)))
    for tag in (
        "RepaymentsOfSeniorDebt",
        "RepaymentsOfLongTermLinesOfCredit",
        "ProceedsFromLinesOfCredit",
    ):
        raw[tag] = [_fact(_YTD, 200), _fact(_PRIOR_YTD, 100)]
    assert set(_by_metric(_observe(_capture(raw)))) == set(baseline)
    raw[_FINANCE_LEASE_PRINCIPAL] = [_fact(_YTD, 4), _fact(_PRIOR_YTD, 3)]
    raw[_LT_DEBT_REPAYMENTS] = [_fact(_YTD, 1150), _fact(_PRIOR_YTD, 500)]
    raw[_LT_DEBT_ISSUANCE] = [_fact(_YTD, 750), _fact(_PRIOR_YTD, 0)]
    rows = _by_metric(_observe(_capture(raw)))
    for metric, values in (
        ("finance_lease_principal_paid", (4, 3)),
        ("long_term_debt_repayments_cash_paid", (1150, 500)),
        ("long_term_debt_issuance_cash_received", (750, 0)),
    ):
        assert (rows[metric].current.amount, rows[metric].prior.amount) == values
    assert (
        rows["operating_cash_flow"].current.amount == baseline["operating_cash_flow"].current.amount
    )
    assert rows["ppe_cash_paid"].current.amount == baseline["ppe_cash_paid"].current.amount


def test_net_tax_and_excluding_capitalized_interest_have_no_gross_or_accrual_alias():
    raw = _sample()
    baseline = _by_metric(_observe(_capture(raw)))
    for tag in ("IncomeTaxesPaid", "IncomeTaxExpenseBenefit", "InterestPaid", "InterestExpense"):
        raw[tag] = [_fact(_YTD, 37), _fact(_PRIOR_YTD, 21)]
    assert set(_by_metric(_observe(_capture(raw)))) == set(baseline)

    # Net refunds are distinct from a zero or missing net-tax fact.
    raw[_NET_TAXES_PAID] = [_fact(_YTD, -35), _fact(_PRIOR_YTD, 267)]
    raw[_NET_INTEREST_PAID] = [_fact(_YTD, 0)]
    rows = _by_metric(_observe(_capture(raw)))
    taxes = rows.pop("income_taxes_paid_net")
    interest = rows.pop("interest_paid_excluding_capitalized")
    assert (taxes.current.amount, taxes.prior.amount) == (-35, 267)
    assert interest.current.amount == 0
    assert interest.prior == "no_fact_for_scope"
    assert set(rows) == set(baseline)
    assert (
        rows["operating_cash_flow"].current.amount == baseline["operating_cash_flow"].current.amount
    )
    assert rows["ppe_cash_paid"].current.amount == baseline["ppe_cash_paid"].current.amount


def test_preferred_dividend_cash_payment_is_literal_reported_amount_not_accrual_or_alias():
    # KODK's actual financing cash payments differ from DividendsPreferredStockCash.
    # Related concepts are not a substitute for the literal payment concept.
    raw = _sample()
    baseline = _by_metric(_observe(_capture(raw)))
    raw["DividendsPreferredStockCash"] = [
        _fact(_YTD, 4_000_000),
        _fact(_PRIOR_YTD, 3_000_000),
    ]
    raw["PaymentsOfDividendsPreferredStock"] = [
        _fact(_YTD, 6_000_000),
        _fact(_PRIOR_YTD, 2_000_000),
    ]
    assert set(_by_metric(_observe(_capture(raw)))) == set(baseline)


def test_hov_annual_preferred_cash_payments_keep_exact_two_years_and_receipts():
    # Reduced HOV fiscal 2026 original 10-K cash-flow statement, not a saved
    # production capture. The three reported years happen to have equal amounts.
    cik, accession = "0000357294", "0001753926-26-002480"
    current = SecReportedDuration(date(2025, 11, 1), date(2026, 10, 31))
    prior = SecReportedDuration(date(2024, 11, 1), date(2025, 10, 31))
    older = SecReportedDuration(date(2023, 11, 1), date(2024, 10, 31))
    accepted = datetime.fromisoformat("2026-12-22T21:02:11Z")
    cutoff = accepted + timedelta(days=1)
    filing = SecFilingWitness(cik, accession, "10-K", "filing", accepted, None, None, cutoff)
    index = SecPublicFilingObservation(
        cik, accession, cutoff, "index", sec_filing_index_url(cik, accession), current.end
    )
    raw = {
        _PREFERRED_DIVIDENDS: [
            _fact(period, 10_675_000, accn=accession, form="10-K", fp="FY")
            for period in (older, current, prior)
        ],
        "DividendsPreferredStockCash": [
            _fact(current, 13_000_000, accn=accession, form="10-K", fp="FY")
        ],
    }
    capture = replace(_capture(raw, cik=int(cik)), received_at=cutoff)
    rows = _by_metric(
        observe_sec_annual_comparatives(
            capture,
            filing,
            expected_cik=cik,
            current_year=current,
            prior_year=prior,
            cutoff=cutoff,
            publicly_observed_by=index,
        )
    )
    row = rows["preferred_dividends_cash_paid"]
    assert (row.basis, row.current_period, row.prior_period) == ("annual", current, prior)
    for fact, position, period in ((row.current, 1, current), (row.prior, 2, prior)):
        assert isinstance(fact, SecIssuerUsdObservation)
        assert (fact.amount, fact.concept, fact.scope, fact.unit) == (
            Decimal(10_675_000),
            f"us-gaap:{_PREFERRED_DIVIDENDS}",
            "filing_entity",
            "USD",
        )
        assert (fact.period_start, fact.period_end) == (period.start, period.end)
        assert fact.filing == filing
        assert fact.publicly_observed_by == index
        assert fact.companyfacts_receipt_id == capture.receipt_id
        assert fact.companyfacts_received_at == capture.received_at
        assert fact.companyfacts_body_sha256 == capture.body_sha256
        assert fact.fact_paths == (f"/facts/us-gaap/{_PREFERRED_DIVIDENDS}/units/USD/{position}",)


def test_mur_reported_continuing_cash_is_not_total_cash_or_capex():
    # Literal CompanyFacts-shaped fixture from the cash-flow statement in MUR's
    # 2026 Q3 10-Q (0001628280-26-070224). The actual CompanyFacts receipt was
    # not read; neither this capture nor its witnesses is a production receipt.
    accession = "0001628280-26-070224"
    cik = "0000717423"
    raw = {
        _CONTINUING_CFO: [
            _fact(_YTD, 1_517_609_000, accn=accession),
            _fact(_PRIOR_YTD, 998_162_000, accn=accession),
        ],
        _OTHER_ASSETS: [
            _fact(_YTD, 1_333_039_000, accn=accession),
            _fact(_PRIOR_YTD, 827_007_000, accn=accession),
        ],
        _CFO: [_fact(_YTD, 1_700_000_000, accn=_OTHER)],
    }
    filing = replace(
        _FILING, issuer_cik=cik, accession=accession, published_at=None, publication_ref=None
    )
    witness = SecPublicFilingObservation(
        cik, accession, _RECEIPT, "fixture:index", sec_filing_index_url(cik, accession), _Q.end
    )
    capture = _capture(raw, cik=int(cik))
    rows = _by_metric(
        _observe(capture, filing=filing, expected_cik=cik, publicly_observed_by=witness)
    )
    metric = rows["operating_cash_flow_continuing_operations"]
    assert (metric.basis, metric.current_period, metric.prior_period) == (
        "year_to_date",
        _YTD,
        _PRIOR_YTD,
    )
    for fact, index, value in (
        (metric.current, 0, 1_517_609_000),
        (metric.prior, 1, 998_162_000),
    ):
        assert isinstance(fact, SecIssuerUsdObservation)
        assert (fact.amount, fact.concept, fact.scope, fact.unit) == (
            Decimal(value),
            f"us-gaap:{_CONTINUING_CFO}",
            "filing_entity",
            "USD",
        )
        assert fact.filing == filing
        assert fact.publicly_observed_by == witness
        assert fact.companyfacts_receipt_id == capture.receipt_id
        assert fact.companyfacts_received_at == capture.received_at
        assert fact.companyfacts_body_sha256 == capture.body_sha256
        assert fact.fact_paths == (f"/facts/us-gaap/{_CONTINUING_CFO}/units/USD/{index}",)
    for metric_name in ("operating_cash_flow", "ppe_cash_paid"):
        row = rows[metric_name]
        assert row.current in ("unmapped_concept_or_unit", "no_fact_for_scope")
        assert row.prior in ("unmapped_concept_or_unit", "no_fact_for_scope")
    assert (
        _observe(
            capture,
            filing=filing,
            expected_cik=cik,
            publicly_observed_by=witness,
            cutoff=_RECEIPT - timedelta(microseconds=1),
        )
        == "not_yet_received"
    )


def test_cannot_fill_cash_with_other_filing_currency_or_quarter():
    raw = _sample()
    raw[_CFO] = [_fact(_Q, 77), _fact(_PRIOR_YTD, 11, accn=_OTHER)]
    raw[_PPE] = {"USD": [_fact(_PRIOR_YTD, 1)], "EUR": [_fact(_YTD, 14)]}
    rows = _by_metric(_observe(_capture(raw)))
    assert (
        rows["operating_cash_flow"].current
        == rows["operating_cash_flow"].prior
        == "no_fact_for_scope"
    )
    assert rows["ppe_cash_paid"].current == "no_fact_for_scope"
    assert isinstance(rows["ppe_cash_paid"].prior, SecIssuerUsdObservation)
    unmapped = _by_metric(_observe(_capture({_PPE: {"EUR": [_fact(_YTD, 4)]}})))
    assert unmapped["ppe_cash_paid"].current == "unmapped_concept_or_unit"


@pytest.mark.parametrize("bad", [False, 6])
def test_bad_or_conflicting_measure_does_not_hide_other_measure_or_period(bad):
    raw = _sample()
    raw[_PPE].append(_fact(_YTD, bad))
    raw[_CFO] = [_fact(_YTD, 0)]
    raw[_OTHER_REVENUE] = [_fact(_Q, 12)]
    rows = _by_metric(_observe(_capture(raw)))
    assert isinstance(rows["revenue"].current, SecRevenueAmbiguity)
    assert rows["revenue"].current.reason == "semantic_equivalence_unverified"
    assert rows["ppe_cash_paid"].current == "invalid_fact"
    assert isinstance(rows["ppe_cash_paid"].prior, SecIssuerUsdObservation)
    assert isinstance(rows["operating_cash_flow"].current, SecIssuerUsdObservation)
    assert rows["operating_cash_flow"].current.amount == 0


@pytest.mark.parametrize("bad_start", [None, "20250701", "2025-10-01"])
def test_malformed_prior_duration_does_not_hide_a_current_zero(bad_start):
    raw = _sample()
    raw[_INCOME] = [_fact(_Q, 0), _fact(_PRIOR_Q, None, start=bad_start)]
    row = _by_metric(_observe(_capture(raw)))["operating_income"]
    assert isinstance(row.current, SecIssuerUsdObservation)
    assert row.current.amount == Decimal(0)
    assert row.current.fact_paths == ("/facts/us-gaap/OperatingIncomeLoss/units/USD/0",)
    assert row.prior == "invalid_fact"


@pytest.mark.parametrize(
    ("kwargs", "reason"),
    [
        ({"current_quarter": _YTD}, "regular standalone"),
        ({"current_fiscal_start": date(2024, 1, 1)}, "regular Q1-Q3"),
        ({"prior_fiscal_start": date(2025, 4, 1)}, "selected reporting quarter"),
        ({"prior_fiscal_start": date(2024, 12, 21)}, "preceding fiscal year"),
        (
            {"current_fiscal_start": _Q.start, "prior_fiscal_start": _PRIOR_Q.start},
            "selected reporting quarter",
        ),
        ({"prior_quarter": _Q, "prior_fiscal_start": _YTD.start}, "preceding fiscal year"),
        (
            {
                "prior_quarter": SecReportedDuration(date(2024, 7, 1), date(2024, 9, 30)),
                "prior_fiscal_start": date(2024, 1, 1),
            },
            "preceding fiscal year",
        ),
    ],
)
def test_rejects_invalid_statement_pair(kwargs, reason):
    with pytest.raises(ValueError, match=reason):
        _observe(_capture(_sample()), **kwargs)


@pytest.mark.parametrize("days", [364, 371])
def test_52_and_53_week_comparison_columns_are_allowed(days):
    shift = timedelta(days=days)
    prior_quarter = SecReportedDuration(_Q.start - shift, _Q.end - shift)
    result = _observe(
        _capture(_sample()), prior_quarter=prior_quarter, prior_fiscal_start=_YTD.start - shift
    )
    assert isinstance(result, tuple)


def test_q1_can_share_dates_without_merging_statement_bases():
    current = SecReportedDuration(date(2026, 1, 1), date(2026, 3, 31))
    prior = SecReportedDuration(date(2025, 1, 1), date(2025, 3, 31))
    rows = _by_metric(
        _observe(
            _capture({_REVENUE: [_fact(current, 54)], _CFO: [_fact(current, 31)]}),
            reporting_quarter="Q1",
            current_quarter=current,
            prior_quarter=prior,
            current_fiscal_start=current.start,
            prior_fiscal_start=prior.start,
        )
    )
    assert isinstance(rows["revenue"].current, SecIssuerUsdObservation)
    assert isinstance(rows["operating_cash_flow"].current, SecIssuerUsdObservation)
    assert rows["revenue"].basis != rows["operating_cash_flow"].basis


def test_fresh_comparison_does_not_bypass_bound_receipt_or_issuer():
    source = _capture(_sample())
    assert _observe(source, cutoff=_RECEIPT - timedelta(seconds=1)) == "not_yet_received"
    with pytest.raises(ValueError, match="CompanyFacts CIK"):
        _observe(_capture(_sample(), cik=27))
    with pytest.raises(ValueError, match="SHA-256"):
        _observe(replace(source, body=source.body + b" "))


@pytest.mark.parametrize("case", ["reported", "primary", "prior_mismatch"])
def test_annual_statement_sales_use_the_same_paired_subtotals_as_quarters(case):
    # Jacobs FY 2026 10-K R5: 53 weeks versus 52. Keep the reported basis, not organic sales.
    cik, accession = "0000052988", "0001628280-26-075495"
    current = SecReportedDuration(date(2025, 9, 27), date(2026, 10, 2))
    prior = SecReportedDuration(date(2024, 9, 28), date(2025, 9, 26))
    accepted = datetime.fromisoformat("2026-11-23T21:13:24Z")
    cutoff = accepted + timedelta(days=1)
    filing = SecFilingWitness(cik, accession, "10-K", "filing", accepted, None, None, cutoff)
    index = SecPublicFilingObservation(
        cik, accession, cutoff, "index", sec_filing_index_url(cik, accession), current.end
    )
    inclusive = "RevenueFromContractWithCustomerIncludingAssessedTax"
    values = {
        inclusive: (15_776_851_000, 12_029_783_000),
        "CostOfGoodsAndServicesSold": (12_488_653_000, 9_044_849_000),
        "GrossProfit": (3_288_198_000, 2_984_934_000 + (case == "prior_mismatch")),
        _INCOME: (769_730_000, 863_634_000),
    }
    if case == "primary":
        values[_REVENUE] = (111, 99)
    facts = {
        key: [
            _fact(period, value, accn=accession, form="10-K", fp="FY")
            for period, value in zip((current, prior), pair, strict=True)
        ]
        for key, pair in values.items()
    }
    capture = replace(_capture(facts, cik=int(cik)), received_at=cutoff)
    selection = select_sec_fiscal_periods(
        capture, ((filing, index),), expected_cik=cik, cutoff=cutoff
    )
    assert selection is not None
    row = _by_metric(selection.periodic.observe(issuer_cik=cik, cutoff=cutoff))["revenue"]
    assert (row.basis, row.current_period, row.prior_period) == ("annual", current, prior)
    if case == "prior_mismatch":
        assert row.current == row.prior == "unmapped_concept_or_unit"
    else:
        expected = _REVENUE if case == "primary" else inclusive
        assert (row.current.amount, row.prior.amount) == values[expected]
        assert row.current.concept == row.prior.concept == f"us-gaap:{expected}"
        assert row.current.filing.accession == row.prior.filing.accession == accession


@pytest.mark.parametrize(
    ("tag", "edit"),
    [
        (None, None),
        (_REVENUE, "different_amount"),
        (_OTHER_REVENUE, "different_amount"),
        (_OTHER_REVENUE, "different_period"),
        (_OTHER_REVENUE, "missing_current"),
        ("CostOfGoodsAndServicesSold", "different_amount"),
        ("GrossProfit", "different_amount"),
        ("GrossProfit", "absent"),
        (_INCOME, "absent"),
    ],
)
def test_fss_double_tagged_sales_must_reconcile_in_both_columns(tag, edit):
    # FSS Q3 2026: both native tags and the income statement independently report
    # these amounts. Only the selected native tag's literal paths are cited.
    cik, accession = "0000277509", "0001628280-26-068175"
    accepted = datetime.fromisoformat("2026-10-29T19:19:52Z")
    cutoff = accepted + timedelta(days=1)
    filing = SecFilingWitness(cik, accession, "10-Q", "filing", accepted, None, None, cutoff)
    index = SecPublicFilingObservation(
        cik, accession, cutoff, "index", sec_filing_index_url(cik, accession), _Q.end
    )
    facts = {
        name: [_fact(_Q, current, accn=accession), _fact(_PRIOR_Q, prior, accn=accession)]
        for name, (current, prior) in {
            _REVENUE: (655_500_000, 555_000_000),
            _OTHER_REVENUE: (655_500_000, 555_000_000),
            "CostOfGoodsAndServicesSold": (466_300_000, 393_500_000),
            "GrossProfit": (189_200_000, 161_500_000),
            _INCOME: (111_400_000, 94_000_000),
        }.items()
    }
    if edit == "different_amount":
        facts[tag][1]["val"] += 1
    elif edit == "different_period":
        facts[tag][1]["start"] = "2025-01-01"
    elif edit == "missing_current":
        del facts[tag][0]
    elif edit == "absent":
        del facts[tag]
    capture = replace(_capture(facts, cik=int(cik)), received_at=cutoff)
    row = _by_metric(
        _observe(
            capture, filing=filing, expected_cik=cik, cutoff=cutoff, publicly_observed_by=index
        )
    )["revenue"]
    if edit:
        assert any(isinstance(column, SecRevenueAmbiguity) for column in (row.current, row.prior))
    else:
        assert (row.current.amount, row.prior.amount) == (655_500_000, 555_000_000)
        for i, column in enumerate((row.current, row.prior)):
            assert column.concept == "us-gaap:Revenues"
            assert column.fact_paths == (f"/facts/us-gaap/Revenues/units/USD/{i}",)
            assert column.filing.accession == accession
        raw = observe_sec_revenue(
            capture,
            filing,
            expected_cik=cik,
            period_start=_Q.start,
            period_end=_Q.end,
            cutoff=cutoff,
            publicly_observed_by=index,
        )
        assert isinstance(raw, SecRevenueAmbiguity)
        assert [candidate.concept for candidate in raw.candidates] == [
            "us-gaap:Revenues",
            f"us-gaap:{_OTHER_REVENUE}",
        ]


@pytest.fixture
def payx_revenue_columns():
    # PAYX 2026-11-30 10-Q, SEC 0000723531-26-000013, p.1:
    # original entity-wide, USD inline facts; not a retained CompanyFacts response.
    # The receipt IDs below belong only to a minimal synthetic CompanyFacts fixture.
    cik, accession = "0000723531", "0000723531-26-000013"
    current = SecReportedDuration(date(2026, 9, 1), date(2026, 11, 30))
    prior = SecReportedDuration(date(2025, 9, 1), date(2025, 11, 30))
    ytd = SecReportedDuration(date(2026, 6, 1), current.end)
    prior_ytd = SecReportedDuration(date(2025, 6, 1), prior.end)
    accepted = datetime.fromisoformat("2026-12-22T21:02:23Z")
    cutoff = accepted + timedelta(days=1)
    filing = SecFilingWitness(
        cik, accession, "10-Q", "fixture:filing", accepted, None, None, cutoff
    )
    index = SecPublicFilingObservation(
        cik, accession, cutoff, "fixture:index", sec_filing_index_url(cik, accession), current.end
    )
    facts = {
        name: [
            _fact(period, value, accn=accession, fp="Q2")
            for period, value in zip((current, prior, ytd, prior_ytd), amounts, strict=True)
        ]
        for name, amounts in {
            _REVENUE: (1_626_000_000, 1_557_600_000, 3_256_500_000, 3_097_600_000),
            _OTHER_REVENUE: (1_576_100_000, 1_503_300_000, 3_156_800_000, 2_995_700_000),
            "InterestIncomeOperating": (49_900_000, 54_300_000, 99_700_000, 101_900_000),
            "CostsAndExpenses": (1_052_200_000, 985_700_000, 2_063_500_000, 1_983_800_000),
            _INCOME: (573_800_000, 571_900_000, 1_193_000_000, 1_113_800_000),
        }.items()
    }
    facts[_CFO] = [
        _fact(ytd, 795_100_000, accn=accession, fp="Q2"),
        _fact(prior_ytd, 1_163_300_000, accn=accession, fp="Q2"),
    ]

    def read():
        capture = replace(_capture(facts, cik=int(cik)), received_at=cutoff)
        return capture, _observe(
            capture,
            filing=filing,
            expected_cik=cik,
            cutoff=cutoff,
            reporting_quarter="Q2",
            current_quarter=current,
            prior_quarter=prior,
            current_fiscal_start=ytd.start,
            prior_fiscal_start=prior_ytd.start,
            publicly_observed_by=index,
        )

    return facts, filing, index, read


@pytest.mark.parametrize("operating_loss", [False, True])
def test_reported_payx_total_revenue_is_selected_not_constructed(
    payx_revenue_columns, operating_loss
):
    facts, filing, index, read = payx_revenue_columns
    if operating_loss:
        # A separate synthetic loss case, not PAYX's reported profit.
        facts["CostsAndExpenses"][0]["val"] = 1_636_000_000
        facts[_INCOME][0]["val"] = -10_000_000
    capture, observations = read()
    rows = _by_metric(observations)
    revenue = rows["revenue"]
    assert revenue.basis == "quarter"
    assert revenue.current_period == SecReportedDuration(date(2026, 9, 1), date(2026, 11, 30))
    assert revenue.prior_period == SecReportedDuration(date(2025, 9, 1), date(2025, 11, 30))
    for i, (observed, expected) in enumerate(
        zip((revenue.current, revenue.prior), (1_626_000_000, 1_557_600_000), strict=True)
    ):
        assert isinstance(observed, SecIssuerUsdObservation)
        assert (observed.amount, observed.concept, observed.unit, observed.scope) == (
            expected,
            "us-gaap:Revenues",
            "USD",
            "filing_entity",
        )
        assert observed.fact_paths == (f"/facts/us-gaap/Revenues/units/USD/{i}",)
        assert observed.filing == filing
        assert observed.publicly_observed_by == index
        assert observed.companyfacts_body_sha256 == capture.body_sha256
    assert sec_reported_change(revenue)[0] == 68_400_000
    assert rows["operating_cash_flow"].current.amount == 795_100_000
    assert rows["operating_income"].current.amount == facts[_INCOME][0]["val"]
    # A standalone amount query still keeps the two different native concepts.
    raw = observe_sec_revenue(
        capture,
        filing,
        expected_cik=filing.issuer_cik,
        period_start=revenue.current_period.start,
        period_end=revenue.current_period.end,
        cutoff=capture.received_at,
        publicly_observed_by=index,
    )
    assert isinstance(raw, SecRevenueAmbiguity)
    assert raw.reason == "conflicting_amounts"


@pytest.mark.parametrize(
    "case",
    [
        "missing_prior_interest",
        "wrong_interest_accession",
        "wrong_interest_duration",
        "wrong_interest_currency",
        "wrong_interest_form",
        "conflicting_interest",
        "negative_interest",
        "zero_interest",
        "wrong_revenue_identity",
        "missing_cost",
        "negative_cost",
        "wrong_operating_identity",
        "invalid_cost",
        "gross_profit_present",
        "different_tax_basis",
        "missing_current_contract",
        "equal_prior_revenue",
    ],
)
def test_operating_interest_revenue_never_chooses_a_partial_or_conflicting_pair(
    payx_revenue_columns, case
):
    facts, _, _, read = payx_revenue_columns
    interest = facts["InterestIncomeOperating"]
    expense = facts["CostsAndExpenses"]
    if case == "missing_prior_interest":
        del interest[1]
    elif case == "wrong_interest_accession":
        interest[1]["accn"] = _OTHER
    elif case == "wrong_interest_duration":
        interest[1]["start"] = "2025-06-01"
        del interest[3]  # Wrong half-year duration may not replace the missing quarter.
    elif case == "wrong_interest_currency":
        facts["InterestIncomeOperating"] = {"USD": [interest[0]], "EUR": [interest[1]]}
    elif case == "wrong_interest_form":
        interest[1]["form"] = "10-K"
    elif case == "conflicting_interest":
        interest.append({**interest[1], "val": 1})
    elif case == "negative_interest":
        interest[0]["val"] = -1
        facts[_OTHER_REVENUE][0]["val"] = facts[_REVENUE][0]["val"] + 1
    elif case == "zero_interest":
        interest[0]["val"] = 0
    elif case == "wrong_revenue_identity":
        interest[1]["val"] += 1
    elif case == "missing_cost":
        del expense[0]
    elif case == "negative_cost":
        expense[0]["val"] = -1
        facts[_INCOME][0]["val"] = facts[_REVENUE][0]["val"] + 1
    elif case == "wrong_operating_identity":
        facts[_INCOME][1]["val"] += 1
    elif case == "invalid_cost":
        expense[0]["val"] = False
    elif case == "gross_profit_present":
        facts["GrossProfit"] = [{**expense[0], "val": 1}]
    elif case == "different_tax_basis":
        facts["RevenueFromContractWithCustomerIncludingAssessedTax"] = [
            {**facts[_OTHER_REVENUE][1], "val": facts[_OTHER_REVENUE][1]["val"] + 1}
        ]
    elif case == "missing_current_contract":
        del facts[_OTHER_REVENUE][0]
    elif case == "equal_prior_revenue":
        facts[_OTHER_REVENUE][1]["val"] = facts[_REVENUE][1]["val"]
    _, rows = read()
    revenue = _by_metric(rows)["revenue"]
    assert any(
        isinstance(column, SecRevenueAmbiguity) for column in (revenue.current, revenue.prior)
    )
    assert sec_reported_change(revenue)[0] is None


def test_operating_interest_proof_restores_profit_growth_not_recovery(payx_revenue_columns):
    facts, filing, _, read = payx_revenue_columns
    _, resolved = read()
    # Only the income-statement values are source-derived. The independent positive
    # annual operand below is a test fixture for the discovery route, not a PAYX valuation.
    close = datetime.fromisoformat("2026-12-24T18:00:00Z")
    period_end = date(2026, 11, 30)
    equity = USQuarterEndEquity(
        filing.issuer_cik, filing.accession, period_end, Decimal(3_650_800_000)
    )
    annual = USTTMOperatingIncome(
        filing.issuer_cik, SecReportedDuration(date(2025, 12, 1), period_end), Decimal(1)
    )

    def discovery(rows):
        return evaluate_us_financial_discovery(
            "PAYX",
            issuer=SecIssuerFinancialObservations(
                filing.issuer_cik, ("PAYX",), period_end, filing.accession, rows
            ),
            common_stock=True,
            operating_margin_applicable=True,
            equity=equity,
            annual=annual,
            capitalization=None,
            price_ready=False,
            price_close_at=close,
        )

    result = discovery(resolved)
    assert result.growth.state == "research_candidate"
    assert result.growth.matched_paths == ("profit_growth",)
    assert result.operating_recovery is None
    del facts["InterestIncomeOperating"]
    _, unresolved = read()
    old = discovery(unresolved)
    assert old.growth.state == "input_unresolved"
    assert not old.growth.matched_paths
    assert old.operating_recovery is None


def test_operating_interest_revenue_also_uses_only_reported_complete_annual_columns():
    # A synthetic annual presentation, not inferred from PAYX's interim amounts.
    current = SecReportedDuration(date(2025, 1, 1), date(2025, 12, 31))
    prior = SecReportedDuration(date(2024, 1, 1), date(2024, 12, 31))
    accepted = datetime.fromisoformat("2026-02-01T21:00:00Z")
    cutoff = accepted + timedelta(days=1)
    filing = replace(
        _FILING,
        form="10-K",
        accepted_at=accepted,
        published_at=None,
        publication_ref=None,
        received_at=cutoff,
    )
    index = SecPublicFilingObservation(
        _CIK,
        _ACCESSION,
        cutoff,
        "fixture:annual-index",
        sec_filing_index_url(_CIK, _ACCESSION),
        current.end,
    )
    raw = {
        tag: [
            _fact(period, amount, form="10-K", fp="FY")
            for period, amount in zip((current, prior), amounts, strict=True)
        ]
        for tag, amounts in {
            _REVENUE: (400, 350),
            _OTHER_REVENUE: (390, 330),
            "InterestIncomeOperating": (10, 20),
            "CostsAndExpenses": (390, 355),
            _INCOME: (10, -5),
        }.items()
    }
    capture = replace(_capture(raw), received_at=cutoff)
    rows = _by_metric(
        observe_sec_annual_comparatives(
            capture,
            filing,
            expected_cik=_CIK,
            current_year=current,
            prior_year=prior,
            cutoff=cutoff,
            publicly_observed_by=index,
        )
    )
    assert rows["revenue"].basis == "annual"
    assert (rows["revenue"].current.amount, rows["revenue"].prior.amount) == (400, 350)
    assert rows["revenue"].current.fact_paths == ("/facts/us-gaap/Revenues/units/USD/0",)
    assert rows["operating_income"].prior.amount == -5


@pytest.fixture
def sunb_revenue_columns():
    # SUNB 2026-10-31 10-Q, SEC 0001628280-26-077924, income statement
    # and Note 4. Entity-wide iXBRL c-23/c-24 and c-1/c-25, USD scale 6.
    # These are original filing values reconstructed into a minimal CompanyFacts
    # fixture, not a retained SEC CompanyFacts capture or a new model deployment.
    cik, accession = "0002083785", "0001628280-26-077924"
    current = SecReportedDuration(date(2026, 8, 1), date(2026, 10, 31))
    prior = SecReportedDuration(date(2025, 8, 1), date(2025, 10, 31))
    ytd = SecReportedDuration(date(2026, 5, 1), current.end)
    prior_ytd = SecReportedDuration(date(2025, 5, 1), prior.end)
    accepted = datetime.fromisoformat("2026-12-08T21:07:02Z")
    cutoff = accepted + timedelta(days=1)
    filing = SecFilingWitness(
        cik, accession, "10-Q", "fixture:filing", accepted, None, None, cutoff
    )
    index = SecPublicFilingObservation(
        cik, accession, cutoff, "fixture:index", sec_filing_index_url(cik, accession), current.end
    )
    facts = {
        name: [
            _fact(period, value * 1_000_000, accn=accession, fp="Q2")
            for period, value in zip((current, prior, ytd, prior_ytd), amounts, strict=True)
        ]
        for name, amounts in {
            _REVENUE: (3341, 2962, 6456, 5763),
            _OTHER_REVENUE: (754, 637, 1455, 1248),
            "OperatingLeaseLeaseIncome": (2587, 2325, 5001, 4515),
            "CostOfRevenue": (1919, 1757, 3785, 3435),
            "GrossProfit": (1422, 1205, 2671, 2328),
            _INCOME: (788, 683, 1479, 1279),
        }.items()
    }
    facts[_CFO] = [
        _fact(ytd, 1_896_000_000, accn=accession, fp="Q2"),
        _fact(prior_ytd, 1_865_000_000, accn=accession, fp="Q2"),
    ]
    facts["StockholdersEquity"] = [
        {"accn": accession, "form": "10-Q", "end": current.end.isoformat(), "val": 7_833_000_000}
    ]

    def packet():
        capture = replace(_capture(facts, cik=int(cik)), received_at=cutoff)
        return SecFiscalQuarterInput(
            capture, filing, "Q2", current, prior, ytd.start, prior_ytd.start, index
        )

    return facts, packet, cutoff


def _sunb_discovery(packet, cutoff):
    rows = packet.observe(issuer_cik=packet.filing.issuer_cik, cutoff=cutoff)
    operands, margin = observe_sec_quarter_inputs(
        packet,
        None,
        expected_cik=packet.filing.issuer_cik,
        cutoff=cutoff,
        operating_margin_applicable=None,
    )
    eq = operands.equity
    assert isinstance(eq, SecParentEquity)
    # TTM operand is the held 12/24 fixed model's reported derived amount, not
    # reconstructed by the synthetic current-filing capture.
    annual = USTTMOperatingIncome(
        packet.filing.issuer_cik,
        SecReportedDuration(date(2025, 11, 1), packet.report_end),
        Decimal(2_381_000_000),
    )
    result = evaluate_us_financial_discovery(
        "SUNB",
        issuer=SecIssuerFinancialObservations(
            packet.filing.issuer_cik,
            ("SUNB",),
            packet.report_end,
            packet.filing.accession,
            rows,
        ),
        common_stock=True,
        operating_margin_applicable=margin,
        equity=USQuarterEndEquity(eq.issuer_cik, eq.accession, eq.period_end, eq.amount_usd),
        annual=annual,
        capitalization=None,
        price_ready=False,
        price_close_at=datetime.fromisoformat("2026-12-24T18:00:00Z"),
    )
    return rows, margin, result


def test_reported_sunb_total_revenue_requires_lease_and_gross_profit_evidence(sunb_revenue_columns):
    facts, packet, cutoff = sunb_revenue_columns
    q = packet()
    rows, margin, result = _sunb_discovery(q, cutoff)
    by_metric = _by_metric(rows)
    revenue = by_metric["revenue"]
    for i, (observed, expected) in enumerate(
        zip((revenue.current, revenue.prior), (3_341_000_000, 2_962_000_000), strict=True)
    ):
        assert isinstance(observed, SecIssuerUsdObservation)
        assert (observed.amount, observed.concept, observed.unit, observed.scope) == (
            expected,
            "us-gaap:Revenues",
            "USD",
            "filing_entity",
        )
        assert observed.fact_paths == (f"/facts/us-gaap/Revenues/units/USD/{i}",)
        assert observed.filing == q.filing
        assert observed.publicly_observed_by == q.publicly_observed_by
        assert observed.companyfacts_body_sha256 == q.capture.body_sha256
    assert sec_reported_change(revenue)[0] == 379_000_000
    assert by_metric["operating_income"].current.amount == 788_000_000
    assert by_metric["operating_cash_flow"].current.amount == 1_896_000_000
    assert margin is True
    assert result.growth.state == "research_candidate"
    assert result.growth.matched_paths == ("profit_growth", "operating_recovery")
    assert result.operating_recovery is None

    # The same capture still has two different tags when no comparative proof is requested.
    raw = observe_sec_revenue(
        q.capture,
        q.filing,
        expected_cik=q.filing.issuer_cik,
        period_start=q.current_quarter.start,
        period_end=q.current_quarter.end,
        cutoff=cutoff,
        publicly_observed_by=q.publicly_observed_by,
    )
    assert isinstance(raw, SecRevenueAmbiguity)
    assert raw.reason == "conflicting_amounts"
    for known in (True, False):
        _, applicable = observe_sec_quarter_inputs(
            q,
            None,
            expected_cik=q.filing.issuer_cik,
            cutoff=cutoff,
            operating_margin_applicable=known,
        )
        assert applicable is known

    del facts["OperatingLeaseLeaseIncome"]
    _, unresolved_margin, unresolved = _sunb_discovery(packet(), cutoff)
    assert unresolved_margin is None
    assert unresolved.growth.state == "input_unresolved"
    assert not unresolved.growth.matched_paths


@pytest.mark.parametrize(
    "case",
    [
        "missing_current_lease",
        "missing_prior_lease",
        "wrong_lease_accession",
        "wrong_lease_duration",
        "wrong_lease_currency",
        "wrong_lease_form",
        "conflicting_lease",
        "wrong_lease_identity",
        "negative_lease",
        "zero_lease",
        "lease_subtotal_other_concept",
        "zero_contract",
        "negative_contract",
        "missing_prior_contract",
        "equal_prior_revenue",
        "conflicting_total",
        "wrong_gross",
        "missing_gross",
        "missing_operating",
        "missing_cost",
        "negative_cost",
        "different_second_cost",
        "different_tax_basis",
    ],
)
def test_lease_revenue_proof_rejects_incomplete_or_conflicting_columns(sunb_revenue_columns, case):
    facts, packet, cutoff = sunb_revenue_columns
    lease = facts["OperatingLeaseLeaseIncome"]
    cost = facts["CostOfRevenue"]
    if case == "missing_current_lease":
        del lease[0]
    elif case == "missing_prior_lease":
        del lease[1]
    elif case == "wrong_lease_accession":
        lease[1]["accn"] = _OTHER
    elif case == "wrong_lease_duration":
        lease[1]["start"] = "2025-05-01"
        del lease[3]
    elif case == "wrong_lease_currency":
        facts["OperatingLeaseLeaseIncome"] = {"USD": [lease[0]], "EUR": [lease[1]]}
    elif case == "wrong_lease_form":
        lease[1]["form"] = "10-K"
    elif case == "conflicting_lease":
        lease.append({**lease[0], "val": 1})
    elif case == "wrong_lease_identity":
        lease[1]["val"] += 1
    elif case == "negative_lease":
        lease[0]["val"] = -1
        facts[_OTHER_REVENUE][0]["val"] = facts[_REVENUE][0]["val"] + 1
    elif case == "zero_lease":
        lease[1]["val"] = 0
    elif case == "lease_subtotal_other_concept":
        facts["LeaseIncome"] = facts.pop("OperatingLeaseLeaseIncome")
    elif case == "zero_contract":
        facts[_OTHER_REVENUE][0]["val"] = 0
        lease[0]["val"] = facts[_REVENUE][0]["val"]
    elif case == "negative_contract":
        facts[_OTHER_REVENUE][0]["val"] = -1
        lease[0]["val"] = facts[_REVENUE][0]["val"] + 1
    elif case == "missing_prior_contract":
        del facts[_OTHER_REVENUE][1]
    elif case == "equal_prior_revenue":
        facts[_OTHER_REVENUE][1]["val"] = facts[_REVENUE][1]["val"]
    elif case == "conflicting_total":
        facts[_REVENUE].append({**facts[_REVENUE][0], "val": 1})
    elif case == "wrong_gross":
        facts["GrossProfit"][1]["val"] += 1
    elif case == "missing_gross":
        del facts["GrossProfit"][1]
    elif case == "missing_operating":
        del facts[_INCOME][0]
    elif case == "missing_cost":
        del cost[0]
    elif case == "negative_cost":
        cost[0]["val"] = -1
        facts["GrossProfit"][0]["val"] = facts[_REVENUE][0]["val"] + 1
    elif case == "different_second_cost":
        facts["CostOfGoodsAndServicesSold"] = [dict(row) for row in cost]
        facts["CostOfGoodsAndServicesSold"][1]["val"] += 1
    elif case == "different_tax_basis":
        facts["RevenueFromContractWithCustomerIncludingAssessedTax"] = [
            {**facts[_OTHER_REVENUE][1], "val": facts[_OTHER_REVENUE][1]["val"] + 1}
        ]
    rows, margin, result = _sunb_discovery(packet(), cutoff)
    revenue = _by_metric(rows)["revenue"]
    assert not isinstance(revenue.current, SecIssuerUsdObservation) or not isinstance(
        revenue.prior, SecIssuerUsdObservation
    )
    assert sec_reported_change(revenue)[0] is None
    assert margin is None
    assert result.growth.state == "input_unresolved"
    assert not result.growth.matched_paths


def test_generic_investment_cash_flows_are_not_short_term_or_business_acquisition_aliases():
    raw = _sample()
    baseline = _by_metric(_observe(_capture(raw)))
    for tag in (
        "PaymentsToAcquireShortTermInvestments",
        "ProceedsFromMaturitiesPrepaymentsAndCallsOfShortTermInvestments",
        "ProceedsFromSaleOfShortTermInvestments",
    ):
        raw[tag] = [_fact(_YTD, 9), _fact(_PRIOR_YTD, 8)]
    assert set(_by_metric(_observe(_capture(raw)))) == set(baseline)
    acquisition_tag = "PaymentsToAcquireBusinessesNetOfCashAcquired"
    acquisition_metric = "business_acquisition_cash_paid_net_of_cash_acquired"
    raw[acquisition_tag] = [_fact(_YTD, 0), _fact(_PRIOR_YTD, 34_931_000)]
    acquisition_only = _by_metric(_observe(_capture(raw)))
    acquisition = acquisition_only.pop(acquisition_metric)
    assert (acquisition.current.amount, acquisition.prior.amount) == (0, 34_931_000)
    assert acquisition.current.concept == acquisition.prior.concept == "us-gaap:" + acquisition_tag
    assert set(acquisition_only) == set(baseline)
    raw[_INVESTMENT_PURCHASE] = [_fact(_YTD, 185_117_000), _fact(_PRIOR_YTD, 17_905_000)]
    raw[_INVESTMENT_PROCEEDS] = [_fact(_YTD, 110_714_000), _fact(_PRIOR_YTD, 59_115_000)]
    rows = _by_metric(_observe(_capture(raw)))
    purchase = rows.pop("investment_purchase_cash_paid")
    proceeds = rows.pop("investment_sale_maturity_collection_cash_received")
    assert (purchase.current.amount, purchase.prior.amount) == (185_117_000, 17_905_000)
    assert (proceeds.current.amount, proceeds.prior.amount) == (110_714_000, 59_115_000)
    acquisition = rows.pop(acquisition_metric)
    assert (acquisition.current.amount, acquisition.prior.amount) == (0, 34_931_000)
    assert acquisition.current.concept == acquisition.prior.concept == "us-gaap:" + acquisition_tag
    assert set(rows) == set(baseline)
    for metric in ("operating_cash_flow", "ppe_cash_paid"):
        assert rows[metric].current.amount == baseline[metric].current.amount
        assert rows[metric].prior.amount == baseline[metric].prior.amount


def test_equity_financing_cash_keeps_each_literal_and_excludes_other_share_proceeds():
    raw = _sample()
    baseline = _by_metric(_observe(_capture(raw)))
    for tag in (
        "ProceedsFromIssuanceOfPreferredStock",
        "ProceedsFromStockPlans",
        "ProceedsFromStockOptionsExercised",
        "ProceedsFromIssuanceOfSharesUnderIncentiveAndShareBasedCompensationPlansIncludingStockOptions",
    ):
        raw[tag] = [_fact(_YTD, 20), _fact(_PRIOR_YTD, 10)]
    assert set(_by_metric(_observe(_capture(raw)))) == set(baseline)
    raw[_COMMON_ISSUANCE] = [_fact(_YTD, 120), _fact(_PRIOR_YTD, 0)]
    raw[_EQUITY_ISSUANCE_OR_SALE] = [_fact(_YTD, 160), _fact(_PRIOR_YTD, 50)]
    rows = _by_metric(_observe(_capture(raw)))
    common = rows.pop("common_stock_issuance_cash_received")
    equity = rows.pop("equity_issuance_or_sale_cash_received")
    assert (common.current.amount, common.prior.amount) == (120, 0)
    assert (equity.current.amount, equity.prior.amount) == (160, 50)
    assert set(rows) == set(baseline)
    for metric in ("operating_cash_flow", "ppe_cash_paid"):
        assert rows[metric].current.amount == baseline[metric].current.amount
        assert rows[metric].prior.amount == baseline[metric].prior.amount
