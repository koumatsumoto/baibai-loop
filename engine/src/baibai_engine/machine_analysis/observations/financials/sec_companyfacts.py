"""Read issuer financial observations from one pinned filing and CompanyFacts receipt."""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, Inexact, localcontext
from typing import Literal

from baibai_engine.primitives.numbers import finite_decimal
from baibai_engine.primitives.sec_companyfacts import SecCompanyFactsCapture

_ACCESSION = re.compile(r"[0-9]{10}-[0-9]{2}-[0-9]{6}")

type SecRevenueConcept = Literal[
    "us-gaap:Revenues",
    "us-gaap:RevenueFromContractWithCustomerExcludingAssessedTax",
    "us-gaap:RevenueFromContractWithCustomerIncludingAssessedTax",
]
_TAX_INCLUSIVE_REVENUE: SecRevenueConcept = (
    "us-gaap:RevenueFromContractWithCustomerIncludingAssessedTax"
)
# Enumeration is for evidence, not preference or a net-sales definition.
_REVENUE_CONCEPTS: tuple[SecRevenueConcept, ...] = (
    "us-gaap:Revenues",
    "us-gaap:RevenueFromContractWithCustomerExcludingAssessedTax",
)


@dataclass(frozen=True, slots=True)
class SecFilingWitness:
    """Independently pinned filing reference and exact publication witness, if known."""

    issuer_cik: str
    accession: str
    form: Literal["10-Q", "10-Q/A", "10-K"]
    receipt_id: str
    accepted_at: datetime
    published_at: datetime | None
    publication_ref: str | None
    received_at: datetime


@dataclass(frozen=True, slots=True)
class SecPublicFilingObservation:
    """An independently pinned original SEC filing-index receipt, not a release time."""

    issuer_cik: str
    accession: str
    observed_at: datetime
    receipt_id: str
    index_url: str
    report_end: date


@dataclass(frozen=True, slots=True)
class SecIssuerUsdObservation:
    """A native entity-wide USD amount for one exact reported duration."""

    amount: Decimal
    period_start: date
    period_end: date
    filing: SecFilingWitness
    companyfacts_receipt_id: str
    companyfacts_received_at: datetime
    companyfacts_body_sha256: str
    fact_paths: tuple[str, ...]
    concept: SecReportedConcept
    unit: Literal["USD"] = "USD"
    scope: Literal["filing_entity"] = "filing_entity"
    publicly_observed_by: SecPublicFilingObservation | None = None


@dataclass(frozen=True, slots=True)
class SecReportedCommonShares:
    """A filing's dated share count, not a current or class-specific capitalization."""

    shares: int
    measurement_date: date
    filing: SecFilingWitness
    companyfacts_receipt_id: str
    companyfacts_received_at: datetime
    companyfacts_body_sha256: str
    fact_paths: tuple[str, ...]
    publicly_observed_by: SecPublicFilingObservation
    concept: Literal["dei:EntityCommonStockSharesOutstanding"] = (
        "dei:EntityCommonStockSharesOutstanding"
    )
    unit: Literal["shares"] = "shares"


type SecBalanceConcept = Literal[
    "us-gaap:CashAndCashEquivalentsAtCarryingValue",
    "us-gaap:LongTermDebtCurrent",
    "us-gaap:LongTermDebtNoncurrent",
    "us-gaap:FinanceLeaseLiabilityCurrent",
    "us-gaap:FinanceLeaseLiabilityNoncurrent",
    "us-gaap:OperatingLeaseLiabilityCurrent",
    "us-gaap:OperatingLeaseLiabilityNoncurrent",
    "us-gaap:DebtCurrent",
    "us-gaap:CommercialPaper",
    "us-gaap:RedeemableNoncontrollingInterestEquityCarryingAmount",
    "us-gaap:MinorityInterest",
    "us-gaap:LongTermDebt",
    "us-gaap:LongTermDebtAndCapitalLeaseObligations",
    "us-gaap:LongTermDebtAndCapitalLeaseObligationsCurrent",
    "us-gaap:LongTermDebtAndCapitalLeaseObligationsIncludingCurrentMaturities",
    "us-gaap:CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents",
    "us-gaap:RestrictedCashAndCashEquivalents",
    "us-gaap:RestrictedCashAndCashEquivalentsAtCarryingValue",
    "us-gaap:RestrictedCashCurrent",
    "us-gaap:RestrictedCashNoncurrent",
    "us-gaap:AvailableForSaleSecuritiesDebtSecuritiesCurrent",
    "us-gaap:LongTermNotesPayable",
]
_BALANCE_CONCEPTS: tuple[SecBalanceConcept, ...] = (
    "us-gaap:CashAndCashEquivalentsAtCarryingValue",
    "us-gaap:LongTermDebtCurrent",
    "us-gaap:LongTermDebtNoncurrent",
    "us-gaap:FinanceLeaseLiabilityCurrent",
    "us-gaap:FinanceLeaseLiabilityNoncurrent",
    "us-gaap:OperatingLeaseLiabilityCurrent",
    "us-gaap:OperatingLeaseLiabilityNoncurrent",
    "us-gaap:DebtCurrent",
    "us-gaap:CommercialPaper",
    "us-gaap:RedeemableNoncontrollingInterestEquityCarryingAmount",
    "us-gaap:MinorityInterest",
    "us-gaap:LongTermDebt",
    "us-gaap:LongTermDebtAndCapitalLeaseObligations",
    "us-gaap:LongTermDebtAndCapitalLeaseObligationsCurrent",
    "us-gaap:LongTermDebtAndCapitalLeaseObligationsIncludingCurrentMaturities",
    "us-gaap:CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents",
    "us-gaap:RestrictedCashAndCashEquivalents",
    "us-gaap:RestrictedCashAndCashEquivalentsAtCarryingValue",
    "us-gaap:RestrictedCashCurrent",
    "us-gaap:RestrictedCashNoncurrent",
    "us-gaap:AvailableForSaleSecuritiesDebtSecuritiesCurrent",
    "us-gaap:LongTermNotesPayable",
)


@dataclass(frozen=True, slots=True)
class SecReportedBalanceAmount:
    """One directly reported USD instant amount; no alias or inferred total."""

    concept: SecBalanceConcept
    amount: Decimal
    fact_paths: tuple[str, ...]

    @property
    def amount_is_valid(self) -> bool:
        # Ordinary noncontrolling equity can have a deficit; other carrying
        # amounts retain their nonnegative reporting constraint.
        return self.amount.is_finite() and (
            self.concept == "us-gaap:MinorityInterest" or self.amount >= 0
        )


@dataclass(frozen=True, slots=True)
class SecReportedBalanceFacts:
    """Separate confirmed amounts at one selected filing's report end, not net cash."""

    measurement_date: date
    filing: SecFilingWitness
    companyfacts_receipt_id: str
    companyfacts_received_at: datetime
    companyfacts_body_sha256: str
    publicly_observed_by: SecPublicFilingObservation
    facts: tuple[SecReportedBalanceAmount, ...]
    unit: Literal["USD"] = "USD"
    scope: Literal["filing_entity"] = "filing_entity"


type SecParentEquityComponent = Literal[
    "us-gaap:PreferredStockValue",
    "us-gaap:CommonStockValue",
    "us-gaap:AccumulatedOtherComprehensiveIncomeLossNetOfTax",
    "us-gaap:RetainedEarningsAccumulatedDeficit",
]
SEC_PARENT_EQUITY_COMPONENTS: tuple[SecParentEquityComponent, ...] = (
    "us-gaap:PreferredStockValue",
    "us-gaap:CommonStockValue",
    "us-gaap:AccumulatedOtherComprehensiveIncomeLossNetOfTax",
    "us-gaap:RetainedEarningsAccumulatedDeficit",
)


@dataclass(frozen=True, slots=True)
class SecParentEquityScope:
    """The complete parent-only equity section is visible in the same primary."""

    issuer_cik: str
    accession: str
    period_end: date


@dataclass(frozen=True, slots=True)
class SecRevenueAmbiguity:
    """Both native concepts match. Preserve evidence without choosing a sales measure."""

    candidates: tuple[SecIssuerUsdObservation, ...]

    @property
    def reason(self) -> Literal["conflicting_amounts", "semantic_equivalence_unverified"]:
        if len({candidate.amount for candidate in self.candidates}) > 1:
            return "conflicting_amounts"
        return "semantic_equivalence_unverified"


type _UnavailableReceipt = Literal[
    "not_yet_received",
    "publication_unverified",
    "filing_period_mismatch",
    "filing_period_unverified",
]
_ABSENT_FACT = ("no_fact_for_scope", "unmapped_concept_or_unit")
type _MissingAmount = Literal["unmapped_concept_or_unit", "no_fact_for_scope"]
type SecUsdResult = (
    SecIssuerUsdObservation | SecRevenueAmbiguity | _UnavailableReceipt | _MissingAmount
)

type _ColumnAmount = SecUsdResult | Literal["invalid_fact"]

type SecReportedConcept = (
    SecRevenueConcept
    | Literal[
        "us-gaap:OperatingIncomeLoss",
        "us-gaap:NetCashProvidedByUsedInOperatingActivities",
        "us-gaap:NetCashProvidedByUsedInOperatingActivitiesContinuingOperations",
        "us-gaap:PaymentsToAcquirePropertyPlantAndEquipment",
        "us-gaap:PaymentsToAcquireProductiveAssets",
        "us-gaap:PaymentsToAcquireOtherProductiveAssets",
        "us-gaap:PaymentsToDevelopSoftware",
        "us-gaap:PaymentsForSoftware",
        "us-gaap:PaymentsToAcquireEquipmentOnLease",
        "us-gaap:ShareBasedCompensation",
        "us-gaap:FinanceLeasePrincipalPayments",
        "us-gaap:PaymentsOfDividendsMinorityInterest",
        "us-gaap:PaymentsOfDividendsPreferredStockAndPreferenceStock",
        "us-gaap:PaymentsForRepurchaseOfCommonStock",
        "us-gaap:PaymentsOfDividendsCommonStock",
        "us-gaap:RepaymentsOfLongTermDebt",
        "us-gaap:ProceedsFromIssuanceOfLongTermDebt",
        "us-gaap:IncomeTaxesPaidNet",
        "us-gaap:InterestPaidNet",
        "us-gaap:PaymentsToAcquireInvestments",
        "us-gaap:ProceedsFromSaleMaturityAndCollectionsOfInvestments",
        "us-gaap:ProceedsFromIssuanceOfCommonStock",
        "us-gaap:ProceedsFromIssuanceOrSaleOfEquity",
        "us-gaap:IncreaseDecreaseInAccountsReceivable",
        "us-gaap:IncreaseDecreaseInInventories",
        "us-gaap:IncreaseDecreaseInAccountsPayableTrade",
        "us-gaap:IncreaseDecreaseInAccruedLiabilities",
        "us-gaap:PaymentsToAcquireBusinessesNetOfCashAcquired",
    ]
)


@dataclass(frozen=True, slots=True)
class SecReportedDuration:
    """Exact dates taken from a column of the pinned financial statements."""

    start: date
    end: date

    def __post_init__(self) -> None:
        if type(self.start) is not date or type(self.end) is not date or self.start > self.end:
            raise ValueError("invalid requested SEC reporting duration")

    @property
    def is_twelve_week_quarter(self) -> bool:
        return (self.end - self.start).days == 83

    @property
    def fits_regular_quarter(self) -> bool:
        return self.is_twelve_week_quarter or 89 <= (self.end - self.start).days + 1 <= 98

    @property
    def fits_regular_fiscal_year(self) -> bool:
        return (self.end - self.start).days + 1 in {364, 365, 366, 371}


type _Metric = Literal[
    "revenue",
    "operating_income",
    "operating_cash_flow",
    "operating_cash_flow_continuing_operations",
    "ppe_cash_paid",
    "productive_assets_cash_paid",
    "other_productive_assets_cash_paid",
    "software_development_cash_paid",
    "software_cash_paid",
    "lease_equipment_acquisition_cash_paid",
    "share_based_compensation_non_cash",
    "finance_lease_principal_paid",
    "noncontrolling_dividends_cash_paid",
    "preferred_dividends_cash_paid",
    "common_stock_repurchases_cash_paid",
    "common_stock_dividends_cash_paid",
    "long_term_debt_repayments_cash_paid",
    "long_term_debt_issuance_cash_received",
    "income_taxes_paid_net",
    "interest_paid_excluding_capitalized",
    "investment_purchase_cash_paid",
    "investment_sale_maturity_collection_cash_received",
    "common_stock_issuance_cash_received",
    "equity_issuance_or_sale_cash_received",
    "accounts_receivable_increase_decrease",
    "inventories_increase_decrease",
    "trade_accounts_payable_increase_decrease",
    "accrued_liabilities_increase_decrease",
    "business_acquisition_cash_paid_net_of_cash_acquired",
]
type _Basis = Literal["quarter", "year_to_date", "annual"]
type _Columns = tuple[_Basis, SecReportedDuration, SecReportedDuration | None]

# These exact cash-column pairs are in the persisted comparison order. Only
# total CFO and PPE are required; the separately reported rows are optional.
SEC_CASH_COMPARISON_CONCEPTS: tuple[tuple[_Metric, SecReportedConcept], ...] = (
    ("operating_cash_flow", "us-gaap:NetCashProvidedByUsedInOperatingActivities"),
    (
        "operating_cash_flow_continuing_operations",
        "us-gaap:NetCashProvidedByUsedInOperatingActivitiesContinuingOperations",
    ),
    ("ppe_cash_paid", "us-gaap:PaymentsToAcquirePropertyPlantAndEquipment"),
    ("productive_assets_cash_paid", "us-gaap:PaymentsToAcquireProductiveAssets"),
    ("other_productive_assets_cash_paid", "us-gaap:PaymentsToAcquireOtherProductiveAssets"),
    ("software_development_cash_paid", "us-gaap:PaymentsToDevelopSoftware"),
    ("software_cash_paid", "us-gaap:PaymentsForSoftware"),
    ("lease_equipment_acquisition_cash_paid", "us-gaap:PaymentsToAcquireEquipmentOnLease"),
    ("share_based_compensation_non_cash", "us-gaap:ShareBasedCompensation"),
    ("finance_lease_principal_paid", "us-gaap:FinanceLeasePrincipalPayments"),
    ("noncontrolling_dividends_cash_paid", "us-gaap:PaymentsOfDividendsMinorityInterest"),
    (
        "preferred_dividends_cash_paid",
        "us-gaap:PaymentsOfDividendsPreferredStockAndPreferenceStock",
    ),
    ("common_stock_repurchases_cash_paid", "us-gaap:PaymentsForRepurchaseOfCommonStock"),
    ("common_stock_dividends_cash_paid", "us-gaap:PaymentsOfDividendsCommonStock"),
    ("long_term_debt_repayments_cash_paid", "us-gaap:RepaymentsOfLongTermDebt"),
    ("long_term_debt_issuance_cash_received", "us-gaap:ProceedsFromIssuanceOfLongTermDebt"),
    ("income_taxes_paid_net", "us-gaap:IncomeTaxesPaidNet"),
    ("interest_paid_excluding_capitalized", "us-gaap:InterestPaidNet"),
    ("investment_purchase_cash_paid", "us-gaap:PaymentsToAcquireInvestments"),
    (
        "investment_sale_maturity_collection_cash_received",
        "us-gaap:ProceedsFromSaleMaturityAndCollectionsOfInvestments",
    ),
    ("common_stock_issuance_cash_received", "us-gaap:ProceedsFromIssuanceOfCommonStock"),
    ("equity_issuance_or_sale_cash_received", "us-gaap:ProceedsFromIssuanceOrSaleOfEquity"),
    ("accounts_receivable_increase_decrease", "us-gaap:IncreaseDecreaseInAccountsReceivable"),
    ("inventories_increase_decrease", "us-gaap:IncreaseDecreaseInInventories"),
    ("trade_accounts_payable_increase_decrease", "us-gaap:IncreaseDecreaseInAccountsPayableTrade"),
    ("accrued_liabilities_increase_decrease", "us-gaap:IncreaseDecreaseInAccruedLiabilities"),
    (
        "business_acquisition_cash_paid_net_of_cash_acquired",
        "us-gaap:PaymentsToAcquireBusinessesNetOfCashAcquired",
    ),
)
SEC_SUPPLEMENTAL_CASH_CONCEPTS = tuple(
    (metric, concept)
    for metric, concept in SEC_CASH_COMPARISON_CONCEPTS
    if metric not in ("operating_cash_flow", "ppe_cash_paid")
)
_SUPPLEMENTAL_CASH_METRICS = frozenset(metric for metric, _ in SEC_SUPPLEMENTAL_CASH_CONCEPTS)
# Continuing-operations cash can be compared on its own reported basis. The
# remaining acquisition, financing, noncash and working-capital rows are raw research amounts.
SEC_RAW_ONLY_CASH_METRICS = frozenset(
    metric
    for metric, _ in SEC_CASH_COMPARISON_CONCEPTS
    if metric not in ("operating_cash_flow", "operating_cash_flow_continuing_operations")
)


@dataclass(frozen=True, slots=True)
class SecStatementComparison:
    metric: _Metric
    basis: _Basis
    current_period: SecReportedDuration
    prior_period: SecReportedDuration
    current: _ColumnAmount
    prior: _ColumnAmount


type SecComparativeResult = tuple[SecStatementComparison, ...] | _UnavailableReceipt


@dataclass(frozen=True, slots=True)
class _PinnedCompanyFacts:
    capture: SecCompanyFactsCapture
    filing: SecFilingWitness
    received_at: datetime
    accepted_at: datetime
    published_at: datetime | None
    publicly_observed_by: SecPublicFilingObservation | None
    gaap: dict[str, object]

    @property
    def known_public(self) -> bool:
        return self.published_at is not None or self.publicly_observed_by is not None


def observe_sec_revenue(
    capture: SecCompanyFactsCapture,
    filing: SecFilingWitness,
    *,
    expected_cik: str,
    period_start: date,
    period_end: date,
    cutoff: datetime,
    publicly_observed_by: SecPublicFilingObservation | None = None,
) -> SecUsdResult:
    """Interpret one fixed request; neither choose an amendment nor infer standalone periods.

    `published_at` means evidenced publication of the pinned accession, not just
    acceptance time or the time a later witness happened to find it.
    `publicly_observed_by` can attest availability only from its own original
    SEC index receipt onward. It does not become a publication timestamp.
    Absent scope is not an economic zero; internally contradictory evidence
    within one concept is an error.
    Different issuer-wide concepts are not interchangeable even at equal amounts.
    """
    issuer = _cik(expected_cik)
    period = SecReportedDuration(period_start, period_end)
    if filing.form == "10-K" and not period.fits_regular_fiscal_year:
        raise ValueError("SEC annual revenue requires a regular full fiscal year")
    source = _pin_companyfacts(
        capture,
        filing,
        issuer=issuer,
        cutoff=cutoff,
        publicly_observed_by=publicly_observed_by,
        current_period_end=period.end,
    )
    if isinstance(source, str):
        return source
    return _observe(source, period, _REVENUE_CONCEPTS)


def observe_sec_reported_common_shares(
    capture: SecCompanyFactsCapture,
    filing: SecFilingWitness,
    *,
    expected_cik: str,
    report_end: date,
    cutoff: datetime,
    publicly_observed_by: SecPublicFilingObservation | None = None,
) -> SecReportedCommonShares | None:
    """Read only an unambiguous cover share count in one accepted filing.

    A DEI fact has its own measurement date (often after the report end).
    Neither a security association nor the DEI count establishes class rights,
    intervening share changes, or the number outstanding on a price date.
    """
    try:
        source = _pin_companyfacts(
            capture,
            filing,
            issuer=_cik(expected_cik),
            cutoff=cutoff,
            publicly_observed_by=publicly_observed_by,
            current_period_end=report_end,
        )
        if (
            isinstance(source, str)
            or source.publicly_observed_by is None
            or source.received_at < source.accepted_at
            or (source.published_at is not None and source.received_at < source.published_at)
        ):
            return None
        tag = "EntityCommonStockSharesOutstanding"
        facts = _object(capture._document.get("facts"), "facts")
        dei = _object(facts.get("dei", {}), "dei taxonomy")
        if tag not in dei:
            return None
        units = _object(_object(dei[tag], f"{tag} concept").get("units"), f"{tag} units")
        rows = units.get("shares")
        if not isinstance(rows, list):
            return None
        latest_civil_date = (source.accepted_at + timedelta(hours=14)).date()
        observed: tuple[date, int] | None = None
        paths: list[str] = []
        for index, raw in enumerate(rows):
            row = _object(raw, f"{tag} row")
            if _accession(row.get("accn")) != filing.accession:
                continue
            if row.get("form") != filing.form or "start" in row:
                return None
            measured = _reported_date(row.get("end"))
            if not report_end <= measured <= latest_civil_date:
                return None
            raw_amount = row.get("val")
            if type(raw_amount) not in (int, Decimal):
                return None
            amount = finite_decimal(raw_amount)
            if amount <= 0 or amount != amount.to_integral_value():
                return None
            value = measured, int(amount)
            if observed is not None and observed != value:
                return None
            observed = value
            paths.append(f"/facts/dei/{tag}/units/shares/{index}")
        if observed is None:
            return None
        return SecReportedCommonShares(
            shares=observed[1],
            measurement_date=observed[0],
            filing=source.filing,
            companyfacts_receipt_id=source.capture.receipt_id,
            companyfacts_received_at=source.received_at,
            companyfacts_body_sha256=source.capture.body_sha256,
            fact_paths=tuple(paths),
            publicly_observed_by=source.publicly_observed_by,
        )
    except (ValueError, ArithmeticError):
        return None


def observe_sec_reported_balance_facts(
    capture: SecCompanyFactsCapture,
    filing: SecFilingWitness,
    *,
    expected_cik: str,
    report_end: date,
    cutoff: datetime,
    publicly_observed_by: SecPublicFilingObservation | None = None,
) -> SecReportedBalanceFacts | None:
    """Read exact report-end concepts from the selected accepted filing only.

    The concepts are independently reported amounts, not disjoint debt
    components, available cash or a complete balance sheet. Missing/invalid
    facts are not zero. No earlier report or duration may fill an instant.
    """
    try:
        source = _pin_companyfacts(
            capture,
            filing,
            issuer=_cik(expected_cik),
            cutoff=cutoff,
            publicly_observed_by=publicly_observed_by,
            current_period_end=report_end,
        )
    except (ValueError, ArithmeticError):
        return None
    if isinstance(source, str) or source.publicly_observed_by is None:
        return None

    facts = []
    for concept in _BALANCE_CONCEPTS:
        try:
            observed = _read_amount(source, report_end, concept)
        except (ValueError, ArithmeticError):
            continue
        if isinstance(observed, str):
            continue
        fact = SecReportedBalanceAmount(concept, *observed)
        if fact.amount_is_valid:
            facts.append(fact)
    if not facts:
        return None
    return SecReportedBalanceFacts(
        measurement_date=report_end,
        filing=source.filing,
        companyfacts_receipt_id=source.capture.receipt_id,
        companyfacts_received_at=source.received_at,
        companyfacts_body_sha256=source.capture.body_sha256,
        publicly_observed_by=source.publicly_observed_by,
        facts=tuple(facts),
    )


def observe_sec_comparatives(
    capture: SecCompanyFactsCapture,
    filing: SecFilingWitness,
    *,
    expected_cik: str,
    reporting_quarter: str,
    current_quarter: SecReportedDuration,
    prior_quarter: SecReportedDuration,
    current_fiscal_start: date,
    prior_fiscal_start: date,
    cutoff: datetime,
    publicly_observed_by: SecPublicFilingObservation | None = None,
) -> SecComparativeResult:
    """Read the operator-selected current and prior-year columns of one 10-Q.

    Specify the reporting quarter as confirmed in the filing, not the
    CompanyFacts fy/fp/frame or an inferred period. Only normal Q1-Q3
    and the corresponding period of the preceding fiscal year are in scope.
    No cash-flow derivation, extrapolation or valuation.
    """
    if filing.form not in ("10-Q", "10-Q/A"):
        raise ValueError("SEC quarterly comparisons require a pinned 10-Q or 10-Q/A")
    current_ytd = SecReportedDuration(current_fiscal_start, current_quarter.end)
    prior_ytd = SecReportedDuration(prior_fiscal_start, prior_quarter.end)
    positions = (
        _quarter_position(current_quarter, current_ytd),
        _quarter_position(prior_quarter, prior_ytd),
    )
    if positions != (reporting_quarter, reporting_quarter):
        raise ValueError("SEC periods do not match the selected reporting quarter")
    corresponding_dates = (
        (current_quarter.end, prior_quarter.end),
        (current_quarter.start, prior_quarter.start),
        (current_ytd.start, prior_ytd.start),
    )
    if not _same_quarter_cadence(
        current_quarter, prior_quarter, fiscal_year_days=(current_ytd.start - prior_ytd.start).days
    ):
        raise ValueError("SEC comparison requires the same twelve-week fiscal cadence")
    if not all(364 <= (current - prior).days <= 371 for current, prior in corresponding_dates):
        raise ValueError("SEC comparison requires the preceding fiscal year")

    return _read_comparative_columns(
        capture,
        filing,
        expected_cik=expected_cik,
        cutoff=cutoff,
        publicly_observed_by=publicly_observed_by,
        income=("quarter", current_quarter, prior_quarter),
        cash=("year_to_date", current_ytd, prior_ytd),
    )


def observe_sec_annual_comparatives(
    capture: SecCompanyFactsCapture,
    filing: SecFilingWitness,
    *,
    expected_cik: str,
    current_year: SecReportedDuration,
    prior_year: SecReportedDuration | None,
    cutoff: datetime,
    publicly_observed_by: SecPublicFilingObservation | None = None,
) -> SecComparativeResult:
    """Read two adjacent reported fiscal years of a single original 10-K, not Q4 or TTM."""
    if filing.form != "10-K":
        raise ValueError("SEC annual comparisons require a pinned original 10-K")
    if not current_year.fits_regular_fiscal_year or (
        prior_year is not None
        and (
            not prior_year.fits_regular_fiscal_year
            or (current_year.start - prior_year.end).days != 1
        )
    ):
        raise ValueError("SEC comparisons require consecutive complete regular fiscal years")
    columns: _Columns = ("annual", current_year, prior_year)
    return _read_comparative_columns(
        capture,
        filing,
        expected_cik=expected_cik,
        cutoff=cutoff,
        publicly_observed_by=publicly_observed_by,
        income=columns,
        cash=columns,
    )


def _read_comparative_columns(
    capture: SecCompanyFactsCapture,
    filing: SecFilingWitness,
    *,
    expected_cik: str,
    cutoff: datetime,
    publicly_observed_by: SecPublicFilingObservation | None,
    income: _Columns,
    cash: _Columns,
) -> SecComparativeResult:
    source = _pin_companyfacts(
        capture,
        filing,
        issuer=_cik(expected_cik),
        cutoff=cutoff,
        publicly_observed_by=publicly_observed_by,
        current_period_end=income[1].end,
    )
    if isinstance(source, str):
        return source
    if not source.known_public:
        return "publication_unverified"
    if income[0] == "annual" and source.publicly_observed_by is None:
        # A 10-K can report three full years under one accession; a publication clock
        # by itself cannot distinguish its report year from two comparative columns.
        return "filing_period_unverified"

    slots: tuple[tuple[_Metric, _Columns, tuple[SecReportedConcept, ...]], ...] = (
        ("revenue", income, _REVENUE_CONCEPTS),
        ("operating_income", income, ("us-gaap:OperatingIncomeLoss",)),
        *((metric, cash, (concept,)) for metric, concept in SEC_CASH_COMPARISON_CONCEPTS),
    )

    def amount(
        period: SecReportedDuration, concepts: tuple[SecReportedConcept, ...]
    ) -> _ColumnAmount:
        try:
            return _observe(source, period, concepts)
        except (ValueError, ArithmeticError):
            return "invalid_fact"

    rows = []
    for metric, (basis, current, prior), concepts in slots:
        if prior is None:
            continue  # A regular current year after a transition has no comparable flow.
        left, right = amount(current, concepts), amount(prior, concepts)
        # Separately reported cash scopes, outflows, noncash compensation and
        # signed working-capital changes are supplemental, not substitutes for total CFO or PP&E.
        if metric in _SUPPLEMENTAL_CASH_METRICS and left in _ABSENT_FACT and right in _ABSENT_FACT:
            continue
        # Non-unique or tax-inclusive sales require both income statements to reconcile.
        if metric == "revenue" and (left in _ABSENT_FACT or isinstance(left, SecRevenueAmbiguity)):
            pair = _reported_gross_profit_sales(
                source, (current, prior), native_sales=(left, right)
            )
            if (
                pair is None
                and isinstance(left, SecRevenueAmbiguity)
                and isinstance(right, SecRevenueAmbiguity)
            ):
                pair = _reported_operating_interest_revenue(source, (current, prior), (left, right))
            if pair is not None:
                left, right = pair
        rows.append(SecStatementComparison(metric, basis, current, prior, left, right))
    return tuple(rows)


def _same_quarter_cadence(
    current: SecReportedDuration, prior: SecReportedDuration, *, fiscal_year_days: int
) -> bool:
    if current.is_twelve_week_quarter or prior.is_twelve_week_quarter:
        return (
            current.is_twelve_week_quarter
            and prior.is_twelve_week_quarter
            and (fiscal_year_days in {364, 371})
        )
    return True


def _quarter_position(quarter: SecReportedDuration, ytd: SecReportedDuration) -> str:
    if not quarter.fits_regular_quarter:
        raise ValueError("SEC comparatives require regular standalone quarters")
    # The fiscal-year start must precede the quarter by zero, one or two
    # regular quarters. These coarse bounds reject arbitrary cumulative spans,
    # not establish an issuer's actual fiscal calendar.
    elapsed = (quarter.start - ytd.start).days
    if quarter.is_twelve_week_quarter:
        # Some full-year schedules close the first three quarters every 12
        # weeks. Require that exact cadence rather than relaxing the bounds.
        if elapsed in {0, 84, 168}:
            return f"Q{1 + elapsed // 84}"
        raise ValueError("SEC year-to-date dates do not describe a twelve-week cadence")
    if elapsed == 0:
        return "Q1"
    if 89 <= elapsed <= 98:
        return "Q2"
    if 178 <= elapsed <= 196:
        return "Q3"
    raise ValueError("SEC year-to-date dates do not describe a regular Q1-Q3")


def _pin_companyfacts(
    capture: SecCompanyFactsCapture,
    filing: SecFilingWitness,
    *,
    issuer: str,
    cutoff: datetime,
    publicly_observed_by: SecPublicFilingObservation | None,
    current_period_end: date,
) -> _PinnedCompanyFacts | Literal["not_yet_received", "filing_period_mismatch"]:
    asof = _clock(cutoff)
    fact_received = _clock(capture.received_at)
    filing_received = _clock(filing.received_at)
    if max(fact_received, filing_received) > asof:
        # Future bytes or attestations cannot make a past request invalid.
        return "not_yet_received"

    if _cik(filing.issuer_cik) != issuer:
        raise ValueError("filing witness CIK does not match the expected issuer")
    _accession(filing.accession)
    if filing.form not in ("10-Q", "10-Q/A", "10-K"):
        raise ValueError("unsupported pinned SEC filing form")
    if not _valid_receipt_ref(capture.receipt_id) or not _valid_receipt_ref(filing.receipt_id):
        raise ValueError("SEC revenue requires separate pinned receipt references")
    if capture.receipt_id == filing.receipt_id:
        raise ValueError("CompanyFacts and filing require distinct receipt references")

    accepted = _clock(filing.accepted_at)
    if (filing.published_at is None) != (filing.publication_ref is None):
        raise ValueError("SEC publication time and witness must be supplied together")
    if filing.publication_ref is not None and not _valid_receipt_ref(filing.publication_ref):
        raise ValueError("invalid SEC filing publication witness reference")
    if filing.publication_ref == capture.receipt_id:
        raise ValueError("CompanyFacts receipt cannot witness filing publication")
    published = None if filing.published_at is None else _clock(filing.published_at)
    if accepted > filing_received or (
        published is not None and not accepted <= published <= filing_received
    ):
        raise ValueError("invalid SEC filing acceptance/publication/receipt order")

    verified_filing = replace(filing, issuer_cik=issuer)
    observed = _public_index_asof(
        publicly_observed_by,
        verified_filing,
        asof=asof,
        accepted=accepted,
        published=published,
        companyfacts_receipt_id=capture.receipt_id,
    )
    # CompanyFacts can carry prior-year columns under the current accession.
    if observed is not None and observed.report_end != current_period_end:
        return "filing_period_mismatch"
    document = capture._document
    if _cik(document.get("cik"), allow_integer=True) != issuer:
        raise ValueError("CompanyFacts CIK does not match the expected issuer")
    facts = _object(document.get("facts"), "facts")
    gaap = _object(facts.get("us-gaap", {}), "us-gaap taxonomy")
    return _PinnedCompanyFacts(
        capture, verified_filing, fact_received, accepted, published, observed, gaap
    )


def _observe(
    source: _PinnedCompanyFacts,
    period: SecReportedDuration,
    concepts: tuple[SecReportedConcept, ...],
) -> SecUsdResult:
    mapped = False
    matches: list[SecIssuerUsdObservation] = []
    for concept in concepts:
        result = _read_amount(source, period, concept)
        mapped |= result != "unmapped_concept_or_unit"
        if not isinstance(result, str) and source.known_public:
            amount, paths = result
            matches.append(
                SecIssuerUsdObservation(
                    amount=amount,
                    period_start=period.start,
                    period_end=period.end,
                    filing=source.filing,
                    companyfacts_receipt_id=source.capture.receipt_id,
                    companyfacts_received_at=source.received_at,
                    companyfacts_body_sha256=source.capture.body_sha256,
                    fact_paths=paths,
                    concept=concept,
                    publicly_observed_by=source.publicly_observed_by,
                )
            )
    if not source.known_public:
        return "publication_unverified"
    if not mapped:
        return "unmapped_concept_or_unit"
    if not matches:
        return "no_fact_for_scope"
    if len(matches) == 1:
        return matches[0]
    return SecRevenueAmbiguity(tuple(matches))


def _reported_gross_profit_sales(
    source: _PinnedCompanyFacts,
    periods: tuple[SecReportedDuration, SecReportedDuration],
    *,
    native_sales: tuple[_ColumnAmount, _ColumnAmount] | None = None,
) -> tuple[SecIssuerUsdObservation, SecIssuerUsdObservation] | None:
    """Return the two reported sales amounts only when both income statements reconcile."""
    try:
        if native_sales is not None:
            current, prior = native_sales
        else:
            current, prior = (_observe(source, period, _REVENUE_CONCEPTS) for period in periods)
        if current in _ABSENT_FACT and prior in _ABSENT_FACT:
            current, prior = (
                _observe(source, period, (_TAX_INCLUSIVE_REVENUE,)) for period in periods
            )
        if isinstance(current, SecRevenueAmbiguity) and isinstance(prior, SecRevenueAmbiguity):
            columns = (current, prior)
            if any(
                tuple(fact.concept for fact in column.candidates) != _REVENUE_CONCEPTS
                for column in columns
            ):
                return None
            if any(column.reason == "conflicting_amounts" for column in columns):
                # SUNB 2026 Q2: Topic 606 is a subset of total revenues, not
                # an alternative sales amount. Both declared operating-lease
                # components must independently explain the entire difference.
                with localcontext(prec=34) as context:
                    context.traps[Inexact] = True
                    for column, period in zip(columns, periods, strict=True):
                        total, contract = column.candidates
                        lease = _read_amount(source, period, "us-gaap:OperatingLeaseLeaseIncome")
                        tax_inclusive = _read_amount(source, period, _TAX_INCLUSIVE_REVENUE)
                        if (
                            column.reason != "conflicting_amounts"
                            or contract.amount <= 0
                            or isinstance(lease, str)
                            or lease[0] <= 0
                            or context.add(contract.amount, lease[0]) != total.amount
                            or (
                                not isinstance(tax_inclusive, str)
                                and tax_inclusive[0] != contract.amount
                            )
                        ):
                            return None
            # Cite the actual Revenues facts, never the other tag's paths. Both
            # forms still require cost + gross to confirm both columns below.
            current, prior = current.candidates[0], prior.candidates[0]
        if (
            not isinstance(current, SecIssuerUsdObservation)
            or not isinstance(prior, SecIssuerUsdObservation)
            or current.concept != prior.concept
        ):
            return None
        # A cost concept must cover both columns, and a second concept cannot
        # contradict it. Never mix concepts or find an arbitrary matching subtotal.
        cost_pairs = set()
        for concept in ("us-gaap:CostOfRevenue", "us-gaap:CostOfGoodsAndServicesSold"):
            cost, prior_cost = (_read_amount(source, period, concept) for period in periods)
            if isinstance(cost, str) and isinstance(prior_cost, str):
                continue
            if isinstance(cost, str) or isinstance(prior_cost, str):
                return None
            cost_pairs.add((cost[0], prior_cost[0]))
        if len(cost_pairs) != 1:
            return None
        with localcontext(prec=34) as context:
            context.traps[Inexact] = True
            for sale, period, cost_amount in zip(
                (current, prior), periods, cost_pairs.pop(), strict=True
            ):
                gross = _read_amount(source, period, "us-gaap:GrossProfit")
                operating = _read_amount(source, period, "us-gaap:OperatingIncomeLoss")
                if (
                    sale.amount <= 0
                    or cost_amount < 0
                    or isinstance(gross, str)
                    or isinstance(operating, str)
                    or context.subtract(sale.amount, cost_amount) != gross[0]
                ):
                    return None
    except (ValueError, ArithmeticError):
        return None
    return current, prior


def _reported_operating_interest_revenue(
    source: _PinnedCompanyFacts,
    periods: tuple[SecReportedDuration, SecReportedDuration],
    columns: tuple[SecRevenueAmbiguity, SecRevenueAmbiguity],
) -> tuple[SecIssuerUsdObservation, SecIssuerUsdObservation] | None:
    """Resolve a reported total with a distinct customer-service and operating-interest subtotal."""
    # PAYX 2026 Q2: the issuer explicitly presents service revenue plus
    # operating interest, then total revenue minus total costs equals operating income.
    if any(
        tuple(fact.concept for fact in column.candidates) != _REVENUE_CONCEPTS
        or column.reason != "conflicting_amounts"
        for column in columns
    ):
        return None
    try:
        with localcontext(prec=34) as context:
            context.traps[Inexact] = True
            for period, column in zip(periods, columns, strict=True):
                total, service = column.candidates
                interest = _read_amount(source, period, "us-gaap:InterestIncomeOperating")
                expense = _read_amount(source, period, "us-gaap:CostsAndExpenses")
                operating = _read_amount(source, period, "us-gaap:OperatingIncomeLoss")
                gross = _read_amount(source, period, "us-gaap:GrossProfit")
                tax_inclusive = _read_amount(source, period, _TAX_INCLUSIVE_REVENUE)
                if (
                    isinstance(interest, str)
                    or isinstance(expense, str)
                    or isinstance(operating, str)
                    or service.amount <= 0
                    or interest[0] <= 0
                    or expense[0] < 0
                    # This presentation has no gross-profit subtotal. Do not override
                    # a different presentation or mix inconsistent sales-tax bases.
                    or not isinstance(gross, str)
                    or (not isinstance(tax_inclusive, str) and tax_inclusive[0] != service.amount)
                    or context.add(service.amount, interest[0]) != total.amount
                    or context.subtract(total.amount, expense[0]) != operating[0]
                ):
                    return None
    except (ValueError, ArithmeticError):
        return None
    # Select the original aggregate fact and its own paths; never return a constructed sum.
    return columns[0].candidates[0], columns[1].candidates[0]


def _read_amount(
    source: _PinnedCompanyFacts,
    period: SecReportedDuration | date,
    concept: SecReportedConcept
    | SecBalanceConcept
    | SecParentEquityComponent
    | Literal[
        "us-gaap:StockholdersEquity",
        "us-gaap:StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest",
        "us-gaap:CostOfRevenue",
        "us-gaap:CostOfGoodsAndServicesSold",
        "us-gaap:GrossProfit",
        "us-gaap:InterestIncomeOperating",
        "us-gaap:OperatingLeaseLeaseIncome",
        "us-gaap:CostsAndExpenses",
        "us-gaap:IncomeLossFromContinuingOperationsIncludingPortionAttributableToNoncontrollingInterest",
        "us-gaap:IncomeLossFromDiscontinuedOperationsNetOfTax",
    ],
) -> tuple[Decimal, tuple[str, ...]] | _MissingAmount:
    tag = concept.removeprefix("us-gaap:")
    if tag not in source.gaap:
        return "unmapped_concept_or_unit"
    entry = _object(source.gaap[tag], f"{tag} concept")
    units = _object(entry.get("units"), f"{tag} units")
    if "USD" not in units:
        return "unmapped_concept_or_unit"
    rows = units["USD"]
    if not isinstance(rows, list):
        raise ValueError("invalid SEC CompanyFacts USD facts")

    label = "revenue" if concept in _REVENUE_CONCEPTS else tag
    # Periods are date-only; UTC+14 bounds the latest possible local civil date.
    latest_civil_date = (source.accepted_at + timedelta(hours=14)).date()
    amount: Decimal | None = None
    paths: list[str] = []
    for index, raw in enumerate(rows):
        row = _object(raw, f"{label} row")
        if _accession(row.get("accn")) != source.filing.accession:
            continue
        if row.get("form") != source.filing.form:
            raise ValueError(f"SEC {label} fact form does not match the filing")
        if source.received_at < source.accepted_at:
            raise ValueError("CompanyFacts fact was received before filing acceptance")
        if source.published_at is not None and source.received_at < source.published_at:
            raise ValueError("CompanyFacts fact was received before witnessed filing publication")
        end = _reported_date(row.get("end"))
        if end > latest_civil_date:
            raise ValueError(f"SEC {label} period end is after the filing acceptance date bound")
        if isinstance(period, SecReportedDuration):
            if end != period.end:
                continue
            start = _reported_date(row.get("start"))
            if start > end:
                raise ValueError(f"invalid SEC {label} period")
            if start != period.start:
                continue
        else:
            if end != period:
                continue
            if "start" in row:
                raise ValueError(f"SEC {label} must be an instant, not a duration")
        raw_amount = row.get("val")
        if type(raw_amount) not in (int, Decimal):
            raise ValueError(f"SEC {label} value must be a JSON number")
        value = finite_decimal(raw_amount)
        if amount is not None and amount != value:
            raise ValueError(f"conflicting SEC {label} amounts for one accession and period")
        # Keep all locations; total order only breaks equal-value representation ties.
        if amount is None or value.compare_total(amount) < 0:
            amount = value
        paths.append(f"/facts/us-gaap/{tag}/units/USD/{index}")
    if amount is None:
        return "no_fact_for_scope"
    return amount, tuple(paths)


def _public_index_asof(
    observation: SecPublicFilingObservation | None,
    filing: SecFilingWitness,
    *,
    asof: datetime,
    accepted: datetime,
    published: datetime | None,
    companyfacts_receipt_id: str,
) -> SecPublicFilingObservation | None:
    if observation is None:
        return None
    observed_at = _clock(observation.observed_at)
    if observed_at > asof:
        return None
    if _cik(observation.issuer_cik) != filing.issuer_cik:
        raise ValueError("SEC public observation CIK does not match the filing")
    if _accession(observation.accession) != filing.accession:
        raise ValueError("SEC public observation accession does not match the filing")
    if not _valid_receipt_ref(observation.receipt_id):
        raise ValueError("invalid SEC public observation receipt reference")
    if observation.receipt_id in (
        companyfacts_receipt_id,
        filing.receipt_id,
        filing.publication_ref,
    ):
        raise ValueError("SEC public observation requires a distinct original index receipt")
    if observation.index_url != sec_filing_index_url(filing.issuer_cik, filing.accession):
        raise ValueError("SEC public observation index URL does not match the original filing")
    if observed_at < accepted:
        raise ValueError("SEC public observation is before filing acceptance")
    if published is not None and observed_at < published:
        raise ValueError("SEC public observation is before witnessed filing publication")
    if type(observation.report_end) is not date:
        raise ValueError("invalid SEC index report date")
    return replace(observation, issuer_cik=filing.issuer_cik, observed_at=observed_at)


def sec_filing_index_url(issuer_cik: str, accession: str) -> str:
    """Canonical public archive document, not a URL inferred from a symbol."""
    cik = _cik(issuer_cik).lstrip("0")
    key = _accession(accession)
    return f"https://www.sec.gov/Archives/edgar/data/{cik}/{key.replace('-', '')}/{key}-index.htm"


def _valid_receipt_ref(value: object) -> bool:
    """Receipt references are opaque IDs, not display labels."""
    return isinstance(value, str) and bool(value) and not any(ch.isspace() for ch in value)


def _clock(value: object) -> datetime:
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError("SEC evidence clocks require a timezone offset")
    return value.astimezone(UTC)


def _cik(value: object, *, allow_integer: bool = False) -> str:
    if allow_integer and type(value) is int and 1 <= value <= 9_999_999_999:
        return f"{value:010d}"
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,10}", value) and int(value) > 0:
        return value.zfill(10)
    raise ValueError("invalid SEC CIK")


def _accession(value: object) -> str:
    if not isinstance(value, str) or not _ACCESSION.fullmatch(value):
        raise ValueError("invalid SEC accession")
    return value


def _reported_date(value: object) -> date:
    if isinstance(value, str):
        try:
            parsed = date.fromisoformat(value)
        except ValueError as exc:
            raise ValueError("invalid SEC revenue period") from exc
        if parsed.isoformat() == value:
            return parsed
    raise ValueError("invalid SEC revenue period")


def _object(value: object, label: str) -> dict[str, object]:
    if not isinstance(value, dict):
        raise ValueError(f"invalid SEC CompanyFacts {label}")
    return value
