"""Bounded current Alpaca split source wire; retains exact vendor/pin bytes, not L2 models."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from datetime import date, datetime
from typing import Annotated, Literal
from uuid import UUID

from compression import zstd
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from baibai_engine.data_collection.providers.alpaca import (
    MAX_PAGES,
    BarsCapture,
    BarsResponse,
    DailyBarsQuery,
    capture_daily_bars,
)
from baibai_engine.data_collection.providers.alpaca_calendar import (
    AlpacaCalendarReading,
    AlpacaCalendarResponse,
    read_paper_us_calendar,
)
from baibai_engine.data_collection.providers.alpaca_http import AlpacaHTTPReceipt
from baibai_engine.data_collection.providers.alpaca_sip_native import SavedAlpacaSIPDay
from baibai_engine.machine_analysis.models.market_context.us_industry import (
    US_INDUSTRY_BENCHMARKS,
    USIndustryMarketObservation,
    calculate_us_industry_market_observation,
)
from baibai_engine.machine_analysis.observations.stocks.listing_master_file import (
    ALPACA_ASSETS_SOURCE,
    active_us_listing_ids,
    decode_current_listing_master,
)
from baibai_jobs.integration.us_daily_plan import _verified_window
from baibai_jobs.integration.us_split_starter import USSplitStarterSource
from baibai_jobs.integration.us_technical_input import _fixed_panel

WIRE_LIMIT = 24 * 1024 * 1024
EXPANDED_LIMIT = 96 * 1024 * 1024
type _Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
type _Page = tuple[str, int, AwareDatetime, str]
type _Calendar = tuple[date, date, str, tuple[tuple[str, str], ...], int, AwareDatetime, str]
type _Capture = tuple[
    str,
    tuple[tuple[str, ...], date, date, int],
    int,
    Annotated[tuple[_Page, ...], Field(min_length=1, max_length=MAX_PAGES)],
]


class SplitWire(BaseModel):
    """Only received source fields plus a summary of the producer-checked native raw roster."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    v: Literal[1]
    session: date
    cutoff: AwareDatetime
    # Omit the optional bound for original V1 packets and retain their exact dates.
    end_at: AwareDatetime | None = Field(default=None, exclude_if=lambda value: value is None)
    raw_sha256: _Digest
    raw_scope_sha256: _Digest
    raw_closed_at: AwareDatetime
    raw_expected: Annotated[int, Field(gt=0)]
    raw_unpriced_asset_ids: tuple[UUID, ...] | None = None
    listing: str
    calendars: Annotated[tuple[_Calendar, ...], Field(min_length=1, max_length=32)]
    captures: Annotated[tuple[_Capture, ...], Field(min_length=1, max_length=2048)]


def _calendar(data: _Calendar) -> tuple[AlpacaCalendarReading, AlpacaHTTPReceipt]:
    start, end, url, headers, status, seen, body = data
    rsp = BarsResponse(status, seen, body.encode())
    wire = AlpacaHTTPReceipt(url, rsp, headers)
    receipt = AlpacaCalendarResponse(url, status, seen, rsp.body, True)
    reading = read_paper_us_calendar(start, end, get_authorized=lambda _: receipt)
    if reading.problem:
        raise ValueError("invalid saved split calendar")
    return reading, wire


def split_previous_session(wire: SplitWire) -> date | None:
    """Verify the roster's preceding NY session without opening split price pages."""
    window = _verified_window(
        (_calendar(row)[0] for row in wire.calendars),
        cutoff=wire.cutoff,
        expected_price_session=wire.session,
    )
    if window is None:
        return None
    calendar, closes, _, _ = window
    if (calendar.as_of, closes[-1]) != (wire.session, wire.raw_closed_at):
        return None
    return calendar.trading_dates[-2]


def retained_split_industry(wire: SplitWire, digest: str) -> USIndustryMarketObservation | None:
    """Project just the benchmark batches from bytes already admitted by the retained US head."""
    listing = decode_current_listing_master(wire.listing.encode()).get("US")
    if (
        listing is None
        or listing.source != ALPACA_ASSETS_SOURCE
        or wire.raw_unpriced_asset_ids is None
    ):
        return None
    benchmarks = set(US_INDUSTRY_BENCHMARKS)
    identifiers = {
        symbol: instrument
        for (_, symbol), instrument in active_us_listing_ids(listing).items()
        if symbol in benchmarks
    }
    if identifiers.keys() != benchmarks or set(identifiers.values()) & {
        f"us:alpaca:{asset}" for asset in wire.raw_unpriced_asset_ids
    }:
        return None
    window = _verified_window(
        (_calendar(row)[0] for row in wire.calendars),
        cutoff=wire.cutoff,
        expected_price_session=wire.session,
    )
    if window is None or window[1][-1] != wire.raw_closed_at:
        return None
    days = window[0].trading_dates
    captures = [
        _capture(raw, end_at=wire.end_at)
        for raw in wire.captures
        if benchmarks.intersection(raw[1][0])
    ]
    # Admission verified each request's lower bound against the original listing identity.
    # Preserve that lower bound and the ETF pages' actual receipt, not the later JP run time.
    by_day = {day: i for i, day in enumerate(days)}
    if any(c.query.start not in by_day for c in captures):
        return None
    first = {symbol: by_day[c.query.start] for c in captures for symbol in c.query.symbols}
    panel = _fixed_panel(
        captures,
        days=days,
        first=first,
        not_before=max(
            window[2], listing.received_at, *(listing.rakuten.clocks if listing.rakuten else ())
        ),
        cutoff=wire.cutoff,
        trial=False,
        closed_session_pin=True,
        collect_industry=True,
    )
    if panel is None or (industry := panel[1]) is None:
        return None
    return calculate_us_industry_market_observation(
        previous_session=industry.previous_session,
        latest_session=wire.session,
        us_session_close_at=wire.raw_closed_at,
        received_at=industry.received_at,
        split_sha256=digest,
        closes=industry.closes,
        cutoff_at=wire.cutoff,
    )


def _reader(pages: Iterator[_Page]) -> Callable[[str], BarsResponse]:
    def take(expected_url: str) -> BarsResponse:
        page = next(pages, None)
        if page is None or page[0] != expected_url:
            raise ValueError("invalid saved split page or missing continuation")
        _, status, seen, body = page
        return BarsResponse(status, seen, body.encode())

    return take


def _capture(data: _Capture, *, end_at: datetime | None) -> BarsCapture:
    request_id, (symbols, start, end, limit), page_limit, pages = data
    if not 1 <= page_limit <= MAX_PAGES:
        raise ValueError("wrong split capture limit")
    query = DailyBarsQuery(
        symbols, start, end, "-", "split", feed="sip", page_limit=limit, end_at=end_at
    )
    it = iter(pages)
    capture = capture_daily_bars(
        query, request_id=request_id, transport=_reader(it), max_pages=page_limit
    )
    if not capture.complete or next(it, None) is not None:
        raise ValueError("invalid retained vendor page chain")
    return capture


def source_from_wire(wire: SplitWire) -> USSplitStarterSource:
    return USSplitStarterSource(
        listing_bytes=wire.listing.encode(),
        raw_sha256=wire.raw_sha256,
        session=wire.session,
        cutoff_at=wire.cutoff,
        calendars=tuple(_calendar(c) for c in wire.calendars),
        captures=tuple(_capture(c, end_at=wire.end_at) for c in wire.captures),
        end_at=wire.end_at,
    )


def _store_capture(c: BarsCapture, *, end_at: datetime | None) -> _Capture:
    q = c.query
    if not c.complete or q.adjustment != "split" or q.feed != "sip" or q.symbol_asof != "-":
        raise ValueError("cannot retain an incomplete or non-split SIP capture")
    if q.end_at != end_at:
        raise ValueError("cannot retain a capture with a different split SIP end")
    return (
        c.request_id,
        (q.symbols, q.start, q.end, q.page_limit),
        c.max_pages,
        tuple(
            (
                p.request_url,
                p.response.status_code,
                p.response.received_at,
                p.response.body.decode(),
            )
            for p in c.pages
        ),
    )


def encode_source(source: USSplitStarterSource, *, raw: SavedAlpacaSIPDay) -> bytes:
    value = SplitWire(
        v=1,
        session=source.session,
        cutoff=source.cutoff_at,
        end_at=source.end_at,
        raw_sha256=source.raw_sha256,
        raw_scope_sha256=raw.day.scope_sha256,
        raw_closed_at=raw.day.closed_at,
        raw_expected=raw.day.expected,
        raw_unpriced_asset_ids=raw.day.unpriced_asset_ids,
        listing=source.listing_bytes.decode(),
        calendars=tuple(
            (
                c.start,
                c.end,
                w.url,
                w.headers,
                w.response.status_code,
                w.response.received_at,
                w.response.body.decode(),
            )
            for c, w in source.calendars
        ),
        captures=tuple(_store_capture(c, end_at=source.end_at) for c in source.captures),
    )
    plain = value.model_dump_json().encode()
    if not 0 < len(plain) <= EXPANDED_LIMIT:
        raise ValueError("expanded current split input exceeds limit")
    payload = zstd.compress(plain, level=6)
    if not 0 < len(payload) <= WIRE_LIMIT:
        raise ValueError("compressed current split input exceeds limit")
    return payload


def decode_wire(payload: bytes) -> SplitWire:
    if not 0 < len(payload) <= WIRE_LIMIT:
        raise ValueError("compressed current split input outside limit")
    dec = zstd.ZstdDecompressor(options={zstd.DecompressionParameter.window_log_max: 23})
    plain = dec.decompress(payload, EXPANDED_LIMIT + 1)
    if len(plain) > EXPANDED_LIMIT or not dec.eof or dec.unused_data:
        raise ValueError("invalid bounded current split frame")
    return SplitWire.model_validate_json(plain, strict=True)
