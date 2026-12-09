"""SEC archive directory observations name published master indexes, not filing days."""

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from hashlib import sha256
from typing import Literal
from uuid import UUID
from zoneinfo import ZoneInfo

from httpx2 import BaseTransport

from baibai_engine.data_collection.providers.sec_edgar import _capture_sec_response, _read_payload
from baibai_engine.primitives.json import canonical_json

_NY = ZoneInfo("America/New_York")
_MASTER = re.compile(r"master\.([0-9]{8})\.idx")


@dataclass(frozen=True, slots=True, order=True)
class SecIndexQuarter:
    """Civil year/quarter in the SEC archive path."""

    year: int
    quarter: int

    def __post_init__(self) -> None:
        if (
            type(self.year) is not int
            or not 1994 <= self.year <= 9999
            or type(self.quarter) is not int
            or not 1 <= self.quarter <= 4
            or (self.year == 1994 and self.quarter < 3)
        ):
            raise ValueError("SEC quarter is outside the daily index archive")

    @classmethod
    def for_day(cls, day: date) -> "SecIndexQuarter":
        return cls(day.year, (day.month - 1) // 3 + 1)

    @property
    def path(self) -> str:
        return f"/Archives/edgar/daily-index/{self.year:04d}/QTR{self.quarter}"

    @property
    def directory_url(self) -> str:
        return f"https://www.sec.gov{self.path}/index.json"


@dataclass(frozen=True, slots=True)
class SecDailyDirectoryReceipt:
    quarter: SecIndexQuarter
    attempt_id: UUID
    received_at: datetime
    status_code: int
    body: bytes = field(repr=False)
    transfer_failure: str | None
    body_sha256: str = field(init=False)
    receipt_id: str = field(init=False)

    @property
    def url(self) -> str:
        return self.quarter.directory_url

    def __post_init__(self) -> None:
        if self.received_at.utcoffset() is None or self.attempt_id.int == 0:
            raise ValueError("SEC directory receipt requires an actual clock and attempt")
        received = self.received_at.astimezone(UTC)
        digest = sha256(self.body).hexdigest()
        identity = canonical_json(
            [
                "sec-edgar-daily-directory-v1",
                self.url,
                self.attempt_id.hex,
                received.isoformat(),
                self.status_code,
                self.transfer_failure,
                digest,
            ]
        )
        object.__setattr__(self, "received_at", received)
        object.__setattr__(self, "body_sha256", digest)
        object.__setattr__(
            self, "receipt_id", "sec-directory:" + sha256(identity.encode()).hexdigest()
        )


@dataclass(frozen=True, slots=True)
class SecDailyDirectory:
    quarter: SecIndexQuarter
    received_at: datetime
    receipt_id: str
    body_sha256: str
    days: tuple[date, ...]


def capture_sec_daily_directory(
    quarter: SecIndexQuarter,
    *,
    transport: BaseTransport,
    contact_email: str,
    attempt_id: UUID,
    clock: Callable[[], datetime],
) -> SecDailyDirectoryReceipt | Literal["transport_error"]:
    """Fetch the fixed official directory under the caller's shared fair-access budget."""
    wire = _capture_sec_response(
        quarter.directory_url,
        transport=transport,
        contact_email=contact_email,
        attempt_id=attempt_id,
        clock=clock,
    )
    if isinstance(wire, str):
        return wire
    return SecDailyDirectoryReceipt(
        quarter,
        attempt_id,
        wire.received_at,
        wire.status_code,
        wire.body,
        wire.transfer_failure,
    )


def _directory_days(
    body: bytes, quarter: SecIndexQuarter, *, observed_on: date
) -> tuple[date, ...]:
    payload = _read_payload(body)
    directory = payload.get("directory") if payload else None
    relative = quarter.path.removeprefix("/Archives/edgar/")
    if (
        not isinstance(directory, dict)
        or directory.get("name") not in (quarter.path, quarter.path + "/", relative, relative + "/")
        or not isinstance(items := directory.get("item"), list)
    ):
        raise ValueError("SEC catalog differs from the requested quarterly directory")
    days: set[date] = set()
    for row in items:
        if not isinstance(row, dict) or not isinstance(name := row.get("name"), str):
            raise ValueError("invalid SEC directory entry")
        match = _MASTER.fullmatch(name)
        if match is None:
            continue  # Other index variants, reports and directories are not a master index.
        day = date.fromisoformat(match[1])
        if SecIndexQuarter.for_day(day) != quarter:
            raise ValueError("daily master index is outside the requested quarter")
        if day <= observed_on:
            days.add(day)  # A future filename never becomes an observation retroactively.
    return tuple(sorted(days))


def read_sec_daily_directory(
    receipt: SecDailyDirectoryReceipt, *, cutoff: datetime
) -> SecDailyDirectory | Literal["not_yet_received", "unusable_receipt", "invalid_directory"]:
    """Read observed members only. Neither 404 nor absence proves an empty filing day."""
    if cutoff.utcoffset() is None:
        raise ValueError("SEC directory cutoff requires a timezone offset")
    if receipt.received_at > cutoff.astimezone(UTC):
        return "not_yet_received"
    if receipt.status_code != 200 or receipt.transfer_failure is not None:
        return "unusable_receipt"
    try:
        days = _directory_days(
            receipt.body, receipt.quarter, observed_on=receipt.received_at.astimezone(_NY).date()
        )
    except ValueError:
        return "invalid_directory"
    return SecDailyDirectory(
        receipt.quarter,
        receipt.received_at,
        receipt.receipt_id,
        receipt.body_sha256,
        days,
    )
