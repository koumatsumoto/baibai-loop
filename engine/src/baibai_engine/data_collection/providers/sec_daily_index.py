"""Capture one complete SEC master index and expose its dated periodic filing keys."""

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from hashlib import sha256
from typing import Literal
from uuid import UUID
from zoneinfo import ZoneInfo

from httpx2 import BaseTransport

from baibai_engine.data_collection.providers.sec_edgar import (
    _capture_sec_response,
)
from baibai_engine.primitives.json import canonical_json

_NY = ZoneInfo("America/New_York")
_COLUMNS = {
    "CIK|Company Name|Form Type|Date Filed|File Name",
    "CIK|Company Name|Form Type|Date Filed|Filename",
}
_NATIVE_PATH = re.compile(r"edgar/data/([0-9]{1,10})/([0-9]{10}-[0-9]{2}-[0-9]{6})\.txt")
_CIK = re.compile(r"[0-9]{1,10}")
_DAY = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}|[0-9]{8}")

type SecPeriodicForm = Literal["10-K", "10-K/A", "10-Q", "10-Q/A"]
type SecDailyIndexUnavailable = Literal["not_yet_received", "unusable_receipt", "invalid_index"]


def sec_daily_index_url(day: date) -> str:
    """The one published URL for this date; do not follow a redirect or an index row URL."""
    if type(day) is not date:
        raise ValueError("SEC daily index requires an explicit calendar date")
    quarter = (day.month - 1) // 3 + 1
    return (
        "https://www.sec.gov/Archives/edgar/daily-index/"
        f"{day.year:04d}/QTR{quarter}/master.{day.year:04d}{day.month:02d}{day.day:02d}.idx"
    )


@dataclass(frozen=True, slots=True)
class SecDailyIndexReceipt:
    day: date
    attempt_id: UUID
    received_at: datetime
    status_code: int
    body: bytes = field(repr=False)
    transfer_failure: str | None
    headers: tuple[tuple[str, str], ...] = ()
    body_sha256: str = field(init=False)
    receipt_id: str = field(init=False)

    def __post_init__(self) -> None:
        if self.received_at.utcoffset() is None:
            raise ValueError("SEC index receipt requires a timezone offset")
        if type(self.attempt_id) is not UUID or self.attempt_id.int == 0:
            raise ValueError("SEC index receipt requires a nonzero attempt UUID")
        received = self.received_at.astimezone(UTC)
        digest = sha256(self.body).hexdigest()
        identity = canonical_json(
            [
                "sec-edgar-master-index-receipt-v1",
                self.url,
                self.attempt_id.hex,
                received.isoformat(),
                self.status_code,
                self.transfer_failure,
                digest,
            ]
        ).encode()
        object.__setattr__(self, "received_at", received)
        object.__setattr__(self, "body_sha256", digest)
        object.__setattr__(self, "receipt_id", f"sec-index-day:{sha256(identity).hexdigest()}")

    @property
    def url(self) -> str:
        return sec_daily_index_url(self.day)


@dataclass(frozen=True, slots=True)
class SecDailyFiling:
    cik: str
    accession: str
    form: SecPeriodicForm
    date_filed: date
    original_path: str

    @property
    def key(self) -> tuple[str, str]:
        return (self.cik, self.accession)


@dataclass(frozen=True, slots=True)
class SecDailyIndex:
    day: date
    received_at: datetime
    receipt_id: str
    body_sha256: str
    filings: tuple[SecDailyFiling, ...]

    @property
    def keys(self) -> tuple[tuple[str, str], ...]:
        return tuple(filing.key for filing in self.filings)


def capture_sec_daily_index(
    day: date,
    *,
    transport: BaseTransport,
    contact_email: str,
    attempt_id: UUID,
    clock: Callable[[], datetime],
) -> SecDailyIndexReceipt | Literal["transport_error"]:
    """One bounded GET through the ordinary SEC wire checks and caller's fair-access budget."""
    wire = _capture_sec_response(
        sec_daily_index_url(day),
        transport=transport,
        contact_email=contact_email,
        attempt_id=attempt_id,
        clock=clock,
        accept="text/plain",
        response_media=frozenset({"text/plain", "application/octet-stream"}),
    )
    if isinstance(wire, str):
        return wire
    return SecDailyIndexReceipt(
        day,
        attempt_id,
        wire.received_at,
        wire.status_code,
        wire.body,
        wire.transfer_failure,
        wire.headers,
    )


def _date_filed(text: str) -> date:
    if _DAY.fullmatch(text) is None:
        raise ValueError("invalid SEC native file date")
    return date.fromisoformat(text)


def _header_day(lines: list[str]) -> date:
    marks = [
        value.strip()
        for line in lines
        if (value := line.removeprefix("Last Data Received:")) != line
    ]
    if len(marks) != 1:
        raise ValueError("unverified SEC master index day")
    if _DAY.fullmatch(marks[0]):
        return _date_filed(marks[0])
    for pattern in ("%B %d, %Y", "%b %d, %Y"):
        try:
            return datetime.strptime(marks[0], pattern).date()  # noqa: DTZ007 -- a native date only
        except ValueError:
            continue
    raise ValueError("invalid SEC master index day")


def _filings(body: bytes, day: date) -> tuple[SecDailyFiling, ...]:
    try:
        text = body.decode("utf-8-sig")
    except UnicodeDecodeError:
        # Older issuer names may contain bytes that do not affect the ASCII identity columns.
        text = body.decode("latin-1")
    if "\x00" in text:
        raise ValueError("invalid SEC master index encoding")
    lines = text.splitlines()
    columns = next((index for index, line in enumerate(lines) if line in _COLUMNS), None)
    if columns is None:
        raise ValueError("unrecognized SEC master index columns")
    if _header_day(lines[:columns]) != day:
        raise ValueError("SEC master index declares another day")
    separator = lines[columns + 1].strip() if columns + 1 < len(lines) else ""
    if not separator or set(separator) != {"-"}:
        raise ValueError("SEC master index lacks the row boundary")
    filings: dict[tuple[str, str], SecDailyFiling] = {}
    for line in lines[columns + 2 :]:
        if not line:
            continue
        cik_raw, name, form, native_day, path = line.split("|")
        filed = _date_filed(native_day)
        match = _NATIVE_PATH.fullmatch(path)
        if (
            _CIK.fullmatch(cik_raw) is None
            or not int(cik_raw)
            or not name.strip()
            or not form
            or filed > day
            or match is None
            or int(cik_raw) != int(match[1])
        ):
            raise ValueError("unverified SEC master index row")
        match form:
            case "10-K" | "10-K/A" | "10-Q" | "10-Q/A" as periodic:
                row = SecDailyFiling(cik_raw.zfill(10), match[2], periodic, filed, path)
            case _:
                continue
        if filings.setdefault(row.key, row) != row:
            raise ValueError("conflicting SEC rows for the same issuer and accession")
    return tuple(filings[key] for key in sorted(filings))


def read_sec_daily_index(
    receipt: SecDailyIndexReceipt, *, cutoff: datetime
) -> SecDailyIndex | SecDailyIndexUnavailable:
    """The receipt clock proves availability; the native filed dates do not prove publication."""
    if cutoff.utcoffset() is None:
        raise ValueError("SEC master index cutoff requires a timezone offset")
    if receipt.received_at > cutoff.astimezone(UTC):
        return "not_yet_received"
    if receipt.transfer_failure is not None or receipt.status_code != 200:
        return "unusable_receipt"
    if receipt.day > receipt.received_at.astimezone(_NY).date():
        return "invalid_index"
    try:
        filings = _filings(receipt.body, receipt.day)
    except ValueError:
        return "invalid_index"
    return SecDailyIndex(
        receipt.day, receipt.received_at, receipt.receipt_id, receipt.body_sha256, filings
    )
