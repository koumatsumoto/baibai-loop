"""Select fiscal columns already reported in fixed SEC receipts; never invent dates."""

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal

from baibai_engine.machine_analysis.observations.financials.sec_companyfacts import (
    _REVENUE_CONCEPTS,
    SecCompanyFactsCapture,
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
)
from baibai_engine.machine_analysis.observations.financials.sec_fiscal_observations import (
    SecFiscalQuarterInput,
    SecFiscalYearInput,
)

type SecPeriodicFiling = tuple[SecFilingWitness, SecPublicFilingObservation]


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
    spans = _period_spans(capture, latest, cik=cik, cutoff=asof)
    if filing.form == "10-K":
        columns = _fiscal_years(spans, index.report_end)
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
    annual_spans = _period_spans(capture, previous, cik=cik, cutoff=asof)
    columns = _fiscal_years(annual_spans, previous[1].report_end)
    if columns is None:
        return None
    quarter = _quarter_input(capture, latest, spans, columns[0])
    if quarter is None:
        return None
    return SecFiscalSelection(quarter, _annual_input(capture, previous, columns))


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


def _period_spans(
    capture: SecCompanyFactsCapture,
    evidence: SecPeriodicFiling,
    *,
    cik: str,
    cutoff: datetime,
) -> set[SecReportedDuration]:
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
            return set()
    except (ValueError, ArithmeticError):
        return set()

    # A malformed amount does not erase a verified annual filing's dates.
    # The individual metric readers still determine whether each value is usable.
    operating, supported = _concept_spans(
        source, "OperatingIncomeLoss", require_amount=filing.form != "10-K"
    )
    if filing.form != "10-K":
        return operating
    selected = _fiscal_years(operating, index.report_end)
    if selected is not None and selected[1] is not None:
        return operating

    duration_concepts = (
        *[concept.removeprefix("us-gaap:") for concept in _REVENUE_CONCEPTS],
        "NetCashProvidedByUsedInOperatingActivities",
    )
    alternatives = tuple(
        _concept_spans(source, tag, require_amount=False) for tag in duration_concepts
    )
    if selected is not None:
        current, _ = selected
        # Supplement the known year, never substitute a different current year.
        alternatives = tuple(
            (dates, amounts)
            for dates, amounts in alternatives
            if _year_end_span(dates, index.report_end) == current
        )
        supported = supported | {current}

    # A dated but malformed supplemental row can disagree with a different
    # calendar. It cannot, on its own, establish a new fiscal period.
    dates = operating.union(*(observed for observed, _ in alternatives))
    supported = supported.union(*(amounts for _, amounts in alternatives))
    selected = _fiscal_years(dates, index.report_end)
    if selected is None or selected[0] not in supported:
        return set()
    current, prior = selected
    return {current, prior} if prior is not None and prior in supported else {current}


def _concept_spans(
    source: _PinnedCompanyFacts, tag: str, *, require_amount: bool
) -> tuple[set[SecReportedDuration], set[SecReportedDuration]]:
    """Return verified date spans and those with a numeric USD row."""
    try:
        concept = _object(source.gaap.get(tag), "fiscal period concept")
        rows = _object(concept.get("units"), "fiscal period units").get("USD")
        if not isinstance(rows, list):
            return set(), set()
        dates, numeric = set(), set()
        for raw in rows:
            row = _object(raw, "fiscal period row")
            if row.get("accn") != source.filing.accession:
                continue
            amount = row.get("val")
            valid = type(amount) is int or (type(amount) is Decimal and amount.is_finite())
            if row.get("form") != source.filing.form or (require_amount and not valid):
                return set(), set()
            span = SecReportedDuration(
                _reported_date(row.get("start")), _reported_date(row.get("end"))
            )
            dates.add(span)
            if valid:
                numeric.add(span)
        return dates, numeric
    except (ValueError, ArithmeticError):
        return set(), set()


type _FiscalYears = tuple[SecReportedDuration, SecReportedDuration | None]


def _fiscal_years(spans: set[SecReportedDuration], report_end: date) -> _FiscalYears | None:
    current = _year_end_span(spans, report_end)
    if current is None:
        return None
    return current, _only(_preceding_year_spans(spans, current))


def _year_end_span(spans: set[SecReportedDuration], report_end: date) -> SecReportedDuration | None:
    return _only(
        {span for span in spans if span.fits_regular_fiscal_year and span.end == report_end}
    )


def _preceding_year_spans(
    spans: set[SecReportedDuration], current: SecReportedDuration
) -> set[SecReportedDuration]:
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
    if columns is None or columns[1] is None:
        return None
    filing, index = evidence
    return SecFiscalYearInput(capture, filing, columns[0], columns[1], index)


def _quarter_input(
    capture: SecCompanyFactsCapture,
    evidence: SecPeriodicFiling,
    spans: set[SecReportedDuration],
    preceding_year: SecReportedDuration,
) -> SecFiscalQuarterInput | None:
    filing, index = evidence
    # Adjacency is a predicate on dates present in the filing, not a manufactured span.
    current_ytd = _only(
        {
            span
            for span in spans
            if span.end == index.report_end and (span.start - preceding_year.end).days == 1
        }
    )
    if current_ytd is None:
        return None
    prior_ytds = {
        span.end: span
        for span in spans
        if (
            span.start == preceding_year.start
            and span.end < preceding_year.end
            and 364 <= (current_ytd.end - span.end).days <= 371
        )
    }
    current_quarters = _quarters_ending_at(spans, current_ytd)
    prior_quarters = (
        (span, prior_ytds[span.end])
        for span in spans
        if span.end in prior_ytds and span.fits_regular_quarter
    )
    choices = set()
    for prior, prior_ytd in prior_quarters:
        for current, position in current_quarters:
            if 364 <= (current.start - prior.start).days <= 371 and position == _position(
                prior, prior_ytd
            ):
                choices.add(
                    SecFiscalQuarterInput(
                        capture,
                        filing,
                        position,
                        current,
                        prior,
                        current_ytd.start,
                        prior_ytd.start,
                        index,
                    )
                )
    return _only(choices)


def _quarters_ending_at(
    spans: set[SecReportedDuration], ytd: SecReportedDuration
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
