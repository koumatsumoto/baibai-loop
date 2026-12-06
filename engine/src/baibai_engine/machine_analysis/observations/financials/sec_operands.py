"""Fixed SEC operands for parent equity and trailing operating income."""

from calendar import monthrange
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Context, Decimal, Inexact, localcontext
from typing import Literal

from baibai_engine.machine_analysis.observations.financials.sec_companyfacts import (
    _REVENUE_CONCEPTS,
    SecFilingWitness,
    SecIssuerUsdObservation,
    SecPublicFilingObservation,
    SecReportedDuration,
    _cik,
    _MissingAmount,
    _observe,
    _pin_companyfacts,
    _PinnedCompanyFacts,
    _quarter_position,
    _read_amount,
    _UnavailableReceipt,
)
from baibai_engine.machine_analysis.observations.financials.sec_fiscal_observations import (
    SecFiscalQuarterInput,
    SecFiscalYearInput,
)

_TTM_CONTEXT = Context(prec=34)
_TTM_CONTEXT.traps[Inexact] = True

type SecOperandUnavailable = _UnavailableReceipt | _MissingAmount | Literal["invalid_fact"]
type SecTTMUnavailable = (
    SecOperandUnavailable
    | Literal[
        "prior_fiscal_year_missing",
        "companyfacts_capture_mismatch",
        "incomparable_periods",
        "inexact_ttm",
    ]
)


@dataclass(frozen=True, slots=True)
class SecParentEquity:
    """Parent equity at a proved quarter end, excluding minority interests."""

    amount_usd: Decimal
    period_end: date
    filing: SecFilingWitness
    public_index: SecPublicFilingObservation
    companyfacts_receipt_id: str
    companyfacts_received_at: datetime
    companyfacts_body_sha256: str
    fact_paths: tuple[str, ...]
    unit: Literal["USD"] = "USD"

    @property
    def issuer_cik(self) -> str:
        return self.filing.issuer_cik

    @property
    def accession(self) -> str:
        return self.filing.accession


@dataclass(frozen=True, slots=True)
class SecTTMOperatingIncome:
    """A derived rolling period carrying each accepted US GAAP operand."""

    amount_usd: Decimal
    period: SecReportedDuration
    prior_year: SecIssuerUsdObservation
    current_ytd: SecIssuerUsdObservation
    prior_ytd: SecIssuerUsdObservation
    unit: Literal["USD"] = "USD"

    @property
    def issuer_cik(self) -> str:
        return self.prior_year.filing.issuer_cik


@dataclass(frozen=True, slots=True)
class SecFinancialOperands:
    equity: SecParentEquity | SecOperandUnavailable
    ttm_operating_income: SecTTMOperatingIncome | SecTTMUnavailable


def observe_sec_financial_operands(
    quarter: SecFiscalQuarterInput,
    prior_fiscal_year: SecFiscalYearInput | None,
    *,
    expected_cik: str,
    cutoff: datetime,
) -> SecFinancialOperands:
    """Read the saved amount inputs, without evaluating the margin basis."""
    return observe_sec_quarter_inputs(
        quarter,
        prior_fiscal_year,
        expected_cik=expected_cik,
        cutoff=cutoff,
        operating_margin_applicable=False,
    )[0]


def observe_sec_quarter_inputs(
    quarter: SecFiscalQuarterInput,
    prior_fiscal_year: SecFiscalYearInput | None,
    *,
    expected_cik: str,
    cutoff: datetime,
    operating_margin_applicable: bool | None,
) -> tuple[SecFinancialOperands, bool | None]:
    """Read one quarterly receipt with the existing sector result or a proved margin basis."""
    cik = _cik(expected_cik)
    if quarter.filing.form not in ("10-Q", "10-Q/A"):
        raise ValueError("SEC quarterly operands require a pinned 10-Q or 10-Q/A")
    quarterly = _pin_companyfacts(
        quarter.capture,
        quarter.filing,
        issuer=cik,
        cutoff=cutoff,
        publicly_observed_by=quarter.publicly_observed_by,
        current_period_end=quarter.report_end,
    )
    if isinstance(quarterly, str):
        return SecFinancialOperands(quarterly, quarterly), operating_margin_applicable
    if not quarterly.known_public:
        return (
            SecFinancialOperands("publication_unverified", "publication_unverified"),
            operating_margin_applicable,
        )
    index = quarterly.publicly_observed_by
    if index is None:
        # A pinned accession can contain prior quarters' comparative balance sheets.
        return (
            SecFinancialOperands("filing_period_unverified", "filing_period_unverified"),
            operating_margin_applicable,
        )

    if operating_margin_applicable is None and _has_reported_gross_profit_basis(quarterly, quarter):
        operating_margin_applicable = True
    amounts = SecFinancialOperands(
        _parent_equity(quarterly, index, quarter.report_end),
        _ttm_operating_income(quarterly, quarter, prior_fiscal_year, cutoff=cutoff),
    )
    return amounts, operating_margin_applicable


def _has_reported_gross_profit_basis(
    source: _PinnedCompanyFacts, quarter: SecFiscalQuarterInput
) -> bool:
    """Test the same consolidated revenue-and-cost presentation in both filed quarters."""
    periods = (quarter.current_quarter, quarter.prior_quarter)
    try:
        current, prior = (_observe(source, period, _REVENUE_CONCEPTS) for period in periods)
        if (
            not isinstance(current, SecIssuerUsdObservation)
            or not isinstance(prior, SecIssuerUsdObservation)
            or current.concept != prior.concept
        ):
            return False
        # A cost concept must cover both columns, and a second concept cannot
        # contradict it. Never mix concepts or find an arbitrary matching subtotal.
        cost_pairs = set()
        for concept in ("us-gaap:CostOfRevenue", "us-gaap:CostOfGoodsAndServicesSold"):
            cost, prior_cost = (_read_amount(source, period, concept) for period in periods)
            if isinstance(cost, str) and isinstance(prior_cost, str):
                continue
            if isinstance(cost, str) or isinstance(prior_cost, str):
                return False
            cost_pairs.add((cost[0], prior_cost[0]))
        if len(cost_pairs) != 1:
            return False
        with localcontext(_TTM_CONTEXT) as context:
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
                    return False
    except (ValueError, ArithmeticError):
        return False
    return True


def _parent_equity(
    source: _PinnedCompanyFacts, index: SecPublicFilingObservation, end: date
) -> SecParentEquity | SecOperandUnavailable:
    try:
        result = _read_amount(source, end, "us-gaap:StockholdersEquity")
    except (ValueError, ArithmeticError):
        return "invalid_fact"
    if isinstance(result, str):
        return result
    amount, paths = result
    return SecParentEquity(
        amount_usd=amount,
        period_end=end,
        filing=source.filing,
        public_index=index,
        companyfacts_receipt_id=source.capture.receipt_id,
        companyfacts_received_at=source.received_at,
        companyfacts_body_sha256=source.capture.body_sha256,
        fact_paths=paths,
    )


def _ttm_operating_income(
    quarterly: _PinnedCompanyFacts,
    quarter: SecFiscalQuarterInput,
    prior_fy: SecFiscalYearInput | None,
    *,
    cutoff: datetime,
) -> SecTTMOperatingIncome | SecTTMUnavailable:
    if prior_fy is None:
        return "prior_fiscal_year_missing"
    if prior_fy.filing.form != "10-K" or prior_fy.filing.accession == quarter.filing.accession:
        return "invalid_fact"
    if prior_fy.capture != quarter.capture:
        # All three amounts must be observations in the same original response.
        return "companyfacts_capture_mismatch"
    try:
        annual = _pin_companyfacts(
            prior_fy.capture,
            prior_fy.filing,
            issuer=quarterly.filing.issuer_cik,
            cutoff=cutoff,
            publicly_observed_by=prior_fy.publicly_observed_by,
            current_period_end=prior_fy.report_end,
        )
    except (ValueError, ArithmeticError):
        return "invalid_fact"
    if isinstance(annual, str):
        return annual
    if not annual.known_public:
        return "publication_unverified"
    if annual.publicly_observed_by is None:
        return "filing_period_unverified"
    if annual.accepted_at >= quarterly.accepted_at:
        return "incomparable_periods"

    periods = _ttm_periods(quarter, prior_fy.current_year)
    if periods is None:
        return "incomparable_periods"
    current_ytd, prior_ytd, trailing = periods
    values: list[SecIssuerUsdObservation] = []
    for source, span in (
        (annual, prior_fy.current_year),
        (quarterly, current_ytd),
        (quarterly, prior_ytd),
    ):
        try:
            value = _observe(source, span, ("us-gaap:OperatingIncomeLoss",))
        except (ValueError, ArithmeticError):
            return "invalid_fact"
        if isinstance(value, str):
            return value
        if not isinstance(value, SecIssuerUsdObservation):
            return "invalid_fact"
        values.append(value)
    year, current, previous = values
    # If the annual filing also published this YTD column, a later re-cut of the
    # same exact interval cannot be subtracted from an older annual basis.
    try:
        annual_bridge = _observe(annual, prior_ytd, ("us-gaap:OperatingIncomeLoss",))
    except (ValueError, ArithmeticError):
        return "invalid_fact"
    if (
        isinstance(annual_bridge, SecIssuerUsdObservation)
        and annual_bridge.amount != previous.amount
    ):
        return "incomparable_periods"
    with localcontext(_TTM_CONTEXT) as context:
        try:
            # Avoid intermediate rounding that can change a sign near zero.
            amount = context.add(year.amount, context.subtract(current.amount, previous.amount))
        except ArithmeticError:
            return "inexact_ttm"
    return SecTTMOperatingIncome(amount, trailing, year, current, previous)


def _ttm_periods(
    quarter: SecFiscalQuarterInput, prior_year: SecReportedDuration
) -> tuple[SecReportedDuration, SecReportedDuration, SecReportedDuration] | None:
    if not (
        prior_year.fits_regular_fiscal_year
        and quarter.prior_fiscal_start == prior_year.start
        and (quarter.current_fiscal_start - prior_year.end).days == 1
        and quarter.prior_quarter.end < prior_year.end
    ):
        return None
    try:
        current = SecReportedDuration(quarter.current_fiscal_start, quarter.current_quarter.end)
        previous = SecReportedDuration(quarter.prior_fiscal_start, quarter.prior_quarter.end)
        positions = (
            _quarter_position(quarter.current_quarter, current),
            _quarter_position(quarter.prior_quarter, previous),
        )
        trailing = SecReportedDuration(previous.end + timedelta(days=1), current.end)
    except (ValueError, OverflowError):
        return None
    if positions != (quarter.reporting_quarter, quarter.reporting_quarter):
        return None
    if not trailing.fits_regular_fiscal_year:
        return None

    span_pairs = ((current, previous), (quarter.current_quarter, quarter.prior_quarter))
    fiscal_days = _days(prior_year)
    if fiscal_days in {364, 371}:
        if any(_days(a) != _days(b) or _days(a) % 7 for a, b in span_pairs):
            return None
    elif any(
        not (_same_calendar_boundary(a.start, b.start) and _same_calendar_boundary(a.end, b.end))
        for a, b in span_pairs
    ):
        return None
    return current, previous, trailing


def _days(period: SecReportedDuration) -> int:
    return (period.end - period.start).days + 1


def _same_calendar_boundary(current: date, previous: date) -> bool:
    return current.month == previous.month and (
        current.day == previous.day
        or (
            current.day == monthrange(current.year, current.month)[1]
            and previous.day == monthrange(previous.year, previous.month)[1]
        )
    )
