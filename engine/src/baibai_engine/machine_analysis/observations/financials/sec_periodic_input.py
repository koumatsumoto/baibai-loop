"""固定したEDGARの公開索引と会計期間を、取得から独立して固定する。"""

import json
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from hashlib import sha256

from httpx2 import Headers

from baibai_engine.data_collection.providers.sec_edgar import SecPeriodicSubmissionMetadata
from baibai_engine.data_collection.providers.sec_filing_index import SecIndexDocument
from baibai_engine.machine_analysis.observations.financials.sec_companyfacts import (
    SecFilingWitness,
    SecPublicFilingObservation,
    SecReportedDuration,
    sec_filing_index_url,
)
from baibai_engine.machine_analysis.observations.financials.sec_fiscal_observations import (
    SecFiscalQuarterInput,
    SecFiscalYearInput,
)
from baibai_engine.primitives.sec_companyfacts import SecCompanyFactsCapture


@dataclass(frozen=True, slots=True)
class SecFilingIndexCapture:
    """Original bytes and the capture operator's complete, single-hop HTTP metadata."""

    request_url: str
    response_url: str
    received_at: datetime
    status: int
    complete: bool
    redirected: bool
    body_sha256: str
    body: bytes = field(repr=False)
    headers: tuple[tuple[str, str], ...] = ()


def read_sec_public_filing_index(
    capture: SecFilingIndexCapture,
    *,
    filing: SecFilingWitness | SecPeriodicSubmissionMetadata,
    cutoff: datetime,
    certification_only_primary: str | None = None,
) -> SecPublicFilingObservation | None:
    """Confirm the accession and its report end, not the initial dissemination time."""
    if any(stamp.utcoffset() is None for stamp in (capture.received_at, cutoff)):
        raise ValueError("SEC index receipt and cutoff require timezone offsets")
    observed_at = capture.received_at.astimezone(UTC)
    if observed_at > cutoff.astimezone(UTC):
        return None  # A future receipt provides neither positive nor negative evidence.
    url = sec_filing_index_url(filing.issuer_cik, filing.accession)
    if (
        capture.request_url != url
        or capture.response_url != url
        or capture.complete is not True
        or capture.redirected is not False
    ):
        raise ValueError("SEC filing index requires a complete, single-hop response")
    if type(capture.status) is not int or capture.status != 200:
        raise ValueError("SEC filing index was not received with HTTP 200")
    if type(capture.body) is not bytes or sha256(capture.body).hexdigest() != capture.body_sha256:
        raise ValueError("SEC filing index bytes do not match the receipt's SHA-256")
    if filing.accepted_at.utcoffset() is None or observed_at < filing.accepted_at.astimezone(UTC):
        raise ValueError("SEC public observation is before filing acceptance")
    published_at = filing.published_at if isinstance(filing, SecFilingWitness) else None
    if published_at is not None and (
        published_at.utcoffset() is None or observed_at < published_at.astimezone(UTC)
    ):
        raise ValueError("SEC public observation is before witnessed filing publication")
    headers = Headers(capture.headers)
    length = headers.get("Content-Length")
    transfer = headers.get("Transfer-Encoding")
    if (
        "Content-Range" in headers
        or headers.get("Content-Encoding", "identity").strip().lower() != "identity"
        or (transfer is not None and (transfer.strip().lower() != "chunked" or length is not None))
        or (length is not None and (length.strip().lstrip("0") or "0") != str(len(capture.body)))
    ):
        raise ValueError("incomplete, encoded or inconsistent original response")
    media = headers.get("Content-Type", "text/html").split(";", 1)[0].strip().lower()
    if media not in {"text/html", "application/xhtml+xml"}:
        raise ValueError("unsupported SEC filing index content type")
    text = capture.body.decode("utf-8", errors="replace")
    parser = SecIndexDocument(
        url, collect_certification_documents=certification_only_primary is not None
    )
    parser.feed(text)
    parser.close()
    complete = parser.complete
    if parser.is_native:
        # Explicit outer tags cannot substitute for any part of recognized EDGAR content.
        optional_end = media == "text/html" and "Content-Type" in headers and length is not None
        complete = (complete or optional_end) and parser.native_end(text)
    if not (
        complete
        and parser.has_submission
        and parser.titles == [f"EDGAR Filing Documents for {filing.accession}"]
    ):
        raise ValueError("SEC filing index body is incomplete or identifies another accession")
    if certification_only_primary is not None and not parser.certification_only_documents(
        certification_only_primary
    ):
        return None
    identity = json.dumps([url, observed_at.isoformat(), capture.body_sha256]).encode()
    return SecPublicFilingObservation(
        issuer_cik=filing.issuer_cik,
        accession=filing.accession,
        observed_at=observed_at,
        receipt_id=f"sec-index:{sha256(identity).hexdigest()}",
        index_url=url,
        report_end=parser.report_end(),
    )


type SecComparisonPeriods = tuple[str, SecReportedDuration, date, date] | SecReportedDuration


def pin_sec_fiscal_input(
    capture: SecCompanyFactsCapture,
    filing: SecFilingWitness,
    *,
    current: SecReportedDuration,
    comparison: SecComparisonPeriods,
    public_index: SecPublicFilingObservation | None,
) -> SecFiscalQuarterInput | SecFiscalYearInput:
    """Choose explicit comparable columns of the same filing, without inferring a period."""
    if isinstance(comparison, SecReportedDuration):
        if filing.form != "10-K":
            raise ValueError("annual comparison requires an original 10-K")
        return SecFiscalYearInput(capture, filing, current, comparison, public_index)
    if filing.form not in ("10-Q", "10-Q/A"):
        raise ValueError("quarterly comparison requires 10-Q or 10-Q/A")
    quarter, prior, current_fiscal_start, prior_fiscal_start = comparison
    return SecFiscalQuarterInput(
        capture,
        filing,
        quarter,
        current,
        prior,
        current_fiscal_start,
        prior_fiscal_start,
        public_index,
    )
