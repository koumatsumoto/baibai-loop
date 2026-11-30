"""Private immutable calendar proof used to resume one historical SIP period."""

from __future__ import annotations

from collections.abc import Callable
from datetime import date
from hashlib import sha256

from pydantic import AwareDatetime, BaseModel, ConfigDict

from baibai_engine.data_collection.providers.alpaca_calendar import (
    AlpacaCalendarReading,
    USRegularSession,
)
from baibai_engine.data_collection.providers.alpaca_http import AlpacaHTTPReceipt
from baibai_engine.data_collection.providers.alpaca_sip_native import Digest
from baibai_engine.primitives.json import canonical_json
from baibai_engine.storage.objects.json import put_private, read_write_once_private
from baibai_engine.storage.objects.r2 import LakePublishError, ObjectStore


class HistoryCalendarWindow(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    start: date
    end: date
    received_at: AwareDatetime
    source_sha256: Digest
    sessions: tuple[tuple[date, AwareDatetime, AwareDatetime], ...]

    def reading(self) -> AlpacaCalendarReading:
        return AlpacaCalendarReading(
            self.start,
            self.end,
            tuple(USRegularSession(day, opened, closed) for day, opened, closed in self.sessions),
            self.received_at,
        )


class HistoryCalendar(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    roster_sha256: Digest
    windows: tuple[HistoryCalendarWindow, ...]

    @property
    def digest(self) -> str:
        return sha256(self.payload()).hexdigest()

    def payload(self) -> bytes:
        return canonical_json(self.model_dump(mode="json")).encode()


def load_history_calendar(
    store: ObjectStore,
    key: str,
    *,
    roster_sha256: str,
    ranges: tuple[tuple[date, date], ...],
    receive: Callable[[date, date], tuple[AlpacaCalendarReading, AlpacaHTTPReceipt | None]],
) -> HistoryCalendar:
    """Use the same verified NY session scope on every resume of a period."""
    saved = read_write_once_private(store, key)
    if saved is None:
        windows = []
        for start, end in ranges:
            reading, wire = receive(start, end)
            if (
                reading.problem is not None
                or (reading.start, reading.end) != (start, end)
                or reading.received_at is None
                or wire is None
                or wire.response.status_code != 200
                or wire.response.received_at != reading.received_at
            ):
                raise ValueError("historical SIP calendar unavailable")
            windows.append(
                HistoryCalendarWindow(
                    start=start,
                    end=end,
                    received_at=reading.received_at,
                    source_sha256=sha256(wire.response.body).hexdigest(),
                    sessions=tuple(
                        (session.trading_date, session.open_at, session.close_at)
                        for session in reading.sessions
                    ),
                )
            )
        evidence = HistoryCalendar(roster_sha256=roster_sha256, windows=tuple(windows))
        payload = evidence.payload()
        put_private(store, key, payload, previous_etag=None, single_attempt=True)
        saved = read_write_once_private(store, key)
        if saved is None or saved.payload != payload:
            raise LakePublishError("historical SIP calendar could not be verified")
    evidence = HistoryCalendar.model_validate_json(saved.payload)
    if (
        evidence.roster_sha256 != roster_sha256
        or tuple((window.start, window.end) for window in evidence.windows) != ranges
    ):
        raise ValueError("historical SIP calendar differs from the frozen scope")
    return evidence
