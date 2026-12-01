"""Alpaca SIP refuses a recent window without exposing provider data."""

import json
from datetime import UTC, datetime

import pytest
from httpx2 import ByteStream, MockTransport, ReadError, Response, SyncByteStream

from baibai_engine.data_collection.providers.alpaca import BARS_URL
from baibai_engine.data_collection.providers.alpaca_assets import ASSETS_URL
from baibai_engine.data_collection.providers.alpaca_calendar import CALENDAR_URL
from baibai_engine.data_collection.providers.alpaca_http import AlpacaCredentials, receive_alpaca

_AT = datetime(2026, 12, 1, tzinfo=UTC)
_RECENT_SIP = "subscription does not permit querying recent SIP data"
_PRIVATE = "synthetic-private-response"
_SIP = BARS_URL + "?feed=sip"
_JSON = {"Content-Type": "application/json; charset=utf-8"}


def _receive(stream, *, url=_SIP, endpoint="bars", status=403, headers=None):
    requests = []

    def handle(request):
        requests.append(request)
        return Response(status, headers=headers or _JSON, stream=stream, request=request)

    with MockTransport(handle) as transport:
        got = receive_alpaca(
            url,
            endpoint=endpoint,
            credentials=AlpacaCredentials("fixture-key", "fixture-secret"),
            transport=transport,
            clock=lambda: _AT,
        )
    assert len(requests) == 1
    assert (got.response.status_code, got.response.received_at, got.response.body) == (
        status,
        _AT,
        b"",
    )
    assert got.headers == ()
    assert _PRIVATE not in repr(got)
    assert "fixture-secret" not in repr(got)
    return got.response


@pytest.mark.parametrize("fields", [{}, {"code": "40310000"}])
def test_only_explicit_sip_403_explains_the_recent_window_without_retaining_bytes(fields):
    body = json.dumps({"message": _RECENT_SIP, "private": _PRIVATE, **fields}).encode()
    assert _receive(ByteStream(body)).provider_reason == "recent_sip_data_not_permitted"


@pytest.mark.parametrize(
    ("body", "headers"),
    [
        (b'{"code":40310000, "message":"different entitlement failure"}', _JSON),
        (b'{"message":"subscription does not permit querying recent SIP data",', _JSON),
        (
            json.dumps({"message": _RECENT_SIP, "private": "x" * 2048}).encode(),
            _JSON,
        ),
        (json.dumps({"message": _RECENT_SIP}).encode(), {**_JSON, "Content-Length": "1"}),
        (json.dumps({"message": _RECENT_SIP}).encode(), {"Content-Type": "text/html"}),
        (
            json.dumps({"message": _RECENT_SIP}).encode(),
            {**_JSON, "Content-Encoding": "gzip"},
        ),
    ],
)
def test_unknown_or_nonwhole_sip_403_keeps_only_its_original_status(body, headers):
    assert _receive(ByteStream(body), headers=headers).provider_reason is None


@pytest.mark.parametrize(
    ("url", "endpoint", "status"),
    [
        (BARS_URL + "?feed=iex", "bars", 403),
        (BARS_URL + "?feed=sip&feed=iex", "bars", 403),
        (ASSETS_URL, "assets", 403),
        (CALENDAR_URL + "?start=2026-12-01", "calendar", 403),
        (_SIP, "bars", 429),
    ],
)
def test_only_unambiguous_sip_bars_403_opt_into_error_body_read(url, endpoint, status):
    class Unreadable(SyncByteStream):
        def __iter__(self):
            pytest.fail("must not iterate an unrelated rejection body")

    assert _receive(Unreadable(), url=url, endpoint=endpoint, status=status).provider_reason is None


def test_optional_diagnostic_read_failure_does_not_change_403_into_transport_retry():
    class Broken(SyncByteStream):
        def __iter__(self):
            yield b"{"
            raise ReadError(_PRIVATE)

    assert _receive(Broken()).provider_reason is None
