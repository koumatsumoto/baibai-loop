"""J-Quants native response contracts; no HTTP execution or L2 interpretation."""

from __future__ import annotations

import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from types import MappingProxyType
from typing import Any, Literal, cast

from baibai_engine.primitives.json import unique_json_object

# Rejected requests also count toward this provider's sliding one-minute quota.
RATE_LIMIT_WINDOW_SECONDS = 60

JQuantsSource = Literal[
    "master",
    "daily_bars",
    "financial_summaries",
    "market_calendar",
    "margin_interest",
    "margin_alerts",
    "short_sale_reports",
]


class JQuantsAcquisitionError(RuntimeError):
    """The source request or its JSON envelope could not be completed."""

    def __init__(self, message: str, *, request_id: str | None = None) -> None:
        super().__init__(message)
        self.request_id = request_id


class JQuantsRateLimitError(JQuantsAcquisitionError):
    """The final HTTP 429 stops further J-Quants acquisition in this pass."""


@dataclass(frozen=True, slots=True)
class JQuantsPage:
    """Decompressed HTTP response content, with no credentials or response headers.

    The query identifies this page, including its provider pagination token. The
    body is retained before JSON decoding; it is not an SDK-converted record set.
    """

    source: JQuantsSource
    query: Mapping[str, str]
    received_at: datetime
    body: bytes

    def __post_init__(self) -> None:
        object.__setattr__(self, "query", MappingProxyType(dict(self.query)))
        if self.received_at.utcoffset() is None:
            raise ValueError("receipt time must be timezone-aware")
        object.__setattr__(self, "received_at", self.received_at.astimezone(UTC))


def _finite_float(value: str) -> float:
    result = float(value)
    if not math.isfinite(result):
        # Keep these bodies on the failed-original path before content hashing.
        raise ValueError("non-finite J-Quants JSON number")
    return result


def _require_unicode_scalars(value: object) -> None:
    """Reject decoded JSON strings that cannot be represented as UTF-8."""
    pending = [value]
    while pending:
        item = pending.pop()
        if isinstance(item, str):
            if not item.isascii():
                item.encode("utf-8")
        elif isinstance(item, dict):
            pending.extend(item)
            pending.extend(item.values())
        elif isinstance(item, list):
            pending.extend(item)


def page_envelope(page: JQuantsPage) -> dict[str, Any]:
    """Decode and validate native rows while preserving pagination metadata."""
    try:
        payload = json.loads(
            page.body,
            object_pairs_hook=unique_json_object,
            parse_float=_finite_float,
            parse_constant=_finite_float,
        )
        # UTF-8 surrogates require either a JSON escape or a raw 0xED lead byte
        # (json.loads accepts surrogatepass). UTF-16/32 JSON syntax contains NUL.
        if b"\\u" in page.body or b"\xed" in page.body or b"\0" in page.body:
            _require_unicode_scalars(payload)
    except (UnicodeDecodeError, ValueError):
        raise JQuantsAcquisitionError("J-Quants response is not JSON") from None
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
        raise JQuantsAcquisitionError("J-Quants response lacks a data array")
    if any(not isinstance(row, dict) for row in payload["data"]):
        raise JQuantsAcquisitionError("J-Quants data contains a non-record row")
    return payload


def next_page_query(
    payload: Mapping[str, object], base: Mapping[str, str], seen: set[str]
) -> dict[str, str] | None:
    """Consume the provider cursor once for both live reception and retained pages."""
    cursor = payload.get("pagination_key")
    if cursor is None or cursor == "":
        return None
    if not isinstance(cursor, str) or cursor in seen:
        raise JQuantsAcquisitionError("invalid or repeated J-Quants pagination key")
    seen.add(cursor)
    return {**base, "pagination_key": cursor}


def page_records(page: JQuantsPage) -> list[dict[str, Any]]:
    """Read all source fields without normalizing dates, numbers or missing values."""
    return cast(list[dict[str, Any]], page_envelope(page)["data"])


@dataclass(frozen=True, slots=True)
class JQuantsRequest:
    source: JQuantsSource
    params: Mapping[str, str]
    pages: tuple[JQuantsPage, ...]

    @property
    def received_at(self) -> datetime:
        return self.pages[-1].received_at

    def records(self) -> list[dict[str, Any]]:
        return [record for page in self.pages for record in page_records(page)]


type JQuantsContent = tuple[JQuantsRequest, list[dict[str, Any]], list[dict[str, Any]]]


def complete_request_with_content(pages: Sequence[JQuantsPage]) -> JQuantsContent:
    """Pagination changes do not change content; row order and other envelope fields do."""
    records: list[dict[str, Any]] = []
    extras: list[dict[str, Any]] = []
    return _complete_request(pages, records, extras), records, extras


def complete_request(pages: Sequence[JQuantsPage]) -> JQuantsRequest:
    """Validate the same native pagination chain in a bounded dependency handoff."""
    return _complete_request(pages, None)


def complete_request_with_records(
    pages: Sequence[JQuantsPage],
) -> tuple[JQuantsRequest, list[dict[str, Any]]]:
    """Expose source rows only after the entire native pagination chain validates."""
    records: list[dict[str, Any]] = []
    return _complete_request(pages, records), records


def _complete_request(
    pages: Sequence[JQuantsPage],
    records: list[dict[str, Any]] | None,
    extras: list[dict[str, Any]] | None = None,
) -> JQuantsRequest:
    if not pages:
        raise JQuantsAcquisitionError("J-Quants request has no pages")
    source = pages[0].source
    base = dict(pages[0].query)
    if "pagination_key" in base:
        raise JQuantsAcquisitionError("J-Quants request starts at a continuation page")
    expected_query = dict(base)
    seen: set[str] = set()
    for index, page in enumerate(pages):
        if page.source != source or dict(page.query) != expected_query:
            raise JQuantsAcquisitionError("J-Quants request pagination identity differs")
        payload = page_envelope(page)
        if records is not None:
            records.extend(payload["data"])
        if extras is not None:
            extra = {k: v for k, v in payload.items() if k not in {"data", "pagination_key"}}
            if extra:
                extras.append(extra)
        next_query = next_page_query(payload, base, seen)
        if next_query is None:
            if index != len(pages) - 1:
                raise JQuantsAcquisitionError("J-Quants request continues after its final page")
            return JQuantsRequest(source, pages[0].query, tuple(pages))
        expected_query = next_query
    raise JQuantsAcquisitionError("J-Quants request is incomplete")


@dataclass(frozen=True, slots=True)
class RetainedRequest:
    request_id: str
    request: JQuantsRequest | None
    error: str | None
    first_query: dict[str, str] | None = None
    last_received_at: datetime | None = None
