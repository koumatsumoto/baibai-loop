"""Current daily uses bounded vendor split history, never native raw closes as adjusted."""

from dataclasses import replace
from datetime import timedelta
from hashlib import sha256
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

import pytest
from httpx2 import MockTransport
from tests.helpers.alpaca_assets import SHORT_CLOSE as _CLOSE
from tests.helpers.alpaca_assets import asset as _asset
from tests.helpers.alpaca_assets import receipt as _receipt
from tests.jobs.integration.test_listing_master_current import _Store
from tests.jobs.integration.test_us_technical_handoff import (
    _AUTH,
    _body,
    _preclose_test_roster,
    _provider,
)
from tests.jobs.integration.test_us_technical_input import (
    _CUTOFF,
    _DAYS,
    _FRI,
    _calendars,
)

from baibai_engine.data_collection.providers.alpaca import BarsResponse
from baibai_engine.data_collection.providers.alpaca_http import AlpacaCredentials
from baibai_engine.data_collection.providers.alpaca_sip_native import save_alpaca_sip_day
from baibai_engine.machine_analysis.observations.stocks.alpaca_listing_input import (
    prepare_alpaca_research_inventory,
)
from baibai_engine.machine_analysis.observations.stocks.listing_master_file import (
    decode_current_listing_master,
    encode_current_listing_master,
)
from baibai_jobs.integration.us_daily_native import prepare_alpaca_sip_day
from baibai_jobs.integration.us_daily_prices import collect_current_us_daily_prices
from baibai_jobs.integration.us_split_starter import (
    acquire_us_split_starter,
    admit_us_split_starter,
    replay_us_split_starter,
)
from baibai_jobs.integration.us_split_wire import (
    decode_wire,
    encode_source,
    source_from_wire,
    split_previous_session,
)
from baibai_jobs.integration.us_technical_input import admit_us_technical_input


def _raw(pin, *, zero_volume=None, missing=None, previous_session=None):
    import json

    def read(url):
        opts = parse_qs(urlsplit(url).query)
        assert opts["adjustment"] == ["raw"]
        assert opts["start"] == opts["end"] == [_FRI.isoformat()]
        row = dict(t=f"{_FRI}T05:00:00Z", o=20, h=20, l=20, c=20, v=10)
        rows = {
            symbol: [{**row, "v": 0}] if symbol == zero_volume else [row]
            for symbol in opts["symbols"][0].split(",")
            if symbol != missing
        }
        return BarsResponse(
            200,
            _CLOSE + timedelta(minutes=10),
            json.dumps(dict(bars=rows, next_page_token=None)).encode(),
        )

    listing = decode_current_listing_master(pin)["US"]
    after = _CLOSE + timedelta(minutes=10)
    capture = collect_current_us_daily_prices(
        listing,
        _calendars(start=previous_session or _FRI, end=_FRI, cutoff=after)[0],
        attempt_id=UUID(int=1),
        clock=lambda: after,
        transport=read,
        expected_price_session=_FRI,
        closed_session_pin=True,
    )
    assert capture is not None
    saved = save_alpaca_sip_day(_Store(), prepare_alpaca_sip_day(capture))
    assert saved is not None
    return saved


def _acquire(pin, raw, *, failure=None, clock=lambda: _CUTOFF, after_bar=lambda: None):
    requests = []
    calendar = []
    transport = _provider(calendar, requests, [], failure=failure, after_bar=after_bar)
    with transport:
        source = acquire_us_split_starter(
            listing_bytes=pin,
            raw_day=raw,
            credentials=AlpacaCredentials(*_AUTH),
            transport=transport,
            clock=clock,
        )
    return source, calendar, requests


@pytest.fixture
def capture():
    pin = _preclose_test_roster(_CLOSE - timedelta(minutes=5))
    raw = _raw(pin)
    source, calendars, requests = _acquire(pin, raw, failure="mixed_missing")
    assert source is not None
    return pin, raw, source, calendars, requests


def test_bounded_history_leaves_long_windows_unavailable(capture, monkeypatch):
    pin, raw, source, calendars, requests = capture
    assert len(calendars) == 12
    assert requests == [(("AAPL", "BRK.B", "EXT"), _DAYS[-21], _FRI, True)]
    assert source.raw_sha256 == raw.sha256
    assert source.listing_bytes == pin
    assert source.end_at is None
    from baibai_jobs.integration import us_split_starter, us_technical_input

    decoded = []
    read = us_technical_input.decode_current_listing_market

    def decode(body, market):
        decoded.append(body)
        return read(body, market)

    with monkeypatch.context() as patch:
        patch.setattr(us_split_starter, "decode_current_listing_market", decode)
        patch.setattr(us_technical_input, "decode_current_listing_market", decode)
        admitted = admit_us_split_starter(source, raw_day=raw)
    assert decoded == [pin]
    assert admitted is not None
    assert admitted.listing_sha256 == sha256(pin).hexdigest()
    assert len(admitted.rows) == 3
    assert {target.listing_key[1] for target in admitted.missing_current} == {
        "BRK.B",
        "EXT",
    }
    (model,) = admitted.models
    assert model.payload["ticker"] == "AAPL"
    assert model.payload["bar_count"] == 21
    assert model.payload["max_split_history_sessions"] == 21
    assert model.payload["history_scope_start"] == _DAYS[-21].isoformat()
    assert "older_price_basis" not in model.payload
    assert model.payload["price_path"]["observations"]["G60"]["window_return"] is None
    assert model.payload["moving_averages"]["sma_200bar"]["gap_ratio"] is None
    assert source == _acquire(pin, raw, failure="mixed_missing")[0]
    assert (
        admit_us_technical_input(
            listing_bytes=pin,
            captured_listing_sha256=sha256(pin).hexdigest(),
            calendars=[r for r, _ in source.calendars],
            captures=source.captures,
            cutoff=source.cutoff_at,
            closed_session_pin=True,
        )
        is None
    )


def test_real_raw_friday_survives_holiday_and_fixed_source_replay():
    prior = _DAYS[-2]  # Wednesday; Thanksgiving Thursday is not an eligible anchor.
    observed_at = _CLOSE - timedelta(days=(_FRI - prior).days)
    listing = _preclose_test_roster(observed_at)
    raw = _raw(listing, previous_session=prior)
    source, _, requests = _acquire(listing, raw, failure="mixed_missing")
    assert source is not None
    assert source.session == _FRI
    assert requests == [(("AAPL", "BRK.B", "EXT"), _DAYS[-21], _FRI, True)]
    admitted = admit_us_split_starter(source, raw_day=raw)
    assert admitted is not None
    assert admitted.listing_session == prior
    assert admitted.listing_received_at == observed_at
    assert admitted.price_session == _FRI
    assert admitted.closed_at == _CLOSE
    assert [item.listing_key for item in admitted.candidate_targets()] == [("XNAS", "AAPL")]

    wire = decode_wire(encode_source(source, raw=raw))
    assert split_previous_session(wire) == prior
    assert split_previous_session(wire.model_copy(update={"captures": ()})) == prior
    assert (
        split_previous_session(
            wire.model_copy(update={"raw_closed_at": wire.raw_closed_at + timedelta(minutes=1)})
        )
        is None
    )
    assert (
        replay_us_split_starter(
            source_from_wire(wire),
            raw_closed_at=wire.raw_closed_at,
            raw_expected=wire.raw_expected,
            raw_priced_symbols=wire.raw_priced_symbols,
        )
        == admitted
    )
    # A different receipt cannot be grafted onto existing vendor requests.
    older = _preclose_test_roster(observed_at - timedelta(days=1))
    assert admit_us_split_starter(replace(source, listing_bytes=older), raw_day=raw) is None
    latest = _preclose_test_roster(_CUTOFF - timedelta(seconds=1))
    accepted, _, observed_queries = _acquire(latest, raw)
    assert accepted is not None
    assert observed_queries == requests
    future = _preclose_test_roster(_CUTOFF + timedelta(seconds=1))
    denied, _, denied_requests = _acquire(future, raw)
    assert denied is None
    assert not denied_requests


@pytest.mark.parametrize("same_day", [False, True])
def test_fallback_keeps_actual_roster_session_through_split_writer_and_replay(same_day):
    previous = _DAYS[-2]
    observed_at = _CLOSE - timedelta(minutes=1) if same_day else _CLOSE - timedelta(days=3)
    pin = _preclose_test_roster(observed_at)
    raw = _raw(pin, previous_session=previous)
    source, _, _ = _acquire(pin, raw, failure="mixed_missing")
    assert source is not None
    wire = decode_wire(encode_source(source, raw=raw))
    technical = replay_us_split_starter(
        source_from_wire(wire),
        raw_closed_at=wire.raw_closed_at,
        raw_expected=wire.raw_expected,
        raw_priced_symbols=wire.raw_priced_symbols,
    )
    assert technical is not None
    assert technical.listing_received_at == observed_at
    assert technical.listing_session == observed_at.date()
    assert technical.price_session == _FRI
    assert [target.listing_key for target in technical.candidate_targets()] == [("XNAS", "AAPL")]


def test_split_starter_before_the_sip_delay_reads_no_provider():
    pin = _preclose_test_roster(_CLOSE - timedelta(minutes=5))
    raw = _raw(pin)

    def unexpected(_request):
        pytest.fail("US split traffic is not due before the historical SIP cutoff")

    with MockTransport(unexpected) as transport:
        assert (
            acquire_us_split_starter(
                listing_bytes=pin,
                raw_day=raw,
                credentials=AlpacaCredentials(*_AUTH),
                transport=transport,
                clock=lambda: _CLOSE + timedelta(minutes=16, microseconds=-1),
            )
            is None
        )


def test_split_starter_replays_the_timed_end_frozen_before_calendar_or_bars():
    pin = _preclose_test_roster(_CLOSE - timedelta(minutes=5))
    raw = _raw(pin)
    started = _CLOSE + timedelta(minutes=35)
    end = started - timedelta(minutes=16)
    now = started
    requests = []
    calendar = _provider([], [], [])

    def provider(request):
        nonlocal now
        parts = urlsplit(str(request.url))
        if parts.path == "/v2/calendar":
            now += timedelta(seconds=1)
            return calendar.handle_request(request)
        assert parts.path == "/v2/stocks/bars"
        query = parse_qs(parts.query)
        assert query["end"] == [end.isoformat().removesuffix("+00:00") + "Z"]
        assert query["adjustment"] == ["split"]
        assert query["feed"] == ["sip"]
        requests.append(str(request.url))
        now += timedelta(minutes=2)
        row = dict(t=f"{_FRI}T05:00:00Z", o=20, h=20, l=20, c=20, v=10)
        return _body(request, {"bars": {"AAPL": [row]}, "next_page_token": None})

    with calendar, MockTransport(provider) as transport:
        source = acquire_us_split_starter(
            listing_bytes=pin,
            raw_day=raw,
            credentials=AlpacaCredentials(*_AUTH),
            transport=transport,
            clock=lambda: now,
        )
    assert source is not None
    assert len(requests) == 1
    assert source.end_at == end
    assert source.cutoff_at > started
    assert source.captures[0].query.end == _FRI
    assert source.captures[0].query.end_at == end
    technical = admit_us_split_starter(source, raw_day=raw)
    assert technical is not None

    reused = source_from_wire(decode_wire(encode_source(source, raw=raw)))
    assert reused == source
    assert (
        replay_us_split_starter(
            reused,
            raw_closed_at=raw.day.closed_at,
            raw_expected=raw.day.expected,
            raw_priced_symbols=tuple(row.symbol for row in raw.day.bars),
        )
        == technical
    )

    # An otherwise identical frozen capture cannot claim a different interval
    # or turn a pre-delay receipt into valid historical evidence.
    assert (
        admit_us_split_starter(replace(source, end_at=end + timedelta(seconds=1)), raw_day=raw)
        is None
    )
    capture = reused.captures[0]
    page = capture.pages[0]
    early = replace(
        page, response=replace(page.response, received_at=started - timedelta(seconds=1))
    )
    different_capture = replace(capture, pages=(early,))
    assert (
        admit_us_split_starter(replace(reused, captures=(different_capture,)), raw_day=raw) is None
    )


def test_split_retains_the_raw_session_when_a_later_market_closes_mid_acquisition():
    prior = _DAYS[-2]
    observed_at = _CLOSE - timedelta(days=(_FRI - prior).days)
    listing = _preclose_test_roster(observed_at)
    raw = _raw(listing, previous_session=prior)
    instant = _CUTOFF

    def after_bar():
        nonlocal instant
        instant = _CUTOFF + timedelta(hours=8)  # Monday has now closed; Friday stays pinned.

    source, _, requests = _acquire(listing, raw, clock=lambda: instant, after_bar=after_bar)
    assert source is not None
    assert source.cutoff_at == instant > _CUTOFF
    assert requests[0][2] == source.session == _FRI
    assert admit_us_split_starter(source, raw_day=raw) is not None
    assert split_previous_session(decode_wire(encode_source(source, raw=raw))) == prior


@pytest.mark.parametrize("failure", ["bars_denied", "calendar_denied", "missing_terminal"])
def test_unverified_pages_cannot_become_observed_absences(capture, failure):
    pin, raw, _, _, _ = capture
    assert _acquire(pin, raw, failure=failure)[0] is None


def test_replay_checks_native_bytes_actual_close_and_cutoff(capture):
    _pin, raw, src, _, _ = capture
    r, w = src.calendars[0]
    c = src.captures[0]
    assert (
        admit_us_split_starter(
            replace(
                src,
                calendars=(
                    (r, replace(w, response=replace(w.response, body=b"[]"))),
                    *src.calendars[1:],
                ),
            ),
            raw_day=raw,
        )
        is None
    )
    assert admit_us_split_starter(replace(src, raw_sha256="0" * 64), raw_day=raw) is None
    assert (
        admit_us_split_starter(
            replace(src, captures=(replace(c, query=replace(c.query, adjustment="raw")),)),
            raw_day=raw,
        )
        is None
    )
    assert (
        admit_us_split_starter(replace(src, cutoff_at=_CLOSE - timedelta(minutes=1)), raw_day=raw)
        is None
    )
    future_bar = raw.day.bars[0].model_copy(
        update={"received_at": src.cutoff_at + timedelta(seconds=1)}
    )
    future = raw.model_copy(
        update={"day": raw.day.model_copy(update={"bars": (future_bar, *raw.day.bars[1:])})}
    )
    assert admit_us_split_starter(src, raw_day=future) is None


def test_next_owner_replays_one_producer_verified_receipt_without_raw_price_or_store_lookup(
    capture,
):
    _, raw, src, _, _ = capture
    raw_scope = dict(
        raw_closed_at=raw.day.closed_at,
        raw_expected=raw.day.expected,
        raw_priced_symbols=tuple(row.symbol for row in raw.day.bars),
    )
    technical = admit_us_split_starter(src, raw_day=raw)
    assert technical is not None
    assert replay_us_split_starter(src, **raw_scope) == technical
    for k, v in (
        ("raw_priced_symbols", ("AAPL", "AAPL")),
        ("raw_expected", 0),
        ("raw_closed_at", raw.day.closed_at + timedelta(minutes=1)),
    ):
        assert replay_us_split_starter(src, **{**raw_scope, k: v}) is None
    assert replay_us_split_starter(replace(src, raw_sha256="f" * 64), **raw_scope) is None


@pytest.mark.parametrize("kind", ["zero_volume", "missing"])
def test_missing_usable_raw_close_does_not_discard_split_model_or_create_candidate(capture, kind):
    pin, priced, priced_source, _, _ = capture
    # The identical adjusted close is present in both captures. Only the native
    # raw day says whether the corresponding listing has an eligible close.
    original = admit_us_split_starter(priced_source, raw_day=priced)
    assert original is not None
    assert [target.listing_key for target in original.candidate_targets()] == [("XNAS", "AAPL")]

    raw = _raw(pin, **{kind: "AAPL"})
    assert raw.day.unpriced_asset_ids == (UUID(int=1),)
    source, *_ = _acquire(pin, raw, failure="mixed_missing")
    assert source is not None
    admitted = admit_us_split_starter(source, raw_day=raw)
    assert admitted is not None
    assert admitted.models == original.models
    first, *others = admitted.rows
    assert first.target.listing_key == ("XNAS", "AAPL")
    assert first.technical.state == "unavailable"
    assert not first.technical.price_ready
    assert not first.missing_current  # The adjusted evidence is still stored.
    assert admitted.candidate_targets() == ()
    assert tuple(others) == original.rows[1:]

    wire = decode_wire(encode_source(source, raw=raw))
    assert wire.raw_sha256 == raw.sha256
    assert set(wire.raw_priced_symbols) == {row.symbol for row in raw.day.bars}
    assert (
        replay_us_split_starter(
            source_from_wire(wire),
            raw_closed_at=wire.raw_closed_at,
            raw_expected=wire.raw_expected,
            raw_priced_symbols=wire.raw_priced_symbols,
        )
        == admitted
    )


def test_retry_uses_new_capture_id_and_only_accepts_the_one_paced_replay(capture):
    pin, raw, baseline, _, _ = capture
    good = _provider([], [], [], failure="mixed_missing")
    attempts = []
    pauses = []

    def get(request):
        if urlsplit(str(request.url)).path == "/v2/stocks/bars":
            attempts.append(str(request.url))
            if len(attempts) == 1:
                return _body(request, {}, status=429)
        return good.handle_request(request)

    with good, MockTransport(get) as transport:
        source = acquire_us_split_starter(
            listing_bytes=pin,
            raw_day=raw,
            credentials=AlpacaCredentials(*_AUTH),
            transport=transport,
            clock=lambda: _CUTOFF,
            wait=pauses.append,
            monotonic_clock=lambda: 0.0,
        )
    assert source is not None
    assert source.captures[0].request_id == baseline.captures[0].request_id + "-retry"
    assert all(p.request_id == source.captures[0].request_id for p in source.captures[0].pages)
    assert len(attempts) == 2
    assert pauses == [60.0]
    assert admit_us_split_starter(source, raw_day=raw) is not None
    forged = replace(source.captures[0], request_id=source.captures[0].request_id + "-retry")
    assert admit_us_split_starter(replace(source, captures=(forged,)), raw_day=raw) is None


def test_current_targets_and_actual_raw_tickers_have_independent_membership(capture):
    _, raw, _, _, _ = capture
    # Received after the RAW close: "AAPL" now has another asset ID, and FRESH
    # has adjusted bars but never appeared in that closed day's RAW receipt.
    latest = prepare_alpaca_research_inventory(
        _receipt(
            _asset(401, "AAPL"),
            _asset(402, "FRESH"),
            received_at=_CUTOFF - timedelta(seconds=1),
        )
    ).current
    pin = encode_current_listing_master({"US": latest})
    source, _, queries = _acquire(pin, raw)
    assert source is not None
    assert queries == [(("AAPL", "FRESH"), _DAYS[-21], _FRI, True)]
    technical = admit_us_split_starter(source, raw_day=raw)
    assert technical is not None
    assert technical.listing_received_at > technical.closed_at
    assert technical.price_session == raw.day.session
    by_symbol = {row.target.listing_key[1]: row for row in technical.rows}
    assert by_symbol["AAPL"].target.instrument_id == f"us:alpaca:{UUID(int=401)}"
    assert by_symbol["AAPL"].technical.price_ready
    assert not by_symbol["FRESH"].technical.price_ready
    assert not by_symbol["FRESH"].missing_current
    assert {model.payload["ticker"] for model in technical.models} == {"AAPL", "FRESH"}

    wire = decode_wire(encode_source(source, raw=raw))
    assert wire.raw_priced_symbols == tuple(sorted(row.symbol for row in raw.day.bars))
    assert "FRESH" not in wire.raw_priced_symbols
    assert (
        replay_us_split_starter(
            source_from_wire(wire),
            raw_closed_at=wire.raw_closed_at,
            raw_expected=wire.raw_expected,
            raw_priced_symbols=wire.raw_priced_symbols,
        )
        == technical
    )


def test_partial_raw_keeps_its_good_symbol_independent_of_unverified_symbol(capture):
    pin, raw, _, _, _ = capture
    omitted = next(bar for bar in raw.day.bars if bar.symbol == "BRK.B")
    mixed_day = raw.day.model_copy(
        update={
            "bars": tuple(bar for bar in raw.day.bars if bar != omitted),
            "unverified": (omitted.asset_id,),
        }
    )
    mixed = save_alpaca_sip_day(_Store(), mixed_day)
    assert mixed is not None
    source, _, _ = _acquire(pin, mixed)
    assert source is not None
    technical = admit_us_split_starter(source, raw_day=mixed)
    assert technical is not None
    by_symbol = {row.target.listing_key[1]: row for row in technical.rows}
    assert by_symbol["AAPL"].technical.price_ready
    assert not by_symbol["BRK.B"].technical.price_ready
    assert not by_symbol["BRK.B"].missing_current
    assert "BRK.B" in {model.payload["ticker"] for model in technical.models}
