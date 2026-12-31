"""Fixed SEC operands for parent equity and trailing operating income."""

from calendar import monthrange
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Context, Decimal, Inexact, localcontext
from typing import Literal

from baibai_engine.machine_analysis.observations.financials.sec_companyfacts import (
    _REVENUE_CONCEPTS,
    SEC_PARENT_EQUITY_COMPONENTS,
    SecFilingWitness,
    SecIssuerUsdObservation,
    SecParentEquityScope,
    SecPublicFilingObservation,
    SecReportedDuration,
    _cik,
    _MissingAmount,
    _observe,
    _pin_companyfacts,
    _PinnedCompanyFacts,
    _quarter_position,
    _read_amount,
    _reported_gross_profit_sales,
    _UnavailableReceipt,
)
from baibai_engine.machine_analysis.observations.financials.sec_fiscal_observations import (
    SecFiscalQuarterInput,
    SecFiscalYearInput,
)

_AMOUNT_CONTEXT = Context(prec=34)
_AMOUNT_CONTEXT.traps[Inexact] = True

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
    """Parent equity at a verified reporting date, excluding minority interests."""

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
    pinned = _public_source(quarter, cik=cik, cutoff=cutoff)
    if isinstance(pinned, str):
        return SecFinancialOperands(pinned, pinned), operating_margin_applicable
    quarterly, index = pinned

    if (
        operating_margin_applicable is None
        and _reported_gross_profit_sales(
            quarterly, (quarter.current_quarter, quarter.prior_quarter)
        )
        is not None
    ):
        operating_margin_applicable = True
    amounts = SecFinancialOperands(
        _parent_equity(quarterly, index, quarter.report_end, quarter.parent_equity_scope),
        _ttm_operating_income(quarterly, quarter, prior_fiscal_year, cutoff=cutoff),
    )
    return amounts, operating_margin_applicable


def _public_source(
    period: SecFiscalQuarterInput | SecFiscalYearInput, *, cik: str, cutoff: datetime
) -> tuple[_PinnedCompanyFacts, SecPublicFilingObservation] | _UnavailableReceipt:
    source = _pin_companyfacts(
        period.capture,
        period.filing,
        issuer=cik,
        cutoff=cutoff,
        publicly_observed_by=period.publicly_observed_by,
        current_period_end=period.report_end,
    )
    if isinstance(source, str):
        return source
    if not source.known_public:
        return "publication_unverified"
    if source.publicly_observed_by is None:
        return "filing_period_unverified"
    return source, source.publicly_observed_by


def observe_sec_year_end_equity(
    year: SecFiscalYearInput, *, expected_cik: str, cutoff: datetime
) -> SecParentEquity | SecOperandUnavailable:
    """Read only the accepted 10-K's reported fiscal-year-end parent equity."""
    if year.filing.form != "10-K" or not year.current_year.fits_regular_fiscal_year:
        return "filing_period_unverified"
    pinned = _public_source(year, cik=_cik(expected_cik), cutoff=cutoff)
    if isinstance(pinned, str):
        return pinned
    source, index = pinned
    return _parent_equity(source, index, year.report_end, year.parent_equity_scope)


def _parent_equity(
    source: _PinnedCompanyFacts,
    index: SecPublicFilingObservation,
    end: date,
    scope: SecParentEquityScope | None = None,
) -> SecParentEquity | SecOperandUnavailable:
    try:
        result = _read_amount(source, end, "us-gaap:StockholdersEquity")
        if isinstance(result, str):
            # Some filings report consolidated equity and the minority share
            # separately, without a parent subtotal. Both must be explicit in
            # the same accepted filing and instant; absence is not zero.
            total = _read_amount(
                source,
                end,
                "us-gaap:StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest",
            )
            if isinstance(total, str):
                return result
            minority = _read_amount(source, end, "us-gaap:MinorityInterest")
            if isinstance(minority, str):
                # A complete, visible parent equity section can prove the scope
                # of the otherwise inclusive tag; do not impute zero minority.
                if scope != SecParentEquityScope(
                    source.filing.issuer_cik, source.filing.accession, end
                ):
                    return result
                components = []
                for concept in SEC_PARENT_EQUITY_COMPONENTS:
                    part = _read_amount(source, end, concept)
                    if isinstance(part, str):
                        return result
                    components.append(part)
                with localcontext(_AMOUNT_CONTEXT) as context:
                    combined = sum((part[0] for part in components), Decimal(0))
                    if components[0][0] != 0 or context.compare(combined, total[0]) != 0:
                        return result
                amount = total[0]  # Return the original reported total, not a constructed equity.
                paths = total[1] + tuple(path for _, refs in components for path in refs)
            else:
                with localcontext(_AMOUNT_CONTEXT) as context:
                    amount = context.subtract(total[0], minority[0])
                paths = total[1] + minority[1]
        else:
            amount, paths = result
    except (ValueError, ArithmeticError):
        return "invalid_fact"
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
        pinned = _public_source(prior_fy, cik=quarterly.filing.issuer_cik, cutoff=cutoff)
    except (ValueError, ArithmeticError):
        return "invalid_fact"
    if isinstance(pinned, str):
        return pinned
    annual, _ = pinned
    if annual.accepted_at >= quarterly.accepted_at:
        return "incomparable_periods"

    periods = _ttm_periods(quarter, prior_fy.current_year)
    if periods is None:
        return "incomparable_periods"
    current_ytd, prior_ytd, trailing = periods
    if (
        current_ytd in quarter.operating_income_subtotals
        or prior_ytd in quarter.operating_income_subtotals
        or prior_fy.current_year in prior_fy.operating_income_subtotals
    ):
        return "no_fact_for_scope"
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
    if isinstance(annual_bridge, SecIssuerUsdObservation):
        if annual_bridge.amount != previous.amount:
            return "incomparable_periods"
    elif annual_bridge in ("no_fact_for_scope", "unmapped_concept_or_unit") and (
        _confirmed_continuing_scope_recut(annual, quarterly, quarter.prior_quarter)
    ):
        # Without the direct YTD bridge, do not mix an old annual basis with
        # a prior column expressly reallocated between continuing/discontinued operations.
        return "incomparable_periods"
    with localcontext(_AMOUNT_CONTEXT) as context:
        try:
            # Avoid intermediate rounding that can change a sign near zero.
            amount = context.add(year.amount, context.subtract(current.amount, previous.amount))
        except ArithmeticError:
            return "inexact_ttm"
    return SecTTMOperatingIncome(amount, trailing, year, current, previous)


def _confirmed_continuing_scope_recut(
    annual: _PinnedCompanyFacts, quarterly: _PinnedCompanyFacts, prior_quarter: SecReportedDuration
) -> bool:
    """Require direct same-column evidence of a changed continuing business scope.

    A change in revenue alone, an unconfirmed concept, or a discontinued result
    alone is not a reason to reject the existing trailing bridge. The two
    exact continuing/discontinued amounts must reallocate an unchanged total.
    """
    try:
        old_sales = _observe(annual, prior_quarter, _REVENUE_CONCEPTS)
        if not isinstance(old_sales, SecIssuerUsdObservation):
            return False
        new_sales = _observe(quarterly, prior_quarter, _REVENUE_CONCEPTS)
        if (
            not isinstance(new_sales, SecIssuerUsdObservation)
            or old_sales.concept != new_sales.concept
            or old_sales.amount == new_sales.amount
        ):
            return False
        parts = []
        for source in (annual, quarterly):
            continuing = _read_amount(
                source,
                prior_quarter,
                "us-gaap:IncomeLossFromContinuingOperationsIncludingPortionAttributableToNoncontrollingInterest",
            )
            discontinued = _read_amount(
                source, prior_quarter, "us-gaap:IncomeLossFromDiscontinuedOperationsNetOfTax"
            )
            if isinstance(continuing, str) or isinstance(discontinued, str):
                return False
            parts.append((continuing[0], discontinued[0]))
        (old_continuing, old_discontinued), (new_continuing, new_discontinued) = parts
        with localcontext(_AMOUNT_CONTEXT) as context:
            return old_continuing != new_continuing and context.add(
                old_continuing, old_discontinued
            ) == context.add(new_continuing, new_discontinued)
    except (ValueError, ArithmeticError):
        # Unverified optional evidence does not reject an otherwise valid TTM.
        return False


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
        # A fixed calendar fiscal year can still have week-aligned interim quarters.
        # Keep a measured 52/53-week trailing interval, not a normalized calendar year.
        quarter_shift = (quarter.current_quarter.start - quarter.prior_quarter.start).days
        if not (
            quarter.reporting_quarter in {"Q2", "Q3"}
            and _same_calendar_boundary(current.start, previous.start)
            and _days(quarter.current_quarter) == _days(quarter.prior_quarter) == 91
            and quarter_shift in {364, 371}
            and _days(trailing) == quarter_shift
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
