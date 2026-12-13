"""Persist and replay each exact provider query without treating page URLs as query input."""

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta, timezone
from decimal import Decimal
from hashlib import sha256
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

import pytest
from compression import zstd

from baibai_engine.data_collection.providers.alpaca import (
    BARS_URL,
    BarsResponse,
    DailyBarsQuery,
    capture_daily_bars,
)
from baibai_engine.data_collection.providers.alpaca_calendar import (
    AlpacaCalendarResponse,
    read_paper_us_calendar,
)
from baibai_engine.data_collection.providers.alpaca_http import AlpacaHTTPReceipt
from baibai_engine.data_collection.providers.alpaca_sip_native import (
    AlpacaSIPDay,
    AlpacaSIPDayBar,
    SavedAlpacaSIPDay,
)
from baibai_jobs.integration.us_split_starter import USSplitStarterSource
from baibai_jobs.integration.us_split_wire import (
    decode_wire,
    encode_source,
    source_from_wire,
)

_START = date(2026, 11, 27)
_DAY = date(2026, 11, 30)
_CLOSE = datetime(2026, 11, 30, 21, tzinfo=UTC)
# New York 19:05 on the same date as _DAY; the equivalent UTC date has advanced.
_END_AT = datetime(2026, 11, 30, 19, 5, tzinfo=timezone(-timedelta(hours=5)))
_CUTOFF = datetime(2026, 12, 1, 0, 25, tzinfo=UTC)
_LEGACY = (
    BARS_URL + "?symbols=AAPL%2CKO&timeframe=1Day&start=2026-11-27&end=2026-11-30"
    "&limit=400&adjustment=split&asof=-&feed=sip&currency=USD&sort=asc"
)
_CURSOR = "page-2"


def _retained_source(*, end_at):
    native = b'[{"date":"2026-11-27","open":"09:30","close":"13:00"},{"date":"2026-11-30","open":"09:30","close":"16:00"}]'
    reads = []

    def calendar(url):
        reads.append(url)
        return AlpacaCalendarResponse(url, 200, _CUTOFF, native, True)

    reading = read_paper_us_calendar(_START, _DAY, get_authorized=calendar)
    assert reading.problem is None
    (calendar_url,) = reads

    query = DailyBarsQuery(
        ("AAPL", "KO"), _START, _DAY, "-", "split", feed="sip", page_limit=400, end_at=end_at
    )
    replies = iter(
        (
            BarsResponse(200, _CUTOFF, b'{"bars":{"AAPL":[]},"next_page_token":"page-2"}'),
            BarsResponse(200, _CUTOFF, b'{"bars":{"KO":[]},"next_page_token":null}'),
        )
    )
    capture = capture_daily_bars(
        query, request_id="split-wire-fixture", transport=lambda _: next(replies)
    )
    assert capture.complete
    raw = AlpacaSIPDay(
        session=_DAY,
        closed_at=_CLOSE,
        scope_sha256="1" * 64,
        bars=(
            AlpacaSIPDayBar(
                asset_id=UUID(int=1),
                mic="XNAS",
                symbol="AAPL",
                open=Decimal(20),
                high=Decimal(20),
                low=Decimal(20),
                close=Decimal(20),
                volume=Decimal(25),
                received_at=_CUTOFF,
                receipt_sha256="2" * 64,
            ),
        ),
        missing=(UUID(int=2),),
        unverified=(),
    )
    fixed = SavedAlpacaSIPDay(day=raw, sha256=sha256(raw.model_dump_json().encode()).hexdigest())
    return (
        USSplitStarterSource(
            listing_bytes=b"{}",
            raw_sha256=fixed.sha256,
            session=_DAY,
            cutoff_at=_CUTOFF,
            calendars=(
                (reading, AlpacaHTTPReceipt(calendar_url, BarsResponse(200, _CUTOFF, native), ())),
            ),
            captures=(capture,),
            raw_priced_symbols=("AAPL",),
            end_at=query.end_at,
        ),
        fixed,
    )


@pytest.mark.parametrize("end_at", [None, _END_AT], ids=["date-only", "utc-bound"])
def test_split_wire_keeps_original_shape_and_replays_both_pages_exactly(end_at):
    source, raw = _retained_source(end_at=end_at)
    payload = encode_source(source, raw=raw)
    wire = decode_wire(payload)
    assert wire.v == 2
    assert wire.end_at == end_at
    assert ("end_at" in wire.model_dump(mode="json")) == (end_at is not None)
    request_id, query, page_limit, pages = wire.captures[0]
    assert query == (("AAPL", "KO"), _START, _DAY, 400)
    (capture,) = source.captures
    assert request_id == capture.request_id
    assert page_limit == capture.max_pages
    assert [page[0] for page in pages] == [
        capture.query.url(),
        capture.query.url(page_token=_CURSOR),
    ]
    if end_at is None:
        assert [page[0] for page in pages] == [_LEGACY, _LEGACY + "&page_token=page-2"]
    else:
        assert wire.end_at is not None
        assert wire.end_at.utcoffset() == timedelta()
        first, second = [parse_qs(urlsplit(page[0]).query) for page in pages]
        assert first["end"] == ["2026-12-01T00:05:00Z"]
        assert second.pop("page_token") == [_CURSOR]
        assert first == second
    assert source_from_wire(wire) == source
    assert encode_source(source_from_wire(wire), raw=raw) == payload


@pytest.mark.parametrize("changed_page", [0, 1])
def test_split_replay_rejects_an_independently_valid_end_on_either_page(changed_page):
    source, raw = _retained_source(end_at=_END_AT)
    wire = decode_wire(encode_source(source, raw=raw))
    rid, query, limit, pages = wire.captures[0]
    changed = replace(source.captures[0].query, end_at=_END_AT - timedelta(minutes=1))
    swapped = tuple(
        (changed.url(page_token=_CURSOR if index else None), *page[1:])
        if index == changed_page
        else page
        for index, page in enumerate(pages)
    )
    different = wire.model_copy(update={"captures": ((rid, query, limit, swapped),)})
    with pytest.raises(ValueError, match="invalid saved split page"):
        source_from_wire(decode_wire(zstd.compress(different.model_dump_json().encode())))


def test_split_wire_never_derives_a_missing_or_changed_bound_from_receipt_urls():
    source, raw = _retained_source(end_at=_END_AT)
    wire = decode_wire(encode_source(source, raw=raw))
    for declared in (None, _END_AT - timedelta(minutes=1)):
        override = wire.model_copy(update={"end_at": declared})
        with pytest.raises(ValueError, match="invalid saved split page"):
            source_from_wire(decode_wire(zstd.compress(override.model_dump_json().encode())))
        with pytest.raises(ValueError, match="different split SIP end"):
            encode_source(replace(source, end_at=declared), raw=raw)
