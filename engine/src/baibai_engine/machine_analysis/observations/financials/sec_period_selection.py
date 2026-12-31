"""Select fiscal columns already reported in fixed SEC receipts; never invent dates."""

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal

from baibai_engine.machine_analysis.observations.financials.sec_companyfacts import (
    _REVENUE_CONCEPTS,
    _TAX_INCLUSIVE_REVENUE,
    SecFilingWitness,
    SecPublicFilingObservation,
    SecReportedDuration,
    _cik,
    _clock,
    _object,
    _pin_companyfacts,
    _PinnedCompanyFacts,
    _quarter_position,
    _reported_date,
    _same_quarter_cadence,
)
from baibai_engine.machine_analysis.observations.financials.sec_fiscal_observations import (
    SecFiscalQuarterInput,
    SecFiscalYearInput,
)
from baibai_engine.primitives.sec_companyfacts import SecCompanyFactsCapture

type SecPeriodicFiling = tuple[SecFilingWitness, SecPublicFilingObservation]
type _Spans = frozenset[SecReportedDuration]
type _FiscalYears = tuple[SecReportedDuration, SecReportedDuration | None]


@dataclass(frozen=True, slots=True)
class _PeriodEvidence:
    """Dates can dispute a calendar even when the amount is unusable."""

    dates: _Spans = frozenset()
    numeric: _Spans = frozenset()


@dataclass(frozen=True, slots=True)
class _QuarterColumns:
    position: str
    current: SecReportedDuration
    prior: SecReportedDuration
    current_ytd: SecReportedDuration
    prior_ytd: SecReportedDuration

    @property
    def spans(self) -> _Spans:
        return frozenset((self.current, self.prior, self.current_ytd, self.prior_ytd))


@dataclass(frozen=True, slots=True)
class SecFiscalSelection:
    periodic: SecFiscalQuarterInput | SecFiscalYearInput
    preceding_year: SecFiscalYearInput | None = None


def select_sec_fiscal_periods(
    capture: SecCompanyFactsCapture,
    filings: Sequence[SecPeriodicFiling],
    *,
    expected_cik: str,
    cutoff: datetime,
) -> SecFiscalSelection | None:
    """Use a public index's report end and a preceding original 10-K as anchors.

    A genuinely missing or ambiguous column leaves that comparison unavailable.
    Do not turn a newer filing of an older period, a transition year or a sole
    standalone quarter into evidence of the current fiscal year's start.
    """
    asof = _clock(cutoff)
    cik = _cik(expected_cik)
    if _clock(capture.received_at) > asof:
        return None
    eligible = tuple(
        (filing, index)
        for filing, index in filings
        if (
            filing.issuer_cik == cik
            and index.issuer_cik == cik
            and filing.accession == index.accession
            and filing.form in {"10-K", "10-Q", "10-Q/A"}
            and _clock(filing.received_at) <= asof
            and _clock(index.observed_at) <= asof
        )
    )
    latest = _latest(eligible)
    if latest is None:
        return None
    filing, index = latest
    if filing.form == "10-K":
        columns = _annual_columns(capture, latest, cik=cik, cutoff=asof)
        annual = _annual_input(capture, latest, columns)
        return SecFiscalSelection(annual) if annual is not None else None

    previous = _latest(
        (witness, public)
        for witness, public in eligible
        if (
            witness.form == "10-K"
            and public.report_end < index.report_end
            and _clock(witness.accepted_at) < _clock(filing.accepted_at)
        )
    )
    if previous is None:
        return None
    columns = _annual_columns(capture, previous, cik=cik, cutoff=asof)
    if columns is None:
        return None
    source = _period_source(capture, latest, cik=cik, cutoff=asof)
    if source is None:
        return None
    quarter = _quarter_columns_for_filing(source, index.report_end, columns[0])
    if quarter is None:
        return None
    return SecFiscalSelection(
        SecFiscalQuarterInput(
            capture,
            filing,
            quarter.position,
            quarter.current,
            quarter.prior,
            quarter.current_ytd.start,
            quarter.prior_ytd.start,
            index,
        ),
        _annual_input(capture, previous, columns),
    )


def _latest(filings: Iterable[SecPeriodicFiling]) -> SecPeriodicFiling | None:
    # A new amendment to an old period must not displace a newer reporting period.
    dated = {
        (index.report_end, _clock(filing.accepted_at), (filing, index)) for filing, index in filings
    }
    if not dated:
        return None
    key = max((end, accepted) for end, accepted, _ in dated)
    return _only({evidence for end, accepted, evidence in dated if (end, accepted) == key})


def _only[T](candidates: set[T]) -> T | None:
    return next(iter(candidates)) if len(candidates) == 1 else None


def _period_source(
    capture: SecCompanyFactsCapture,
    evidence: SecPeriodicFiling,
    *,
    cik: str,
    cutoff: datetime,
) -> _PinnedCompanyFacts | None:
    filing, index = evidence
    try:
        source = _pin_companyfacts(
            capture,
            filing,
            issuer=cik,
            cutoff=cutoff,
            publicly_observed_by=index,
            current_period_end=index.report_end,
        )
        if (
            isinstance(source, str)
            or source.publicly_observed_by is None
            or source.received_at < (source.published_at or source.accepted_at)
        ):
            return None
    except (ValueError, ArithmeticError):
        return None
    return source


def _annual_columns(
    capture: SecCompanyFactsCapture, filing: SecPeriodicFiling, *, cik: str, cutoff: datetime
) -> _FiscalYears | None:
    source = _period_source(capture, filing, cik=cik, cutoff=cutoff)
    if source is None:
        return None
    report_end = filing[1].report_end
    operating = _concept_spans(source, "OperatingIncomeLoss")
    supported = operating.numeric
    selected = _fiscal_years(operating.dates, report_end)
    if selected is not None and selected[1] is not None:
        return selected

    alternatives = (
        *_revenue_spans(source),
        _concept_spans(source, "NetCashProvidedByUsedInOperatingActivities"),
    )
    if selected is not None:
        current, _ = selected
        # Supplement the known year, never substitute a different current year.
        alternatives = tuple(
            evidence
            for evidence in alternatives
            if _year_end_span(evidence.dates, report_end) == current
        )
        supported = supported | {current}

    # A dated but malformed supplemental row can disagree with a different
    # calendar. It cannot, on its own, establish a new fiscal period.
    dates = operating.dates.union(*(evidence.dates for evidence in alternatives))
    supported = supported.union(*(evidence.numeric for evidence in alternatives))
    selected = _fiscal_years(dates, report_end)
    if selected is None or selected[0] not in supported:
        return None
    current, prior = selected
    return current, prior if prior is not None and prior in supported else None


def _quarter_columns_for_filing(
    source: _PinnedCompanyFacts, report_end: date, preceding_year: SecReportedDuration
) -> _QuarterColumns | None:
    operating = _concept_spans(source, "OperatingIncomeLoss")
    primary = _quarter_columns(operating.dates, report_end, preceding_year)
    if primary is not None and primary.spans <= operating.numeric:
        return primary

    alternatives = _revenue_spans(source)
    if not any(evidence.dates for evidence in alternatives):
        # Dates can establish the quarter even if the tax-inclusive amounts fail
        # independent reconciliation. Never augment a partial sales concept.
        alternatives = (_concept_spans(source, _TAX_INCLUSIVE_REVENUE.removeprefix("us-gaap:")),)
    dates = operating.dates.union(*(evidence.dates for evidence in alternatives))
    candidate = _quarter_columns(dates, report_end, preceding_year)
    if candidate is None:
        return None
    if _prior_ytd_spans(dates, candidate.current_ytd, preceding_year) != {candidate.prior_ytd}:
        return None
    # A conflicting standalone date can be known even when pairing it with
    # the candidate's other column would place it outside the year-over-year window.
    for reported, ytd in (
        (candidate.current, candidate.current_ytd),
        (candidate.prior, candidate.prior_ytd),
    ):
        if any(
            span != reported and position == candidate.position
            for span, position in _quarters_ending_at(dates, ytd)
        ):
            return None
    # Conflicting dated claims veto selection. Positive evidence must still come
    # from one concept's reported quarter and YTD columns, not their union.
    required = candidate.spans
    return candidate if any(required <= evidence.numeric for evidence in alternatives) else None


def _revenue_spans(source: _PinnedCompanyFacts) -> tuple[_PeriodEvidence, ...]:
    return tuple(
        _concept_spans(source, name.removeprefix("us-gaap:")) for name in _REVENUE_CONCEPTS
    )


def _concept_spans(source: _PinnedCompanyFacts, tag: str) -> _PeriodEvidence:
    """Read same-accession US GAAP USD dates; individual readers settle the amounts."""
    try:
        concept = _object(source.gaap.get(tag), "fiscal period concept")
        rows = _object(concept.get("units"), "fiscal period units").get("USD")
        if not isinstance(rows, list):
            return _PeriodEvidence()
        dates, numeric = set(), set()
        for raw in rows:
            row = _object(raw, "fiscal period row")
            if row.get("accn") != source.filing.accession:
                continue
            amount = row.get("val")
            valid = type(amount) is int or (type(amount) is Decimal and amount.is_finite())
            if row.get("form") != source.filing.form:
                return _PeriodEvidence()
            span = SecReportedDuration(
                _reported_date(row.get("start")), _reported_date(row.get("end"))
            )
            dates.add(span)
            if valid:
                numeric.add(span)
        return _PeriodEvidence(frozenset(dates), frozenset(numeric))
    except (ValueError, ArithmeticError):
        return _PeriodEvidence()


def _fiscal_years(spans: _Spans, report_end: date) -> _FiscalYears | None:
    current = _year_end_span(spans, report_end)
    if current is None:
        return None
    return current, _only(_preceding_year_spans(spans, current))


def _year_end_span(spans: _Spans, report_end: date) -> SecReportedDuration | None:
    return _only(
        {span for span in spans if span.fits_regular_fiscal_year and span.end == report_end}
    )


def _preceding_year_spans(spans: _Spans, current: SecReportedDuration) -> set[SecReportedDuration]:
    return {
        span
        for span in spans
        if span.fits_regular_fiscal_year and (current.start - span.end).days == 1
    }


def _annual_input(
    capture: SecCompanyFactsCapture,
    evidence: SecPeriodicFiling,
    columns: _FiscalYears | None,
) -> SecFiscalYearInput | None:
    if columns is None:
        return None
    filing, index = evidence
    return SecFiscalYearInput(capture, filing, columns[0], columns[1], index)


def _quarter_columns(
    spans: _Spans,
    report_end: date,
    preceding_year: SecReportedDuration,
) -> _QuarterColumns | None:
    # Adjacency is a predicate on dates present in the filing, not a manufactured span.
    current_ytd = _only(
        {
            span
            for span in spans
            if span.end == report_end and (span.start - preceding_year.end).days == 1
        }
    )
    if current_ytd is None:
        return None
    prior_ytds = {span.end: span for span in _prior_ytd_spans(spans, current_ytd, preceding_year)}
    current_quarters = _quarters_ending_at(spans, current_ytd)
    prior_quarters = (
        (span, prior_ytds[span.end])
        for span in spans
        if span.end in prior_ytds and span.fits_regular_quarter
    )
    choices = set()
    for prior, prior_ytd in prior_quarters:
        for current, position in current_quarters:
            if not _same_quarter_cadence(
                current, prior, fiscal_year_days=(current_ytd.start - prior_ytd.start).days
            ):
                continue
            if 364 <= (current.start - prior.start).days <= 371 and position == _position(
                prior, prior_ytd
            ):
                choices.add(_QuarterColumns(position, current, prior, current_ytd, prior_ytd))
    return _only(choices)


def _prior_ytd_spans(
    spans: _Spans, current_ytd: SecReportedDuration, preceding_year: SecReportedDuration
) -> set[SecReportedDuration]:
    return {
        span
        for span in spans
        if span.start == preceding_year.start
        and span.end < preceding_year.end
        and 364 <= (current_ytd.end - span.end).days <= 371
    }


def _quarters_ending_at(
    spans: _Spans, ytd: SecReportedDuration
) -> tuple[tuple[SecReportedDuration, str], ...]:
    return tuple(
        (span, position)
        for span in spans
        if span.end == ytd.end and (position := _position(span, ytd)) is not None
    )


def _position(span: SecReportedDuration, ytd: SecReportedDuration) -> str | None:
    try:
        return _quarter_position(span, ytd)
    except ValueError:
        return None
