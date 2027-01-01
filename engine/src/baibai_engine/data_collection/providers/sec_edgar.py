"""Capture one public SEC EDGAR JSON response without filing or price interpretation."""

from __future__ import annotations

import json
import re
from collections import Counter
from collections.abc import Callable
from contextlib import closing, suppress
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime
from decimal import Decimal
from functools import cached_property
from hashlib import sha256
from typing import Literal
from uuid import UUID

from httpx2 import BaseTransport, Request, Response, StreamError, TransportError

from baibai_engine.data_collection.provider_contracts import SEC_ORIGINAL_MAX_BYTES
from baibai_engine.primitives.json import canonical_json
from baibai_engine.primitives.sec_companyfacts import SecCompanyFactsCapture

_ACCEPT = "application/json"
_ENCODING = "identity"
_TIMEOUT = {"connect": 10.0, "read": 20.0, "write": 10.0, "pool": 10.0}
_CONTACT = re.compile(
    r"[A-Za-z0-9_+%\-]+(?:\.[A-Za-z0-9_+%\-]+)*@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+"
)
_CORE_RECENT_COLUMNS = {"accessionNumber", "form", "acceptanceDateTime"}
_PERIODIC_COLUMNS = (
    "accessionNumber",
    "form",
    "acceptanceDateTime",
    "reportDate",
    "primaryDocument",
)
_ACCESSION = re.compile(r"[0-9]{10}-[0-9]{2}-[0-9]{6}")
SEC_TICKER_EXCHANGE_URL = "https://www.sec.gov/files/company_tickers_exchange.json"
_REPRESENTATION_HEADERS = {
    "content-type",
    "content-length",
    "content-encoding",
    "content-range",
    "transfer-encoding",
}

type SecEdgarEndpoint = Literal["submissions", "companyfacts"]
type _TransferFailure = Literal[
    "incomplete_transfer",
    "body_limit",
    "unexpected_response_scope",
    "invalid_response",
    "partial_content",
    "http_status",
    "unsupported_content_encoding",
]
type SecEdgarState = _TransferFailure | Literal["received", "invalid_envelope", "issuer_mismatch"]


@dataclass(frozen=True, slots=True)
class _SecWire:
    body: bytes = field(repr=False)
    received_at: datetime
    status_code: int
    transfer_failure: _TransferFailure | None
    headers: tuple[tuple[str, str], ...]


@dataclass(frozen=True, slots=True)
class SecEdgarQuery:
    """One CIK-specific document; submissions never includes its linked archives."""

    endpoint: SecEdgarEndpoint
    cik: str

    def __post_init__(self) -> None:
        endpoint: object = self.endpoint
        if type(endpoint) is not str or endpoint not in ("submissions", "companyfacts"):
            raise ValueError("unsupported public SEC endpoint")
        candidate: object = self.cik
        if type(candidate) is not str or (cik := _cik(candidate)) is None:
            raise ValueError("SEC request requires a positive ASCII CIK of up to ten digits")
        object.__setattr__(self, "cik", cik)

    @property
    def url(self) -> str:
        path = "submissions" if self.endpoint == "submissions" else "api/xbrl/companyfacts"
        return f"https://data.sec.gov/{path}/CIK{self.cik}.json"

    @property
    def request_id(self) -> str:
        return _identity(["sec-edgar-request-v1", "GET", self.url, _ACCEPT, _ENCODING])


@dataclass(frozen=True, slots=True)
class _SubmissionLabels:
    state: SecEdgarState
    tickers: tuple[str, ...] | None = None
    exchanges: tuple[str, ...] = ()
    sic: str | None = None


@dataclass(frozen=True)
class SecEdgarReceipt:
    """Original received bytes (a prefix on transfer failure), not a filing or public-time proof."""

    request: SecEdgarQuery
    attempt_id: UUID
    received_at: datetime
    status_code: int
    body: bytes = field(repr=False)
    state: SecEdgarState
    older_submissions_advertised: bool | None
    _transfer_failure: _TransferFailure | None = field(repr=False)
    body_sha256: str = field(init=False)
    receipt_id: str = field(init=False)

    def __post_init__(self) -> None:
        digest = sha256(self.body).hexdigest()
        object.__setattr__(self, "body_sha256", digest)
        identity = _identity(
            [
                "sec-edgar-receipt-v1",
                self.request.request_id,
                self.attempt_id.hex,
                self.received_at.isoformat(),
                self.status_code,
                self._transfer_failure,
                digest,
            ]
        )
        object.__setattr__(self, "receipt_id", f"sec-edgar:{identity}")

    @cached_property
    def _companyfacts_capture(self) -> SecCompanyFactsCapture:
        # Retain one decoded document only with this exact Company's original receipt.
        # Submissions continue to keep only the small label witness when reused.
        return SecCompanyFactsCapture(
            self.receipt_id, self.received_at, self.body_sha256, self.body
        )

    def companyfacts_capture(self) -> SecCompanyFactsCapture:
        """Return the same verified original, not caller-supplied decoded facts."""
        if (
            self.request.endpoint != "companyfacts"
            or self.state != "received"
            or type(self.status_code) is not int
            or self.status_code != 200
            or self._transfer_failure is not None
            or self.received_at.utcoffset() is None
            or _companyfacts_state(self) != "received"
        ):
            raise ValueError("invalid SEC CompanyFacts receipt")
        return self._companyfacts_capture

    @cached_property
    def _submission_labels(self) -> _SubmissionLabels:
        # Share class and SIC lookups without retaining the expanded filing history.
        payload = _read_payload(self.body)
        state, _ = _payload_state(self.request, payload)
        if state != "received" or payload is None:
            return _SubmissionLabels(state)
        tickers = payload.get("tickers")
        exchanges = payload.get("exchanges")
        sic = payload.get("sic")
        return _SubmissionLabels(
            state,
            tuple(tickers)
            if isinstance(tickers, list)
            and all(type(t) is str and t and t == t.strip() for t in tickers)
            and len(set(tickers)) == len(tickers)
            else None,
            tuple(e for e in exchanges if isinstance(e, str))
            if isinstance(exchanges, list)
            else (),
            sic if isinstance(sic, str) else None,
        )


@dataclass(frozen=True, slots=True)
class SecTickerExchangeReceipt:
    """The dated EDGAR search directory, not authoritative for listing status or product type."""

    attempt_id: UUID
    received_at: datetime
    status_code: int
    body: bytes = field(repr=False)
    transfer_failure: _TransferFailure | None

    @property
    def body_sha256(self) -> str:
        return sha256(self.body).hexdigest()


@dataclass(frozen=True, slots=True)
class SecTickerExchangeRow:
    issuer_cik: str
    ticker: str
    exchange: str
    json_pointer: str


def read_sec_ticker_exchange(
    receipt: SecTickerExchangeReceipt, *, cutoff: datetime
) -> tuple[SecTickerExchangeRow, ...] | Literal["not_yet_received", "invalid_directory"]:
    """Read explicitly paired native ticker/exchange rows; blank exchanges prove neither."""
    if any(stamp.utcoffset() is None for stamp in (receipt.received_at, cutoff)):
        raise ValueError("SEC directory clocks require a timezone offset")
    if receipt.received_at.astimezone(UTC) > cutoff.astimezone(UTC):
        return "not_yet_received"
    if receipt.transfer_failure is not None or receipt.status_code != 200:
        return "invalid_directory"
    payload = _read_payload(receipt.body)
    if (
        payload is None
        or payload.get("fields") != ["cik", "name", "ticker", "exchange"]
        or not isinstance(rows := payload.get("data"), list)
        or not rows
    ):
        return "invalid_directory"
    result = []
    for index, row in enumerate(rows):
        if not isinstance(row, list) or len(row) != 4:
            return "invalid_directory"
        raw_cik, _, ticker, exchange = row
        cik = _cik(raw_cik)
        if (
            cik is None
            or not isinstance(ticker, str)
            or not ticker
            or ticker != ticker.strip()
            or (exchange is not None and not isinstance(exchange, str))
        ):
            return "invalid_directory"
        # Preserve unknown venues for symbol ambiguity, never as a venue match.
        result.append(SecTickerExchangeRow(cik, ticker, exchange or "", f"/data/{index}"))
    return tuple(result)


@dataclass(frozen=True, slots=True)
class SecReportedTicker:
    """One literal ticker the SEC reported for this issuer at receipt, not listing history."""

    symbol: str
    issuer_cik: str
    receipt_id: str
    body_sha256: str
    received_at: datetime
    ticker_pointer: str

    @property
    def identity_ref(self) -> str:
        return f"{self.receipt_id}#{self.ticker_pointer}"


type SecReportedTickerResult = (
    SecReportedTicker
    | Literal[
        "not_yet_received",
        "unusable_submissions_receipt",
        "issuer_mismatch",
        "ticker_list_unverified",
        "ticker_not_reported",
        "exchange_not_reported",
    ]
)


def observe_reported_ticker(
    receipt: SecEdgarReceipt,
    *,
    symbol: str,
    expected_cik: str,
    cutoff: datetime,
    expected_exchange: str | None = None,
) -> SecReportedTickerResult:
    """Require successful, fixed Submissions evidence before joining a quote label to a CIK.

    This proves only the native current association as observed, not the listing
    exchange, share-class title or an effective interval for historical bars.
    Incomplete SEC coverage cannot prove a symbol does not exist.
    """
    expected = SecEdgarQuery("submissions", expected_cik)
    if type(symbol) is not str or not symbol or symbol != symbol.strip():
        raise ValueError("SEC ticker association requires an exact symbol label")
    if cutoff.utcoffset() is None or receipt.received_at.utcoffset() is None:
        raise ValueError("SEC ticker association clocks require a timezone offset")
    received_at = receipt.received_at.astimezone(UTC)
    if received_at > cutoff.astimezone(UTC):
        return "not_yet_received"
    if receipt.request.endpoint != "submissions":
        return "unusable_submissions_receipt"
    if receipt.request.cik != expected.cik or receipt.state == "issuer_mismatch":
        return "issuer_mismatch"
    if (
        receipt.state != "received"
        or receipt._transfer_failure is not None
        or type(receipt.status_code) is not int
        or receipt.status_code != 200
        or type(receipt.body) is not bytes
    ):
        return "unusable_submissions_receipt"

    labels = receipt._submission_labels
    if labels.state == "issuer_mismatch":
        return "issuer_mismatch"
    if labels.state != "received":
        return "unusable_submissions_receipt"
    tickers = labels.tickers
    if tickers is None:
        return "ticker_list_unverified"
    if symbol not in tickers:
        return "ticker_not_reported"
    # These are issuer-level labels. Do not pair two independent arrays by position.
    if expected_exchange is not None and not any(
        exchange.casefold() == expected_exchange.casefold() for exchange in labels.exchanges
    ):
        return "exchange_not_reported"
    return SecReportedTicker(
        symbol,
        expected.cik,
        receipt.receipt_id,
        receipt.body_sha256,
        received_at,
        f"/tickers/{tickers.index(symbol)}",
    )


def sec_user_agent(contact_email: str) -> str:
    if (
        type(contact_email) is not str
        or len(contact_email) > 254
        or not _CONTACT.fullmatch(contact_email)
    ):
        raise ValueError("SEC fair access requires a declared contact email")
    return f"Baibai Loop {contact_email}"


def restore_sec_edgar_receipt(
    query: SecEdgarQuery,
    *,
    received_at: datetime,
    attempt_id: UUID,
    receipt_id: str,
    body: bytes,
) -> SecEdgarReceipt:
    """Re-validate complete native JSON and the immutable original receipt identity."""
    if received_at.utcoffset() is None or attempt_id.int == 0:
        raise ValueError("invalid saved SEC receipt clock or attempt")
    receipt = _complete_json_receipt(query, attempt_id, received_at, 200, body)
    if receipt.state != "received" or receipt.receipt_id != receipt_id:
        raise ValueError("saved SEC receipt differs from the original JSON identity")
    return receipt


@dataclass(frozen=True, slots=True)
class SecPeriodicSubmissionMetadata:
    """An observed filing row, not proof of publication or of amended financial statements."""

    issuer_cik: str
    accession: str
    form: Literal["10-K", "10-K/A", "10-Q", "10-Q/A"]
    accepted_at: datetime
    report_end: date
    primary_document: str
    received_at: datetime
    receipt_id: str


def read_sec_periodic_submission_metadata(
    receipt: SecEdgarReceipt, accession: str, *, cutoff: datetime
) -> SecPeriodicSubmissionMetadata | None:
    """Retain a native periodic row, including annual amendments, for separate review."""
    recent = _admitted_recent_submissions(receipt, cutoff=cutoff)
    if recent is None or not recent.keys() >= set(_PERIODIC_COLUMNS):
        return None
    matches = [
        (form, accepted, end, document)
        for candidate, form, accepted, end, document in zip(
            *(recent[key] for key in _PERIODIC_COLUMNS), strict=True
        )
        if candidate == accession
    ]
    return _periodic_submission(receipt, accession, *matches[0]) if len(matches) == 1 else None


def read_sec_periodic_submissions(
    receipt: SecEdgarReceipt, *, cutoff: datetime
) -> dict[str, SecPeriodicSubmissionMetadata]:
    """Read unique periodic rows from this fixed recent response, never its linked files."""
    recent, counts = _indexed_submissions(receipt, cutoff=cutoff)
    return _periodic_rows(receipt, recent, counts)


def _indexed_submissions(
    receipt: SecEdgarReceipt, *, cutoff: datetime
) -> tuple[dict[str, list[object]], Counter[str]]:
    recent = _admitted_recent_submissions(receipt, cutoff=cutoff)
    if recent is None or "reportDate" not in recent:
        return {}, Counter()
    # An accession can conflict with a nonperiodic row, even without a primary document.
    return recent, Counter(value for value in recent["accessionNumber"] if isinstance(value, str))


def _periodic_rows(
    receipt: SecEdgarReceipt, recent: dict[str, list[object]], counts: Counter[str]
) -> dict[str, SecPeriodicSubmissionMetadata]:
    if "primaryDocument" not in recent:
        return {}
    rows = {}
    for accession, form, accepted, end, document in zip(
        *(recent[key] for key in _PERIODIC_COLUMNS), strict=True
    ):
        if (
            isinstance(accession, str)
            and counts[accession] == 1
            and (row := _periodic_submission(receipt, accession, form, accepted, end, document))
            is not None
        ):
            rows[accession] = row
    return rows


def _periodic_submission(
    receipt: SecEdgarReceipt,
    accession: str,
    form: object,
    accepted: object,
    end: object,
    document: object,
) -> SecPeriodicSubmissionMetadata | None:
    match form:
        case "10-K" | "10-K/A" | "10-Q" | "10-Q/A" as periodic:
            if (
                not _ACCESSION.fullmatch(accession)
                or not isinstance(document, str)
                or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,199}\.html?", document) is None
            ):
                return None
            period = _native_period_times(accepted, end, received_at=receipt.received_at)
            if period is None:
                return None
            accepted_at, report_end = period
            return SecPeriodicSubmissionMetadata(
                receipt.request.cik,
                accession,
                periodic,
                accepted_at,
                report_end,
                document,
                receipt.received_at.astimezone(UTC),
                receipt.receipt_id,
            )
        case _:
            return None


@dataclass(frozen=True, slots=True)
class SecAnnualAmendment:
    accession: str
    report_end: date
    accepted_at: datetime
    metadata: SecPeriodicSubmissionMetadata | None


@dataclass(frozen=True, slots=True)
class SecFinancialFilings:
    periodic: dict[str, SecPeriodicSubmissionMetadata]
    amended_annual_ends: frozenset[date]
    quarter_amendments: frozenset[tuple[datetime, date]]
    annual_amendments: frozenset[SecAnnualAmendment]
    filing_dates: dict[str, date]
    accession_metadata: dict[str, SecPeriodicSubmissionMetadata | None]


def read_sec_financial_filings(
    receipt: SecEdgarReceipt, *, cutoff: datetime
) -> SecFinancialFilings:
    """Decode one current Submissions original for the financial evaluation.

    A dated amendment can supersede an original before its document can be opened.
    Only the separately selectable rows can supply financial statements.
    """
    recent, counts = _indexed_submissions(receipt, cutoff=cutoff)
    rows = _periodic_rows(receipt, recent, counts)
    filings = {accession: row for accession, row in rows.items() if row.form != "10-K/A"}
    annual, quarters = _amendments(receipt, recent, counts, rows)
    filing_dates = {}
    dates = recent.get("filingDate", [])
    accessions = recent.get("accessionNumber", [])
    if len(dates) != len(accessions):
        dates = []
        accessions = []
    for accession, raw in zip(accessions, dates, strict=True):
        if isinstance(accession, str) and accession in rows and isinstance(raw, str):
            try:
                filed = date.fromisoformat(raw)
            except ValueError:
                continue
            if filed.isoformat() == raw:
                filing_dates[accession] = filed
    return SecFinancialFilings(
        filings,
        frozenset(row.report_end for row in annual),
        quarters,
        annual,
        filing_dates,
        {accession: rows.get(accession) for accession in counts},
    )


def _amendments(
    receipt: SecEdgarReceipt,
    recent: dict[str, list[object]],
    counts: Counter[str],
    rows: dict[str, SecPeriodicSubmissionMetadata],
) -> tuple[frozenset[SecAnnualAmendment], frozenset[tuple[datetime, date]]]:
    if not recent:
        return frozenset(), frozenset()
    columns = ("accessionNumber", "form", "acceptanceDateTime", "reportDate")
    ends = set()
    quarters = set()
    for accession, form, accepted, end in zip(*(recent[key] for key in columns), strict=True):
        if (
            form in ("10-K/A", "10-Q/A")
            and isinstance(accession, str)
            and _ACCESSION.fullmatch(accession)
            and (period := _native_period_times(accepted, end, received_at=receipt.received_at))
            is not None
        ):
            if form == "10-K/A":
                ends.add(SecAnnualAmendment(accession, period[1], period[0], rows.get(accession)))
            elif counts[accession] == 1:
                quarters.add(period)
    return frozenset(ends), frozenset(quarters)


def _admitted_recent_submissions(
    receipt: SecEdgarReceipt, *, cutoff: datetime
) -> dict[str, list[object]] | None:
    if cutoff.utcoffset() is None or receipt.received_at.utcoffset() is None:
        raise ValueError("SEC Submissions clocks require a timezone offset")
    if (
        receipt.request.endpoint != "submissions"
        or receipt.state != "received"
        or receipt.status_code != 200
        or receipt._transfer_failure is not None
        or receipt.received_at.astimezone(UTC) > cutoff.astimezone(UTC)
    ):
        return None
    payload = _read_payload(receipt.body)
    state, _ = _payload_state(receipt.request, payload)
    if payload is None or state != "received":
        return None
    filings = payload.get("filings")
    recent = filings.get("recent") if isinstance(filings, dict) else None
    if not isinstance(recent, dict):
        return None
    return {key: column for key, column in recent.items() if isinstance(column, list)}


def _native_period_times(
    accepted: object, end: object, *, received_at: datetime
) -> tuple[datetime, date] | None:
    if not isinstance(accepted, str) or not isinstance(end, str):
        return None
    try:
        stamp = datetime.fromisoformat(accepted)
        report_end = date.fromisoformat(end)
    except ValueError:
        return None
    if (
        stamp.utcoffset() is None
        or stamp.astimezone(UTC) > received_at.astimezone(UTC)
        or report_end.isoformat() != end
        or report_end > stamp.date()
    ):
        return None
    return stamp.astimezone(UTC), report_end


@dataclass(frozen=True, slots=True)
class SecYearEndReleaseLead:
    """One Item 2.02 lead from the already retained issuer Submissions."""

    issuer_cik: str
    accession: str
    accepted_at: datetime
    report_date: date
    received_at: datetime


def read_sec_year_end_release_lead(
    receipt: SecEdgarReceipt,
    annual: SecPeriodicSubmissionMetadata,
    *,
    cutoff: datetime,
    has_complete_quarter: bool,
) -> tuple[SecYearEndReleaseLead, date] | None:
    """Use only one unambiguous release for the selected latest original 10-K."""
    if has_complete_quarter or annual.form != "10-K" or receipt.request.cik != annual.issuer_cik:
        return None
    if cutoff.utcoffset() is None or max(annual.received_at, annual.accepted_at) > cutoff:
        return None
    filings = read_sec_financial_filings(receipt, cutoff=cutoff)
    if annual.report_end in filings.amended_annual_ends:
        return None
    if not _same_latest_annual(filings, annual):
        return None
    prior_ends = {
        row.report_end
        for row in filings.periodic.values()
        if row.form == "10-K" and 364 <= (annual.report_end - row.report_end).days <= 371
    }
    if len(prior_ends) != 1:
        return None
    prior_end = next(iter(prior_ends))
    if prior_end in filings.amended_annual_ends:
        return None

    recent, counts = _indexed_submissions(receipt, cutoff=cutoff)
    columns = ("accessionNumber", "form", "acceptanceDateTime", "reportDate", "items")
    if not recent.keys() >= set(columns) or len({len(recent[key]) for key in columns}) != 1:
        return None
    candidates: list[SecYearEndReleaseLead] = []
    for accession, form, accepted, report_date, items in zip(
        *(recent[key] for key in columns), strict=True
    ):
        if (
            form not in ("8-K", "8-K/A")
            or not isinstance(items, str)
            or "2.02" not in {item.strip() for item in items.split(",")}
        ):
            continue
        times = _native_period_times(accepted, report_date, received_at=receipt.received_at)
        if times is None:
            continue
        accepted_at, report_day = times
        if not annual.report_end < report_day <= annual.accepted_at.date():
            continue
        if form == "8-K/A":
            return None
        if accepted_at > annual.accepted_at:
            continue
        if (
            not isinstance(accession, str)
            or counts[accession] != 1
            or not _ACCESSION.fullmatch(accession)
        ):
            return None
        candidates.append(
            SecYearEndReleaseLead(
                annual.issuer_cik, accession, accepted_at, report_day, receipt.received_at
            )
        )
    return (candidates[0], prior_end) if len(candidates) == 1 else None


def _same_latest_annual(
    filings: SecFinancialFilings, annual: SecPeriodicSubmissionMetadata
) -> bool:
    # A newer Q or same-period competing original makes this no longer the only annual candidate.
    latest_end = max((row.report_end for row in filings.periodic.values()), default=None)
    if annual.report_end != latest_end:
        return False
    return [
        (row.form, row.accession, row.accepted_at)
        for row in filings.periodic.values()
        if row.report_end == latest_end
    ] == [("10-K", annual.accession, annual.accepted_at)]


def capture_sec_edgar(
    query: SecEdgarQuery,
    *,
    transport: BaseTransport,
    contact_email: str,
    attempt_id: UUID,
    clock: Callable[[], datetime],
) -> SecEdgarReceipt | Literal["transport_error"]:
    """Perform one authorized GET through a caller-owned single-hop streaming transport.

    Caller supplies a fresh attempt ID per actual request and the actual receipt clock.
    SEC fair-access limits must be enforced across live callers, not by this one request.
    A desktop or browser session, filing credentials, retries and redirects are not used.
    """
    if type(query) is not SecEdgarQuery:
        raise ValueError("public SEC capture requires a validated SEC query")
    wire = _capture_sec_response(
        query.url,
        transport=transport,
        contact_email=contact_email,
        attempt_id=attempt_id,
        clock=clock,
    )
    if isinstance(wire, str):
        return wire
    transfer_failure = wire.transfer_failure
    if transfer_failure is None:
        return _complete_json_receipt(
            query, attempt_id, wire.received_at, wire.status_code, wire.body
        )
    return SecEdgarReceipt(
        request=query,
        attempt_id=attempt_id,
        received_at=wire.received_at,
        status_code=wire.status_code,
        body=wire.body,
        state=transfer_failure,
        older_submissions_advertised=None,
        _transfer_failure=transfer_failure,
    )


def capture_sec_ticker_exchange(
    *,
    transport: BaseTransport,
    contact_email: str,
    attempt_id: UUID,
    clock: Callable[[], datetime],
) -> SecTickerExchangeReceipt | Literal["transport_error"]:
    """GET the fixed SEC directory once under the same caller-owned fair-access limit."""
    wire = _capture_sec_response(
        SEC_TICKER_EXCHANGE_URL,
        transport=transport,
        contact_email=contact_email,
        attempt_id=attempt_id,
        clock=clock,
    )
    if isinstance(wire, str):
        return wire
    return SecTickerExchangeReceipt(
        attempt_id, wire.received_at, wire.status_code, wire.body, wire.transfer_failure
    )


def _capture_sec_response(
    url: str,
    *,
    transport: BaseTransport,
    contact_email: str,
    attempt_id: UUID,
    clock: Callable[[], datetime],
    accept: str = _ACCEPT,
    response_media: frozenset[str] | None = None,
) -> _SecWire | Literal["transport_error"]:
    user_agent = sec_user_agent(contact_email)
    if type(attempt_id) is not UUID or attempt_id.int == 0:
        raise ValueError("SEC capture requires a nonzero attempt UUID")
    request = Request(
        "GET",
        url,
        headers={
            "Accept": accept,
            "Accept-Encoding": _ENCODING,
            "User-Agent": user_agent,
        },
        extensions={"timeout": dict(_TIMEOUT)},
    )
    # Dispatch at the transport layer: no redirect, cookie, auth or proxy client policies.
    try:
        response = transport.handle_request(request)
    except (OSError, TransportError):
        return "transport_error"
    with closing(response):
        body, stopped = _read_raw(response)
        received_at = clock()
        if type(received_at) is not datetime or received_at.utcoffset() is None:
            raise ValueError("SEC receipt time must have a timezone offset")
        transfer_failure = _transfer_failure(
            response,
            request,
            url,
            body,
            stopped,
            response_media=response_media or frozenset({accept}),
        )
        return _SecWire(
            body,
            received_at.astimezone(UTC),
            response.status_code,
            transfer_failure,
            tuple(
                pair
                for pair in response.headers.multi_items()
                if pair[0] in _REPRESENTATION_HEADERS
            ),
        )


def _read_raw(response: Response) -> tuple[bytes, _TransferFailure | None]:
    # A pre-buffered Response may contain content-decoded bytes. Do not call .content.
    if response.is_stream_consumed or response.is_closed:
        return b"", "invalid_response"
    body = bytearray()
    try:
        for chunk in response.iter_raw():
            space = SEC_ORIGINAL_MAX_BYTES - len(body)
            if len(chunk) > space:
                body.extend(chunk[:space])
                # Close while the raw iterator is still held, not from its finalizer.
                with suppress(OSError, StreamError, TransportError):
                    response.close()
                return bytes(body), "body_limit"
            body.extend(chunk)
    except (OSError, StreamError, TransportError):
        return bytes(body), "incomplete_transfer"
    return bytes(body), None


def _transfer_failure(
    response: Response,
    sent: Request,
    url: str,
    body: bytes,
    stopped: _TransferFailure | None,
    *,
    response_media: frozenset[str],
) -> _TransferFailure | None:
    try:
        reported = response.request
    except RuntimeError:
        reported = sent  # Native BaseTransport returns the single request's response.
    if any(req.method != "GET" or str(req.url) != url for req in (sent, reported)):
        return "unexpected_response_scope"
    if stopped is not None:
        return stopped
    status = response.status_code
    if type(status) is not int or not 100 <= status <= 599:
        return "invalid_response"
    if status == 206:
        return "partial_content"
    if status != 200:
        return "http_status"
    if "Content-Range" in response.headers:
        return "partial_content"
    length = response.headers.get("Content-Length")
    transfer_encoding = response.headers.get("Transfer-Encoding")
    if transfer_encoding is not None and (
        length is not None or transfer_encoding.strip().lower() != "chunked"
    ):
        return "invalid_response"
    if length is not None:
        length = length.strip()
        if not re.fullmatch(r"[0-9]+", length):
            return "invalid_response"
        if (length.lstrip("0") or "0") != str(len(body)):
            return "partial_content"
    if response.headers.get("Content-Encoding", _ENCODING).strip().lower() != _ENCODING:
        return "unsupported_content_encoding"
    media = response.headers.get("Content-Type")
    if media is not None and media.split(";", 1)[0].strip().lower() not in response_media:
        return "invalid_response"
    return None


def _complete_json_receipt(
    query: SecEdgarQuery, attempt_id: UUID, received_at: datetime, status_code: int, body: bytes
) -> SecEdgarReceipt:
    if query.endpoint == "companyfacts":
        # The receipt identity is independent of its envelope interpretation. Build
        # it once so that the verified body belongs to the exact receipt returned.
        receipt = SecEdgarReceipt(
            query, attempt_id, received_at, status_code, body, "received", None, None
        )
        state = _companyfacts_state(receipt)
        return receipt if state == "received" else replace(receipt, state=state)
    state, older = _payload_state(query, _read_payload(body))
    return SecEdgarReceipt(query, attempt_id, received_at, status_code, body, state, older, None)


def _companyfacts_state(receipt: SecEdgarReceipt) -> SecEdgarState:
    try:
        document = receipt._companyfacts_capture._document
    except (ArithmeticError, RecursionError, ValueError):
        document = None
    state, _ = _payload_state(receipt.request, document)
    return state


def _read_payload(body: bytes) -> dict[str, object] | None:
    try:
        payload: object = json.loads(
            body.decode("utf-8"),
            object_pairs_hook=_unique_object,
            parse_float=Decimal,
            parse_constant=_invalid_constant,
        )
    except (ArithmeticError, RecursionError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def _payload_state(
    query: SecEdgarQuery, payload: dict[str, object] | None
) -> tuple[SecEdgarState, bool | None]:
    if payload is None or (cik := _cik(payload.get("cik"))) is None:
        return "invalid_envelope", None
    if cik != query.cik:
        return "issuer_mismatch", None
    if query.endpoint == "companyfacts":
        return ("received" if isinstance(payload.get("facts"), dict) else "invalid_envelope"), None
    filings = payload.get("filings")
    if not isinstance(filings, dict):
        return "invalid_envelope", None
    recent, files = filings.get("recent"), filings.get("files")
    if not isinstance(recent, dict) or not recent.keys() >= _CORE_RECENT_COLUMNS:
        return "invalid_envelope", None
    accessions = recent["accessionNumber"]
    if not isinstance(accessions, list) or any(
        not isinstance(column, list) or len(column) != len(accessions) for column in recent.values()
    ):
        return "invalid_envelope", None
    if not isinstance(files, list) or any(
        not isinstance(item, dict) or type(item.get("name")) is not str or not item["name"].strip()
        for item in files
    ):
        return "invalid_envelope", None
    return "received", bool(files)


def _cik(value: object) -> str | None:
    if type(value) is int and 0 < value <= 9_999_999_999:
        return f"{value:010d}"
    if type(value) is str and re.fullmatch(r"[0-9]{1,10}", value) and int(value) > 0:
        return value.zfill(10)
    return None


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError("duplicate JSON member")
    return value


def _invalid_constant(value: str) -> object:
    raise ValueError("non-JSON number")


def _identity(value: object) -> str:
    return sha256(canonical_json(value).encode()).hexdigest()
