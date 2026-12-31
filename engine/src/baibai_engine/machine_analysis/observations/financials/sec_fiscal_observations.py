"""Group SEC fiscal observations by issuer without combining US stock classes."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from typing import Literal

from baibai_engine.data_collection.providers.sec_edgar import SecEdgarQuery, SecReportedTicker
from baibai_engine.data_collection.providers.sec_year_end_release import SecYearEndRelease
from baibai_engine.machine_analysis.observations.financials.sec_companyfacts import (
    SEC_CASH_COMPARISON_CONCEPTS,
    SecComparativeResult,
    SecFilingWitness,
    SecIssuerUsdObservation,
    SecParentEquityScope,
    SecPublicFilingObservation,
    SecReportedBalanceFacts,
    SecReportedCommonShares,
    SecReportedDuration,
    SecStatementComparison,
    observe_sec_annual_comparatives,
    observe_sec_comparatives,
    observe_sec_reported_balance_facts,
    observe_sec_reported_common_shares,
)
from baibai_engine.primitives.sec_companyfacts import SecCompanyFactsCapture


@dataclass(frozen=True, slots=True)
class SecFiscalQuarterInput:
    """One selected periodic filing and the exact columns confirmed in that filing."""

    capture: SecCompanyFactsCapture
    filing: SecFilingWitness
    reporting_quarter: str
    current_quarter: SecReportedDuration
    prior_quarter: SecReportedDuration
    current_fiscal_start: date
    prior_fiscal_start: date
    publicly_observed_by: SecPublicFilingObservation | None = None
    operating_income_subtotals: frozenset[SecReportedDuration] = frozenset()
    parent_equity_scope: SecParentEquityScope | None = None

    @property
    def report_end(self) -> date:
        return self.current_quarter.end

    def observe(self, *, issuer_cik: str, cutoff: datetime) -> SecComparativeResult:
        result = observe_sec_comparatives(
            self.capture,
            self.filing,
            expected_cik=issuer_cik,
            reporting_quarter=self.reporting_quarter,
            current_quarter=self.current_quarter,
            prior_quarter=self.prior_quarter,
            current_fiscal_start=self.current_fiscal_start,
            prior_fiscal_start=self.prior_fiscal_start,
            cutoff=cutoff,
            publicly_observed_by=self.publicly_observed_by,
        )
        return _exclude_subtotal_operating_income(result, self.operating_income_subtotals)


@dataclass(frozen=True, slots=True)
class SecFiscalYearInput:
    capture: SecCompanyFactsCapture
    filing: SecFilingWitness
    current_year: SecReportedDuration
    prior_year: SecReportedDuration | None
    publicly_observed_by: SecPublicFilingObservation | None = None
    operating_income_subtotals: frozenset[SecReportedDuration] = frozenset()
    parent_equity_scope: SecParentEquityScope | None = None

    @property
    def report_end(self) -> date:
        return self.current_year.end

    def observe(self, *, issuer_cik: str, cutoff: datetime) -> SecComparativeResult:
        result = observe_sec_annual_comparatives(
            self.capture,
            self.filing,
            expected_cik=issuer_cik,
            current_year=self.current_year,
            prior_year=self.prior_year,
            cutoff=cutoff,
            publicly_observed_by=self.publicly_observed_by,
        )
        return _exclude_subtotal_operating_income(result, self.operating_income_subtotals)


def _exclude_subtotal_operating_income(
    result: SecComparativeResult, subtotals: frozenset[SecReportedDuration]
) -> SecComparativeResult:
    if not subtotals or not isinstance(result, tuple):
        return result
    return tuple(
        replace(
            row,
            current="no_fact_for_scope"
            if row.current_period in subtotals and isinstance(row.current, SecIssuerUsdObservation)
            else row.current,
            prior="no_fact_for_scope"
            if row.prior_period in subtotals and isinstance(row.prior, SecIssuerUsdObservation)
            else row.prior,
        )
        if row.metric == "operating_income"
        else row
        for row in result
    )


@dataclass(frozen=True, slots=True)
class SecIssuerFinancialObservations:
    issuer_cik: str
    symbols: tuple[str, ...]
    periodic_period_end: date | None
    periodic_accession: str | None
    periodic: (
        SecComparativeResult
        | Literal[
            "periodic_source_missing", "invalid_periodic_evidence", "annual_amendment_unresolved"
        ]
    )

    year_end_release: SecYearEndRelease | None = None
    reported_common_shares: SecReportedCommonShares | None = None
    reported_balance_facts: SecReportedBalanceFacts | None = None
    preceding_annual_cash: tuple[SecStatementComparison, ...] | None = None


_PRECEDING_ANNUAL_CASH_METRICS = frozenset(
    ("revenue", *(metric for metric, _ in SEC_CASH_COMPARISON_CONCEPTS))
)


def with_preceding_annual_cash(
    issuer: SecIssuerFinancialObservations,
    quarter: SecFiscalQuarterInput,
    year: SecFiscalYearInput | None,
    *,
    cutoff: datetime,
) -> SecIssuerFinancialObservations:
    """Retain earlier full-year cash comparatives without replacing latest quarterly facts."""
    if (
        year is None
        or year.prior_year is None
        or not isinstance(issuer.periodic, tuple)
        or (issuer.issuer_cik, issuer.periodic_accession, issuer.periodic_period_end)
        != (quarter.filing.issuer_cik, quarter.filing.accession, quarter.report_end)
        or quarter.filing.form not in {"10-Q", "10-Q/A"}
        or year.filing.form != "10-K"
        or year.filing.issuer_cik != issuer.issuer_cik
        or year.filing.accession == quarter.filing.accession
        or year.capture != quarter.capture
        or (quarter.current_fiscal_start - year.report_end).days != 1
        or quarter.filing.accepted_at.utcoffset() is None
        or year.filing.accepted_at.utcoffset() is None
        or year.filing.accepted_at >= quarter.filing.accepted_at
    ):
        return issuer
    try:
        annual = year.observe(issuer_cik=issuer.issuer_cik, cutoff=cutoff)
    except (ValueError, ArithmeticError):
        return issuer
    if not isinstance(annual, tuple):
        return issuer
    cash = tuple(
        row
        for row in annual
        if row.basis == "annual" and row.metric in _PRECEDING_ANNUAL_CASH_METRICS
    )
    if not any(
        isinstance(fact, SecIssuerUsdObservation)
        for row in cash
        for fact in (row.current, row.prior)
    ):
        return issuer
    return replace(issuer, preceding_annual_cash=cash)


def with_reported_year_end_quarter(
    issuer: SecIssuerFinancialObservations,
    annual: SecFiscalYearInput,
    release: SecYearEndRelease,
    *,
    cutoff: datetime,
) -> SecIssuerFinancialObservations:
    """Bind the direct 8-K quarter to a chosen 10-K without replacing its annual rows."""
    prior = annual.prior_year
    if (
        not isinstance(issuer.periodic, tuple)
        or any(
            row.basis == "quarter" and row.current_period.end == issuer.periodic_period_end
            for row in issuer.periodic
        )
        or prior is None
        or annual.filing.form != "10-K"
        or (issuer.issuer_cik, issuer.periodic_accession, issuer.periodic_period_end)
        != (annual.filing.issuer_cik, annual.filing.accession, annual.report_end)
        or (release.issuer_cik, release.annual_accession, release.current_end, release.prior_end)
        != (issuer.issuer_cik, annual.filing.accession, annual.report_end, prior.end)
        or release.received_at.utcoffset() is None
        or release.received_at > cutoff
        or not _comparable_fiscal_years(annual.current_year, prior)
    ):
        return issuer
    return replace(issuer, year_end_release=release)


def _comparable_fiscal_years(current: SecReportedDuration, prior: SecReportedDuration) -> bool:
    days = ((current.end - current.start).days + 1, (prior.end - prior.start).days + 1)
    # Calendar leap days are comparable; a change from a 52- to a 53-week year is not.
    return (
        current.fits_regular_fiscal_year
        and prior.fits_regular_fiscal_year
        and (current.start - prior.end).days == 1
        and (days[0] == days[1] or set(days) <= {365, 366})
    )


def observe_sec_issuer_financials(
    subjects: Sequence[SecReportedTicker],
    filings: Mapping[str, SecFiscalQuarterInput | SecFiscalYearInput],
    *,
    cutoff: datetime,
) -> tuple[SecIssuerFinancialObservations, ...]:
    """Read selected issuer filings once. Unassociated tickers cannot inherit issuer facts.

    A canonical CIK key with a selected filing also supports issuer-only analysis;
    it does not establish any association with a stock class.
    """
    if cutoff.utcoffset() is None:
        raise ValueError("SEC financial comparison requires a timezone")
    cutoff = cutoff.astimezone(UTC)
    if any(SecEdgarQuery("companyfacts", issuer).cik != issuer for issuer in filings):
        raise ValueError("selected SEC filings must use canonical CIK keys")
    groups: dict[str, set[str]] = {issuer: set() for issuer in filings}
    symbol_issuers: dict[str, str] = {}
    for subject in subjects:
        if subject.received_at.utcoffset() is None or subject.received_at > cutoff:
            raise ValueError("SEC ticker association must be observed by the cutoff")
        issuer = symbol_issuers.setdefault(subject.symbol, subject.issuer_cik)
        if issuer != subject.issuer_cik:
            raise ValueError("SEC ticker associations disagree on the issuer")
        groups.setdefault(issuer, set()).add(subject.symbol)

    result = []
    for issuer, symbols in sorted(groups.items()):
        source = filings.get(issuer)
        observation: (
            SecComparativeResult | Literal["periodic_source_missing", "invalid_periodic_evidence"]
        ) = "periodic_source_missing"
        period_end = None
        accession = None
        shares = None
        balance = None
        if source is not None:
            try:
                observation = source.observe(issuer_cik=issuer, cutoff=cutoff)
            except (ValueError, ArithmeticError):
                observation = "invalid_periodic_evidence"
            if isinstance(observation, tuple):
                period_end = source.report_end
                accession = source.filing.accession
                shares = observe_sec_reported_common_shares(
                    source.capture,
                    source.filing,
                    expected_cik=issuer,
                    report_end=period_end,
                    cutoff=cutoff,
                    publicly_observed_by=source.publicly_observed_by,
                )
                balance = observe_sec_reported_balance_facts(
                    source.capture,
                    source.filing,
                    expected_cik=issuer,
                    report_end=period_end,
                    cutoff=cutoff,
                    publicly_observed_by=source.publicly_observed_by,
                )
        result.append(
            SecIssuerFinancialObservations(
                issuer,
                tuple(sorted(symbols)),
                period_end,
                accession,
                observation,
                reported_common_shares=shares,
                reported_balance_facts=balance,
            )
        )
    return tuple(result)
