"""Exercise the production US job entry point with fake authorized provider and R2."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from urllib.parse import parse_qs, urlsplit
from uuid import UUID
from zoneinfo import ZoneInfo

import pytest
from httpx2 import MockTransport
from tests.helpers.r2_store import VerifiedMemoryR2Store
from tests.jobs.integration.test_alpaca_research_scope import _asset
from tests.jobs.integration.test_listing_master_current import _JP, _refresh, _Store
from tests.jobs.integration.test_us_daily_handoff import _ENV, _PRIVATE_HEADER, _whole
from tests.jobs.integration.test_us_daily_prices import _payload
from tests.jobs.integration.test_us_technical_input import _DAYS

from baibai_engine.data_collection.providers.alpaca_assets import AlpacaAssetsReceipt
from baibai_engine.data_collection.providers.alpaca_calendar import USRegularSession
from baibai_engine.data_collection.providers.alpaca_sip_native import PREFIX, read_alpaca_sip_day
from baibai_engine.machine_analysis.observations.stocks.alpaca_listing_input import (
    prepare_alpaca_research_inventory,
)
from baibai_engine.machine_analysis.observations.stocks.listing_master_file import (
    encode_current_listing_master,
)
from baibai_engine.storage.objects.r2 import LakeCASConflict, R2OperationStopped
from baibai_jobs.integration import listing_master_current, us_market_daily
from baibai_jobs.integration.listing_master_current import (
    LISTING_MASTER_CURRENT_KEY,
    apply_listing_market_update,
    read_current_listing_master,
)
from baibai_jobs.integration.us_previous_listing import (
    US_PREVIOUS_LISTING_KEY,
    read_previous_us_listing,
    save_previous_us_listing,
)

_TUE = date(2026, 11, 24)
_WED = date(2026, 11, 25)
_FRI = date(2026, 11, 27)
_MON = date(2026, 11, 30)
_NEXT_TUE = date(2026, 12, 1)
_TUE_ORIGIN = datetime(2026, 11, 24, 13, 43, tzinfo=UTC)
_WED_ORIGIN = datetime(2026, 11, 25, 13, 43, tzinfo=UTC)
_FRI_ORIGIN = datetime(2026, 11, 27, 13, 43, tzinfo=UTC)
_MON_ORIGIN = datetime(2026, 11, 30, 13, 43, tzinfo=UTC)
_MON_CLOSE = datetime(2026, 11, 30, 21, tzinfo=UTC)
_NEXT_TUE_ORIGIN = datetime(2026, 12, 1, 13, 43, tzinfo=UTC)
_SHORT_CLOSE = datetime(2026, 11, 27, 18, tzinfo=UTC)
_FRIDAY_PRICE_BASIS = {
    "session": _FRI.isoformat(),
    "closed_at": _SHORT_CLOSE.isoformat(),
    "listing_session": _WED.isoformat(),
    "listing_received_at": _WED_ORIGIN.isoformat(),
}
_ROWS = [
    _asset(1, "AAPL", name="fixture-display"),
    _asset(2, "ETF", "ARCA", tradable=False),
    _asset(3, "ZZZZ", "OTC"),
]
_CALENDAR = {
    _TUE: {"date": _TUE.isoformat(), "open": "09:30", "close": "16:00"},
    _WED: {"date": _WED.isoformat(), "open": "09:30", "close": "16:00"},
    _FRI: {"date": _FRI.isoformat(), "open": "09:30", "close": "13:00"},
    _MON: {"date": _MON.isoformat(), "open": "09:30", "close": "16:00"},
    _NEXT_TUE: {"date": _NEXT_TUE.isoformat(), "open": "09:30", "close": "16:00"},
}
_UNRELATED = "lake/pointers/market/current.json"


class _NativeStore(_Store, VerifiedMemoryR2Store):
    def close(self):
        pass


def _seed_listing(store, received_at, assets):
    receipt = AlpacaAssetsReceipt(received_at, json.dumps(assets).encode())
    apply_listing_market_update(
        store,
        "US",
        lambda previous: prepare_alpaca_research_inventory(receipt, previous=previous).current,
    )


def _seed_outgoing(store, received_at, assets):
    save_previous_us_listing(store, read_current_listing_master(store)["US"])
    _seed_listing(store, received_at, assets)


def _seed_master_roll():
    store = _NativeStore()
    _refresh(store, "JP", (_JP,))
    _seed_listing(store, _WED_ORIGIN, _ROWS)
    _seed_outgoing(store, _FRI_ORIGIN, _ROWS)
    receipt = AlpacaAssetsReceipt(_MON_ORIGIN, json.dumps([*_ROWS, _asset(4, "NEW")]).encode())
    session = USRegularSession(_MON, _MON_ORIGIN.replace(hour=14, minute=30), _MON_CLOSE)
    return store, receipt, session


def test_oversized_current_master_keeps_current_and_previous_us_objects(monkeypatch):
    store, receipt, session = _seed_master_roll()
    whole = store.values[LISTING_MASTER_CURRENT_KEY]
    previous = store.values[US_PREVIOUS_LISTING_KEY]
    before = store.put_keys.copy()
    entries = read_current_listing_master(store)
    outgoing = entries["US"]
    entries["US"] = prepare_alpaca_research_inventory(receipt, previous=outgoing).current
    exact_size = len(encode_current_listing_master(entries))

    assert len(whole.body) < exact_size - 1
    monkeypatch.setattr(listing_master_current, "LISTING_MASTER_MAX_BYTES", exact_size - 1)
    with pytest.raises(ValueError, match="invalid private JSON payload size"):
        us_market_daily._refresh_current_master(store, receipt, session)
    assert store.values[LISTING_MASTER_CURRENT_KEY] == whole
    assert store.values[US_PREVIOUS_LISTING_KEY] == previous
    assert store.put_keys == before

    monkeypatch.setattr(listing_master_current, "LISTING_MASTER_MAX_BYTES", exact_size)
    assert us_market_daily._refresh_current_master(store, receipt, session)["status"] == "updated"
    assert read_current_listing_master(store) == entries
    retained = read_previous_us_listing(store)
    assert retained is not None
    assert retained[1] == outgoing
    assert store.put_keys == [*before, US_PREVIOUS_LISTING_KEY, LISTING_MASTER_CURRENT_KEY]


def test_us_master_retries_after_concurrent_jp_cas_without_replacing_previous_twice():
    store, receipt, session = _seed_master_roll()
    outgoing = read_current_listing_master(store)["US"]
    new_jp = replace(_JP, key=("XTKS", "72200"))
    before = len(store.put_keys)

    def refresh_jp():
        assert _refresh(store, "JP", (_JP, new_jp), day=_MON, received=_MON_ORIGIN) == "updated"

    # Schedule the concurrent JP write after retaining the previous US partition.
    store.before_put = lambda: setattr(store, "before_put", refresh_jp)
    assert us_market_daily._refresh_current_master(store, receipt, session)["status"] == "updated"

    current = read_current_listing_master(store)
    assert {row.key for row in current["JP"].slice.rows} == {_JP.key, new_jp.key}
    assert current["US"].received_at == receipt.received_at
    aapl = next(row for row in current["US"].slice.rows if row.key == ("XNAS", "AAPL"))
    assert aapl.identity_observed_at == _WED_ORIGIN
    retained = read_previous_us_listing(store)
    assert retained is not None
    assert retained[1] == outgoing
    assert store.put_keys[before:] == [
        US_PREVIOUS_LISTING_KEY,
        LISTING_MASTER_CURRENT_KEY,  # the concurrent JP write
        LISTING_MASTER_CURRENT_KEY,  # the stale ETag failed
        LISTING_MASTER_CURRENT_KEY,  # the rebased US write kept JP's partition
    ]


@pytest.fixture
def run(monkeypatch, capsys):
    monkeypatch.setattr(us_market_daily, "USSecDailySource", lambda *_args, **_kw: None)
    for name, value in _ENV.items():
        monkeypatch.setenv(name, value)
    store = _NativeStore()
    _refresh(store, "JP", (_JP,))
    store.store_object(_UNRELATED, b"do not write Machine")
    original_jp = read_current_listing_master(store)["JP"]

    def invoke(
        stamp=_MON_ORIGIN,
        *,
        received_at=_WED_ORIGIN,
        outgoing_at=None,
        origin=None,
        event="schedule",
        calendar_status=200,
        assets_status=200,
        bars_status=200,
        bars_session=_FRI,
        bars_end=None,
        quoted=("AAPL", "ETF"),
        close_after_assets=None,
        assets=_ROWS,
        outgoing_assets=None,
        bars_reply=None,
        split_reply=None,
        identity_seen=None,
        clock_ref=None,
        capture_sec_identity=None,
        seed_sec=None,
        sec_reply=None,
    ):
        if identity_seen is not None:
            first = AlpacaAssetsReceipt(identity_seen, json.dumps(assets).encode())
            apply_listing_market_update(
                store, "US", lambda _: prepare_alpaca_research_inventory(first).current
            )
        if received_at is not None:
            _seed_listing(store, received_at, assets)
        if outgoing_at is not None:
            _seed_outgoing(
                store, outgoing_at, assets if outgoing_assets is None else outgoing_assets
            )
        if seed_sec is not None:
            seed_sec(store)
        calls = []
        clock = [stamp] if clock_ref is None else clock_ref

        def provider(request):
            url = urlsplit(str(request.url))
            if sec_reply is not None and url.hostname in {"www.sec.gov", "data.sec.gov"}:
                return sec_reply(request, store)
            path = url.path
            q = parse_qs(urlsplit(str(request.url)).query)
            technical = (
                path == "/v2/calendar"
                and (date.fromisoformat(q["end"][0]) - date.fromisoformat(q["start"][0])).days > 7
            ) or q.get("adjustment") == ["split"]
            if technical:
                # Existing assertions below count unchanged raw/master traffic; optional source
                # traffic is recorded separately by the real CLI boundary tests.
                return (
                    split_reply(request, store) if split_reply else _whole(request, {}, status=403)
                )
            calls.append(path)
            assert request.method == "GET"
            assert request.headers["APCA-API-KEY-ID"] == _ENV["APCA_API_KEY_ID"]
            if path == "/v2/calendar":
                params = parse_qs(urlsplit(str(request.url)).query)
                assert len(params["end"]) == 1
                start, end = map(date.fromisoformat, (params["start"][0], params["end"][0]))
                rows = [row for day, row in _CALENDAR.items() if start <= day <= end]
                return _whole(request, rows, status=calendar_status)
            if path == "/v2/assets":
                if close_after_assets is not None:
                    clock[:] = [close_after_assets]
                return _whole(request, assets, status=assets_status)
            assert path == "/v2/stocks/bars"
            query = parse_qs(urlsplit(str(request.url)).query)
            assert query["start"] == [bars_session.isoformat()]
            assert query["end"] == [bars_end or bars_session.isoformat()]
            assert query["asof"] == ["-"]
            assert query["feed"] == ["sip"]
            assert query["adjustment"] == ["raw"]
            if bars_reply is not None:
                return bars_reply(request, query["symbols"][0].split(","))
            assert query["symbols"] == ["AAPL,ETF"]
            return _whole(request, _payload(quoted, day=bars_session), status=bars_status)

        def transport(*, trust_env, retries):
            assert (trust_env, retries) == (False, 0)
            return MockTransport(provider)

        def bucket(*, bucket, verify_put_with_head):
            assert bucket == "baibai-stores"
            assert verify_put_with_head is False
            return store

        monkeypatch.delenv("R2_STORES_BUCKET", raising=False)
        monkeypatch.setattr(us_market_daily, "HTTPTransport", transport)
        monkeypatch.setattr(us_market_daily, "Boto3R2Store", bucket)
        monkeypatch.setattr(us_market_daily, "_now", lambda: clock[0])
        result = us_market_daily.main(
            ["--run-created-at", (origin or stamp).isoformat(), "--event", event],
            capture_sec_identity=capture_sec_identity,
        )
        output = capsys.readouterr()
        assert not output.err
        assert all(
            s not in output.out for s in (*_ENV.values(), _PRIVATE_HEADER, "fixture-display")
        )
        assert read_current_listing_master(store)["JP"] == original_jp
        assert store.values[_UNRELATED].body == b"do not write Machine"
        assert not store.delete_keys
        return result, json.loads(output.out), calls, store

    return invoke


def test_expired_scheduled_run_reports_its_reason_before_any_source_or_put(run):
    origin = datetime(2026, 12, 2, 11, 59, 31, tzinfo=UTC)
    code, report, calls, store = run(
        origin + timedelta(seconds=22), origin=origin, event="schedule", received_at=None
    )
    assert code == 1
    assert report == {"status": "failed", "reason": "run_origin_expired"}
    assert calls == []
    assert set(store.values) == {LISTING_MASTER_CURRENT_KEY, _UNRELATED}
    assert store.put_keys == [LISTING_MASTER_CURRENT_KEY]


def test_same_ny_day_uses_a_delayed_timestamp_without_changing_the_price_close(run):
    stamp = datetime(2026, 12, 1, 0, 34, 33, tzinfo=UTC)
    code, report, calls, store = run(
        stamp,
        event="workflow_dispatch",
        received_at=_FRI_ORIGIN,
        bars_session=_MON,
        bars_end="2026-12-01T00:18:33Z",
    )
    assert code == 0
    assert calls == ["/v2/calendar", "/v2/assets", "/v2/stocks/bars"]
    prices = report["sip_prices"]
    assert prices["status"] == "saved"
    assert prices["closed_at"] == _MON_CLOSE.isoformat()
    assert prices["sip_request_end_at"] == "2026-12-01T00:18:33+00:00"
    saved = read_alpaca_sip_day(store, session=_MON)
    assert saved is not None
    assert saved.day.closed_at == _MON_CLOSE


def test_price_attempt_before_delayed_close_does_not_report_missing_bars(run):
    stamp = _MON_CLOSE + timedelta(minutes=15, seconds=59)
    code, report, calls, store = run(
        stamp,
        event="workflow_dispatch",
        received_at=_FRI_ORIGIN,
        bars_session=_MON,
    )
    assert code == 1
    assert calls == ["/v2/calendar", "/v2/assets"]
    assert report["sip_prices"]["status"] == "pending_historical_sip"
    assert "missing" not in report["sip_prices"]
    assert read_alpaca_sip_day(store, session=_MON) is None
    assert report["listing_master"]["status"] == "updated"


def _raw_reply(quoted, *, without_usable_volume):
    def reply(request, symbols):
        assert symbols == ["AAPL", "ETF"]
        body = _payload(quoted)
        for symbol in without_usable_volume:
            body["bars"][symbol] = [{**body["bars"][symbol][0], "v": 0}]
        return _whole(request, body)

    return reply


@pytest.mark.parametrize("reports_zero_volume", [False, True])
def test_monday_saves_friday_short_close_from_wednesday_before_refresh_without_reacquiring(
    run, reports_zero_volume
):
    no_volume = ("ETF",) if reports_zero_volume else ()
    result, report, calls, store = run(
        bars_reply=_raw_reply(("AAPL", *no_volume), without_usable_volume=no_volume),
        outgoing_at=_FRI_ORIGIN,
        outgoing_assets=[_asset(101, "AAPL", "NYSE"), _asset(102, "NEXT")],
    )
    assert result == 0
    assert calls == ["/v2/calendar", "/v2/assets", "/v2/stocks/bars"]
    saved = read_alpaca_sip_day(store, session=_FRI)
    assert saved is not None
    assert report == {
        "split_technical": "source_unavailable",
        "sip_prices": {
            "status": "saved",
            **_FRIDAY_PRICE_BASIS,
            "scope_sha256": saved.day.scope_sha256,
            "expected": 2,
            "observed": 1,
            "zero_volume": int(reports_zero_volume),
            "missing": int(not reports_zero_volume),
            "unverified": 0,
        },
        "listing_master": {
            "status": "updated",
            "session": _MON.isoformat(),
            "received_at": _MON_ORIGIN.isoformat(),
            "received_assets": 3,
        },
    }
    assert saved.day.closed_at == _SHORT_CLOSE
    assert saved.day.bars[0].symbol == "AAPL"
    assert saved.day.bars[0].asset_id == UUID(int=1)
    assert [row.symbol for row in saved.day.zero_volume] == list(no_volume)
    assert all(row.close > 0 and row.volume == 0 for row in saved.day.zero_volume)
    assert read_current_listing_master(store)["US"].slice.session == _MON
    retained = read_previous_us_listing(store)
    assert retained is not None
    assert retained[1].slice.session == _FRI
    assert retained[1].received_at == _FRI_ORIGIN
    assert store.put_keys.index(f"{PREFIX}{_FRI.isoformat()}.json") < len(store.put_keys) - 1
    assert store.put_keys[-1] == LISTING_MASTER_CURRENT_KEY
    before = store.put_keys.copy()
    result, report, calls, _ = run(received_at=None)
    assert result == 0
    assert calls == ["/v2/calendar"]
    assert report["sip_prices"]["status"] == "already_saved"
    assert report["sip_prices"]["listing_session"] == _WED.isoformat()
    assert report["listing_master"]["status"] == "already_current"
    assert store.put_keys == before


def test_consecutive_rotations_reuse_only_the_preceding_roster_and_real_receipt(run):
    # Friday may be observed after its half-day close and still serve Monday.
    friday_received = _SHORT_CLOSE + timedelta(minutes=1)
    friday = [_asset(101, "NEW"), _asset(102, "NEXT")]
    code, report, _, store = run(outgoing_at=friday_received, outgoing_assets=friday)
    assert code == 0
    assert report["sip_prices"]["listing_session"] == _WED.isoformat()

    def second(request, symbols):
        assert symbols == ["NEW", "NEXT"]
        return _whole(request, _payload(symbols, day=_MON))

    code, report, calls, store = run(
        _NEXT_TUE_ORIGIN,
        received_at=None,
        bars_session=_MON,
        bars_reply=second,
    )
    assert code == 0
    assert calls == ["/v2/calendar", "/v2/assets", "/v2/stocks/bars"]
    assert report["sip_prices"]["session"] == _MON.isoformat()
    assert report["sip_prices"]["closed_at"] == _MON_CLOSE.isoformat()
    assert report["sip_prices"]["listing_session"] == _FRI.isoformat()
    assert report["sip_prices"]["listing_received_at"] == friday_received.isoformat()
    saved = read_alpaca_sip_day(store, session=_MON)
    assert saved is not None
    assert {row.asset_id for row in saved.day.bars} == {UUID(int=101), UUID(int=102)}
    assert read_current_listing_master(store)["US"].slice.session == _NEXT_TUE
    retained = read_previous_us_listing(store)
    assert retained is not None
    assert retained[1].slice.session == _MON
    assert [key for key in store.values if key.startswith("market/listing-master/")] == [
        LISTING_MASTER_CURRENT_KEY,
        US_PREVIOUS_LISTING_KEY,
    ]


@pytest.mark.parametrize("stamp", [_MON_ORIGIN, _FRI_ORIGIN + timedelta(days=1)])
@pytest.mark.parametrize("reports_zero_volume", [False, True])
def test_full_missing_universe_is_not_price_success_even_on_idempotent_replay(
    run, stamp, reports_zero_volume
):
    no_volume = ("AAPL", "ETF") if reports_zero_volume else ()
    code, report, _, store = run(
        stamp, bars_reply=_raw_reply(no_volume, without_usable_volume=no_volume)
    )
    assert code == 1
    saved = read_alpaca_sip_day(store, session=_FRI)
    assert saved is not None
    prices = {
        "status": "no_observations",
        **_FRIDAY_PRICE_BASIS,
        "scope_sha256": saved.day.scope_sha256,
        "expected": 2,
        "observed": 0,
        "zero_volume": len(no_volume),
        "missing": 2 - len(no_volume),
        "unverified": 0,
    }
    assert report["sip_prices"] == prices
    assert report["split_technical"] == "raw_unavailable"
    assert len(saved.day.missing) == 2 - len(no_volume)
    assert len(saved.day.zero_volume) == len(no_volume)
    assert not saved.day.unverified

    writes = store.put_keys.copy()
    code, replay, calls, _ = run(stamp, received_at=None)
    assert code == 1
    assert replay["sip_prices"] == prices
    assert calls == ["/v2/calendar"]
    assert store.put_keys == writes
    assert read_alpaca_sip_day(store, session=_FRI) == saved


@pytest.fixture
def partial_day(run):
    stamp = datetime(2026, 11, 28, 13, 43, tzinfo=UTC)
    assets = [_asset(n + 1, f"S{n:02d}") for n in range(41)]
    groups = []

    def first(request, symbols):
        groups.append(symbols[0])
        body = _payload(s for s in symbols if s != "S05")
        if "S27" in symbols:
            body["bars"]["S27"] = [{**body["bars"]["S27"][0], "v": -1}]
        return _whole(request, body)

    code, report, _, store = run(stamp, assets=assets, bars_reply=first)
    assert code == 1
    assert report["sip_prices"]["status"] == "partial"
    assert groups == ["S00", "S20", "S40"]
    saved = read_alpaca_sip_day(store, session=_FRI)
    assert saved is not None
    assert (len(saved.day.bars), len(saved.day.missing), len(saved.day.unverified)) == (20, 1, 20)
    return stamp, assets, store, saved


def test_partial_same_pin_fetches_only_unverified_groups(run, partial_day):
    stamp, _, store, saved = partial_day
    starts = []

    def denied(request, symbols):
        starts.append(symbols[0])
        return _whole(request, {}, status=403)

    def healthy(request, symbols):
        starts.append(symbols[0])
        return _whole(request, _payload(symbols))

    puts = store.put_keys.copy()
    code, report, _, _ = run(stamp, received_at=None, bars_reply=denied)
    assert code == 1
    assert report["sip_prices"]["http_errors"] == [403]
    assert starts == ["S20"]
    assert store.put_keys == puts
    assert read_alpaca_sip_day(store, session=_FRI) == saved

    starts.clear()
    code, report, _, _ = run(stamp, received_at=None, bars_reply=healthy)
    assert code == 0
    assert report["sip_prices"]["status"] == "saved"
    assert starts == ["S20"]
    repaired = read_alpaca_sip_day(store, session=_FRI)
    assert repaired is not None
    assert repaired.day.scope_sha256 == saved.day.scope_sha256
    assert len(repaired.day.bars) == 40
    assert repaired.day.missing == saved.day.missing
    assert not repaired.day.unverified
    assert all(bar in repaired.day.bars for bar in saved.day.bars)

    starts.clear()
    puts = store.put_keys.copy()
    code, report, _, _ = run(stamp, received_at=None, bars_reply=healthy)
    assert code == 0
    assert report["sip_prices"]["status"] == "already_saved"
    assert starts == []
    assert store.put_keys == puts
    assert read_alpaca_sip_day(store, session=_FRI) == repaired


@pytest.mark.parametrize("wrong_pin", [False, True])
def test_partial_retry_after_master_rotation_uses_the_original_pending_scope(run, wrong_pin):
    from baibai_jobs.integration.us_split_current import SPLIT_RETRY_LISTING_KEY

    assets = [_asset(n + 1, f"S{n:02d}") for n in range(41)]
    rotated = assets.copy()
    rotated[27] = _asset(200, "S27", "NYSE")

    def seed_prior(store):
        _seed_listing(store, _WED_ORIGIN, assets)
        _seed_outgoing(store, _FRI_ORIGIN, assets)

    def first(request, symbols):
        body = _payload(s for s in symbols if s != "S05")
        if "S27" in symbols:
            body["bars"]["S27"][0]["v"] = -1
        return _whole(request, body)

    code, report, _, store = run(
        received_at=None, assets=rotated, seed_sec=seed_prior, bars_reply=first
    )
    assert code == 1
    assert report["sip_prices"]["status"] == "partial"
    assert report["listing_master"]["status"] == "updated"
    today = read_current_listing_master(store)["US"]
    assert today.slice.session == _MON
    assert any(row.key == ("XNYS", "S27") for row in today.slice.rows)
    prior_day = read_alpaca_sip_day(store, session=_FRI)
    assert prior_day is not None
    assert len(prior_day.day.unverified) == 20
    assert store.put_keys[-3:] == [
        SPLIT_RETRY_LISTING_KEY,
        US_PREVIOUS_LISTING_KEY,
        LISTING_MASTER_CURRENT_KEY,
    ]

    if wrong_pin:
        body = json.loads(store.values[SPLIT_RETRY_LISTING_KEY].body)
        (row,) = [row for row in body["US"]["slice"]["rows"] if row["key"] == ["XNAS", "S27"]]
        row["instrument_id"] = f"us:alpaca:{UUID(int=200)}"
        store.store_object(SPLIT_RETRY_LISTING_KEY, json.dumps(body).encode())
    before = store.put_keys.copy()
    requested = []

    def healthy(request, symbols):
        requested.append(symbols)
        return _whole(request, _payload(symbols))

    code, report, calls, _ = run(received_at=None, bars_reply=healthy)
    if wrong_pin:
        assert code == 1
        assert report["sip_prices"]["status"] == "previous_listing_unavailable"
        assert report["split_retry_pin"] == "unavailable:ValueError"
        assert calls == ["/v2/calendar"]
        assert not requested
        assert store.put_keys == before
        assert read_alpaca_sip_day(store, session=_FRI) == prior_day
        return

    assert code == 0
    assert report["sip_prices"]["status"] == "saved"
    assert report["split_retry_pin"] == "reused"
    assert report["listing_master"]["status"] == "already_current"
    assert calls == ["/v2/calendar", "/v2/stocks/bars"]
    assert requested == [[f"S{n:02d}" for n in range(20, 40)]]
    assert store.put_keys == [*before, f"{PREFIX}{_FRI}.json"]
    assert read_current_listing_master(store)["US"] == today
    repaired = read_alpaca_sip_day(store, session=_FRI)
    assert repaired is not None
    assert repaired.day.scope_sha256 == prior_day.day.scope_sha256
    assert repaired.day.missing == prior_day.day.missing
    assert all(bar in repaired.day.bars for bar in prior_day.day.bars)
    assert not repaired.day.unverified
    (changed,) = [bar for bar in repaired.day.bars if bar.symbol == "S27"]
    assert (changed.mic, changed.asset_id) == ("XNAS", UUID(int=28))


def test_partial_same_count_changed_identity_fails_before_any_bars_request(run, partial_day):
    stamp, assets, store, saved = partial_day
    assets[27] = _asset(200, "S27")
    changed = AlpacaAssetsReceipt(_WED_ORIGIN + timedelta(minutes=1), json.dumps(assets).encode())
    apply_listing_market_update(
        store,
        "US",
        lambda prior: prepare_alpaca_research_inventory(changed, previous=prior).current,
    )
    puts = store.put_keys.copy()
    code, report, calls, _ = run(
        stamp, received_at=None, bars_reply=lambda r, s: _whole(r, _payload(s))
    )
    assert code == 1
    assert report["sip_prices"] == {"status": "failed", "reason": "ValueError"}
    assert calls == ["/v2/calendar"]
    assert store.put_keys == puts
    assert read_alpaca_sip_day(store, session=_FRI) == saved


def test_weekend_has_no_master_update_and_reuses_last_closed_friday(run):
    stamp = datetime(2026, 11, 28, 13, 43, tzinfo=UTC)
    result, report, calls, store = run(stamp, outgoing_at=_FRI_ORIGIN)
    assert result == 0
    assert calls == ["/v2/calendar", "/v2/stocks/bars"]
    assert report["listing_master"] == {"status": "market_closed", "session": "2026-11-28"}
    saved = read_alpaca_sip_day(store, session=_FRI)
    assert saved is not None
    assert report["sip_prices"] == {
        "status": "saved",
        **_FRIDAY_PRICE_BASIS,
        "scope_sha256": saved.day.scope_sha256,
        "expected": 2,
        "observed": 2,
        "zero_volume": 0,
        "missing": 0,
        "unverified": 0,
    }
    assert read_current_listing_master(store)["US"].slice.session == _FRI


@pytest.mark.parametrize("prior", [None, _SHORT_CLOSE])
def test_missing_or_postclose_master_does_not_attest_the_price_scope(run, prior):
    result, report, calls, store = run(received_at=prior)
    assert result == 1
    assert calls == ["/v2/calendar", "/v2/assets"]
    assert report["sip_prices"] == {
        "status": "previous_listing_unavailable",
        "session": _FRI.isoformat(),
        "closed_at": _SHORT_CLOSE.isoformat(),
        "expected_listing_session": _WED.isoformat(),
    }
    assert report["listing_master"]["status"] == "updated"
    assert read_alpaca_sip_day(store, session=_FRI) is None


@pytest.mark.parametrize(
    ("receipt", "warning"), [(_TUE_ORIGIN, "older_master"), (_FRI_ORIGIN, "same_day_master")]
)
def test_verified_fallback_master_collects_prices_with_real_date_and_warning(
    run, caplog, receipt, warning
):
    code, report, calls, store = run(received_at=receipt)
    assert code == 0, report
    prices = report["sip_prices"]
    assert prices["status"] == "saved"
    assert prices["listing_session"] == receipt.date().isoformat()
    assert prices["listing_received_at"] == receipt.isoformat()
    assert prices["expected_listing_session"] == _WED.isoformat()
    assert prices["listing_warning"] == warning
    assert prices["session"] == _FRI.isoformat()
    assert "listing master" in caplog.text
    assert calls == ["/v2/calendar", "/v2/assets", "/v2/stocks/bars"]
    assert read_alpaca_sip_day(store, session=_FRI) is not None


def test_unbound_old_retry_does_not_displace_newer_eligible_master(run):
    from baibai_jobs.integration.us_split_current import SPLIT_RETRY_LISTING_KEY

    def seed_retry(store):
        listing = prepare_alpaca_research_inventory(
            AlpacaAssetsReceipt(_TUE_ORIGIN, json.dumps([_asset(9, "OLD")]).encode())
        ).current
        store.store_object(SPLIT_RETRY_LISTING_KEY, encode_current_listing_master({"US": listing}))

    code, report, calls, _ = run(received_at=_FRI_ORIGIN, seed_sec=seed_retry)
    assert code == 0, report
    assert report["sip_prices"]["status"] == "saved"
    assert report["sip_prices"]["listing_session"] == _FRI.isoformat()
    assert report["sip_prices"]["listing_warning"] == "same_day_master"
    assert "split_retry_pin" not in report
    assert "/v2/stocks/bars" in calls


def test_older_retry_for_a_different_scope_does_not_block_the_saved_fallback(run):
    from baibai_jobs.integration.us_split_current import SPLIT_RETRY_LISTING_KEY

    def seed_retry(store):
        listing = prepare_alpaca_research_inventory(
            AlpacaAssetsReceipt(_TUE_ORIGIN, json.dumps([_asset(9, "OLDER")]).encode())
        ).current
        store.store_object(SPLIT_RETRY_LISTING_KEY, encode_current_listing_master({"US": listing}))

    _, first, calls, store = run(received_at=_FRI_ORIGIN, assets_status=403, seed_sec=seed_retry)
    assert first["sip_prices"]["status"] == "saved"
    assert first["sip_prices"]["listing_session"] == _FRI.isoformat()
    assert calls == ["/v2/calendar", "/v2/assets", "/v2/stocks/bars"]
    saved = read_alpaca_sip_day(store, session=_FRI)
    assert saved is not None
    assert not saved.day.unverified
    prior_puts = store.put_keys.copy()

    _, replay, calls, _ = run(received_at=None, assets_status=403)
    assert replay["sip_prices"]["status"] == "already_saved"
    assert replay["sip_prices"]["listing_session"] == _FRI.isoformat()
    assert replay["sip_prices"]["listing_warning"] == "same_day_master"
    assert "scope_status" not in replay["sip_prices"]
    assert replay["split_technical"] == "source_unavailable"  # The optional source reply is 403.
    assert "split_retry_pin" not in replay
    assert calls == ["/v2/calendar", "/v2/assets"]
    assert read_alpaca_sip_day(store, session=_FRI) == saved
    assert store.put_keys == prior_puts


@pytest.mark.parametrize("partial", [False, True])
def test_saved_scope_reuses_retained_older_master_when_newer_eligible_master_differs(run, partial):
    from baibai_jobs.integration.us_split_current import SPLIT_RETRY_LISTING_KEY

    assets = [_asset(n + 1, f"S{n:02d}") for n in range(41)] if partial else _ROWS

    def initial(request, symbols):
        body = _payload(symbols)
        if partial and "S27" in symbols:
            body["bars"]["S27"][0]["v"] = -1
        return _whole(request, body)

    saturday = _FRI_ORIGIN + timedelta(days=1)
    _, first, _, store = run(saturday, received_at=_TUE_ORIGIN, assets=assets, bars_reply=initial)
    assert first["sip_prices"]["status"] == ("partial" if partial else "saved")
    assert SPLIT_RETRY_LISTING_KEY not in store.values  # No master advance on Saturday.
    original = read_alpaca_sip_day(store, session=_FRI)
    assert original is not None

    def seed_newer(store):
        _seed_outgoing(store, _FRI_ORIGIN, [*assets, _asset(200, "NEW")])
        assert read_current_listing_master(store)["US"].slice.session == _FRI
        retained = read_previous_us_listing(store)
        assert retained is not None
        assert retained[1].slice.session == _TUE

    resumed = []

    def resume(request, symbols):
        resumed.append(symbols)
        return _whole(request, _payload(symbols))

    _, replay, calls, store = run(
        received_at=None, assets_status=403, seed_sec=seed_newer, bars_reply=resume
    )
    assert replay["sip_prices"]["status"] == ("saved" if partial else "already_saved")
    assert replay["sip_prices"]["session"] == _FRI.isoformat()
    assert replay["sip_prices"]["listing_session"] == _TUE.isoformat()
    assert replay["sip_prices"]["listing_received_at"] == _TUE_ORIGIN.isoformat()
    assert replay["sip_prices"]["expected_listing_session"] == _WED.isoformat()
    assert replay["sip_prices"]["listing_warning"] == "older_master"
    assert replay["sip_prices"]["scope_sha256"] == original.day.scope_sha256
    restored = read_alpaca_sip_day(store, session=_FRI)
    assert restored is not None
    if partial:
        assert calls == ["/v2/calendar", "/v2/assets", "/v2/stocks/bars"]
        assert resumed == [[f"S{n:02d}" for n in range(20, 40)]]
        assert not restored.day.unverified
        assert all(bar in restored.day.bars for bar in original.day.bars)
    else:
        assert calls == ["/v2/calendar", "/v2/assets"]
        assert not resumed
        assert restored == original


def test_older_master_does_not_override_the_store_stop(run, monkeypatch):
    def stop(*_args, **_kwargs):
        raise R2OperationStopped("fixture store stop")

    monkeypatch.setattr(us_market_daily, "read_us_split_retry_listing", stop)
    code, report, calls, store = run(received_at=_TUE_ORIGIN)
    assert code == 1
    assert report["sip_prices"] == {"status": "failed", "reason": "R2OperationStopped"}
    assert "/v2/stocks/bars" not in calls
    assert read_alpaca_sip_day(store, session=_FRI) is None


@pytest.mark.parametrize(
    ("cause", "expected"),
    [("permission_denied", 41), ("recent_sip_denied", 41), ("nonterminal_page", 2)],
)
def test_unverified_price_attempt_reports_known_scope_while_master_moves_forward(
    run, cause, expected
):
    def bars_reply(request, symbols):
        if cause == "permission_denied":
            return _whole(request, {}, status=403)
        if cause == "recent_sip_denied":
            return _whole(
                request,
                {
                    "message": "subscription does not permit querying recent SIP data",
                    "code": "40310000",
                    "details": _PRIVATE_HEADER,
                },
                status=403,
            )
        # A positive row without a terminal cursor is not evidence of any close.
        body = _payload(symbols[:1])
        del body["next_page_token"]
        return _whole(request, body)

    assets = [_asset(n + 1, f"S{n:02d}") for n in range(expected)] if expected > 2 else _ROWS
    result, report, calls, store = run(bars_reply=bars_reply, assets=assets)
    assert result == 1
    # Permission denial stops the first request; later groups are unverified, not missing.
    assert calls == ["/v2/calendar", "/v2/assets", "/v2/stocks/bars"]
    prices = report["sip_prices"]
    assert len(prices.pop("scope_sha256")) == 64
    assert prices == {
        "status": "prices_unavailable",
        **_FRIDAY_PRICE_BASIS,
        "expected": expected,
        "observed": 0,
        "zero_volume": 0,
        "missing": 0,
        "unverified": expected,
        **({"http_errors": [403]} if cause != "nonterminal_page" else {}),
        **(
            {"provider_reason": "recent_sip_data_not_permitted"}
            if cause == "recent_sip_denied"
            else {}
        ),
    }
    assert report["listing_master"]["status"] == "updated"
    assert read_current_listing_master(store)["US"].slice.session == _MON
    assert read_alpaca_sip_day(store, session=_FRI) is None


@pytest.mark.parametrize("pin_is_late", [False, True])
def test_all_failed_raw_can_retry_the_genuine_preceding_roster_after_rotation(run, pin_is_late):
    from baibai_jobs.integration.us_split_current import SPLIT_RETRY_LISTING_KEY

    moved = [_asset(4, "AAPL", "NYSE"), _asset(5, "NEW")]

    def seed_prior(store):
        _seed_listing(store, _WED_ORIGIN, _ROWS)
        _seed_outgoing(store, _FRI_ORIGIN, _ROWS)

    code, report, _, store = run(
        received_at=None, assets=moved, seed_sec=seed_prior, bars_status=503
    )
    assert code == 1
    assert report["sip_prices"]["status"] == "prices_unavailable"
    assert report["sip_prices"]["http_errors"] == [503]
    assert report["listing_master"]["status"] == "updated"
    assert read_alpaca_sip_day(store, session=_FRI) is None
    today = read_current_listing_master(store)["US"]
    assert {row.key for row in today.slice.rows} == {("XNYS", "AAPL"), ("XNAS", "NEW")}
    assert store.put_keys[-3:] == [
        SPLIT_RETRY_LISTING_KEY,
        US_PREVIOUS_LISTING_KEY,
        LISTING_MASTER_CURRENT_KEY,
    ]

    if pin_is_late:
        body = json.loads(store.values[SPLIT_RETRY_LISTING_KEY].body)
        body["US"]["received_at"] = _SHORT_CLOSE.isoformat()
        store.store_object(SPLIT_RETRY_LISTING_KEY, json.dumps(body).encode())
    before = store.put_keys.copy()
    code, report, calls, _ = run(received_at=None)
    if pin_is_late:
        assert code == 1
        assert report["sip_prices"]["status"] == "previous_listing_unavailable"
        assert report["split_retry_pin"] == "unavailable:ValueError"
        assert calls == ["/v2/calendar"]
        assert store.put_keys == before
        assert read_alpaca_sip_day(store, session=_FRI) is None
        return
    assert code == 0, report
    assert report["sip_prices"]["status"] == "saved"
    assert report["split_retry_pin"] == "reused"
    assert calls == ["/v2/calendar", "/v2/stocks/bars"]
    assert read_current_listing_master(store)["US"] == today
    assert store.put_keys == [*before, f"{PREFIX}{_FRI}.json"]
    saved = read_alpaca_sip_day(store, session=_FRI)
    assert saved is not None
    assert not saved.day.unverified
    aapl = next(row for row in saved.day.bars if row.symbol == "AAPL")
    assert aapl.mic == "XNAS"
    assert aapl.asset_id == UUID(int=1)


def test_explicit_store_stop_in_price_phase_cannot_advance_the_current_master(run, monkeypatch):
    def stop(*_args, **_kwargs):
        raise R2OperationStopped("fixture store stop")

    monkeypatch.setattr(us_market_daily, "read_alpaca_sip_day", stop)
    code, report, calls, store = run(
        capture_sec_identity=lambda *_args, **_kw: pytest.fail("SEC must honor the R2 stop")
    )
    assert code == 1
    assert report["sip_prices"] == {"status": "failed", "reason": "R2OperationStopped"}
    assert report["listing_master"] == {"status": "failed", "reason": "R2OperationStopped"}
    assert report["split_technical"] == "unavailable:R2OperationStopped"
    assert report["sec_identity"] == "unavailable:R2OperationStopped"
    assert calls == ["/v2/calendar", "/v2/assets"]
    assert read_current_listing_master(store)["US"].slice.session == _WED


def test_no_eligible_assets_keeps_previous_master_and_allows_same_day_recovery(run):
    prior_body = []

    def seed(store):
        _seed_listing(store, _WED_ORIGIN, _ROWS)
        _seed_outgoing(store, _FRI_ORIGIN, _ROWS)
        prior_body.append(store.values[LISTING_MASTER_CURRENT_KEY].body)

    otc = _asset(50, "PINK", "OTC")
    code, report, calls, store = run(received_at=None, seed_sec=seed, assets=[otc])
    assert code == 1
    assert calls == ["/v2/calendar", "/v2/assets", "/v2/stocks/bars"]
    assert report["sip_prices"]["status"] == "saved"
    assert report["listing_master"] == {
        "status": "no_eligible_assets",
        "session": _MON.isoformat(),
        "received_at": _MON_ORIGIN.isoformat(),
        "received_assets": 1,
    }
    assert store.values[LISTING_MASTER_CURRENT_KEY].body == prior_body[0]
    saved = read_alpaca_sip_day(store, session=_FRI)
    assert saved is not None

    retry_time = _MON_ORIGIN + timedelta(minutes=10)
    code, report, calls, store = run(retry_time, received_at=None, assets=[_ROWS[0], otc])
    assert code == 0
    assert calls == ["/v2/calendar", "/v2/assets"]
    assert report["sip_prices"]["status"] == "already_saved"
    assert report["listing_master"]["status"] == "updated"
    current = read_current_listing_master(store)["US"]
    assert current.slice.session == _MON
    assert current.received_at == retry_time
    assert [row.key for row in current.slice.rows] == [("XNAS", "AAPL")]
    assert current.slice.rows[0].identity_observed_at == _WED_ORIGIN
    assert read_alpaca_sip_day(store, session=_FRI) == saved

    code, report, calls, _ = run(retry_time, received_at=None, assets=[otc])
    assert code == 0
    assert calls == ["/v2/calendar"]
    assert report["listing_master"]["status"] == "already_current"


def test_a_legacy_empty_current_slice_does_not_prevent_an_actual_assets_retry(run):
    def seed(store):
        empty = AlpacaAssetsReceipt(
            _MON_ORIGIN - timedelta(minutes=1),
            json.dumps([_asset(50, "PINK", "OTC")]).encode(),
        )
        apply_listing_market_update(
            store, "US", lambda _: prepare_alpaca_research_inventory(empty).current
        )
        assert not read_current_listing_master(store)["US"].slice.rows

    code, report, calls, store = run(received_at=None, seed_sec=seed)
    assert code == 1  # This fixture lacks the preceding roster for Friday's prices.
    assert calls == ["/v2/calendar", "/v2/assets"]
    assert report["listing_master"]["status"] == "updated"
    assert len(read_current_listing_master(store)["US"].slice.rows) == 2


def test_calendar_failure_does_not_acquire_prices_or_mutate_master(run):
    result, report, calls, store = run(calendar_status=403)
    assert result == 1
    assert calls == ["/v2/calendar"]
    assert report["status"] == "calendar_unavailable"
    assert report["http_status"] == 403
    assert read_current_listing_master(store)["US"].slice.session == _WED


def test_late_scheduled_creation_keeps_the_price_session_from_the_cron_slot(run):
    stamp = datetime(2026, 11, 27, 18, 1, tzinfo=UTC)
    result, report, calls, store = run(
        stamp,
        received_at=_TUE_ORIGIN,
        outgoing_at=_WED_ORIGIN,
        bars_session=_WED,
    )
    assert result == 0
    assert calls == ["/v2/calendar", "/v2/assets", "/v2/stocks/bars"]
    assert report["sip_prices"]["status"] == "saved"
    assert report["sip_prices"]["session"] == _WED.isoformat()
    assert report["sip_prices"]["listing_session"] == _TUE.isoformat()
    assert report["listing_master"]["status"] == "updated"
    assert report["listing_master"]["received_at"] == stamp.isoformat()
    assert read_alpaca_sip_day(store, session=_FRI) is None


def test_aged_attempt_freezes_earlier_price_target_but_keeps_its_unfinished_scope(run):
    stamp = datetime(2026, 11, 27, 18, 1, tzinfo=UTC)
    code, report, _, store = run(
        stamp,
        origin=_FRI_ORIGIN,
        received_at=_TUE_ORIGIN,
        outgoing_at=_WED_ORIGIN,
        bars_session=_WED,
    )
    assert code == 1
    assert report["sip_prices"]["status"] == "saved"
    assert report["sip_prices"]["session"] == _WED.isoformat()
    assert report["split_retry_pin"] == "budget_exhausted"
    assert report["listing_master"] == {
        "status": "retry_listing_not_retained",
        "session": _FRI.isoformat(),
        "pending_price_session": _WED.isoformat(),
        "listing_session": _TUE.isoformat(),
    }
    assert read_current_listing_master(store)["US"].slice.session == _WED
    assert read_alpaca_sip_day(store, session=_FRI) is None


def test_delayed_run_after_ny_midnight_uses_frozen_close_without_refreshing_listing(run):
    # Actual queue clocks from the 2026-11-30 NY failure: the verified close is
    # already before run creation, but start falls on the next NY date.
    origin = datetime(2026, 12, 1, 4, 43, 50, tzinfo=UTC)
    stamp = datetime(2026, 12, 1, 5, 1, 40, tzinfo=UTC)

    def no_new_identity(*_args, **_kwargs):
        pytest.fail("a late price run must not capture next-session SEC identity")

    code, report, calls, store = run(
        stamp,
        origin=origin,
        event="workflow_dispatch",
        received_at=_WED_ORIGIN,
        bars_session=_MON,
        bars_end="2026-12-01T04:45:40Z",
        capture_sec_identity=no_new_identity,
    )
    assert code == 0, report
    assert calls == ["/v2/calendar", "/v2/stocks/bars"]
    prices = report["sip_prices"]
    assert prices["status"] == "saved"
    assert prices["session"] == _MON.isoformat()
    assert prices["closed_at"] == _MON_CLOSE.isoformat()
    assert prices["listing_warning"] == "older_master"
    assert prices["expected_listing_session"] == _FRI.isoformat()
    assert prices["listing_session"] == _WED.isoformat()
    assert report["listing_master"] == {
        "status": "refresh_date_changed",
        "session": _MON.isoformat(),
    }
    assert report["sec_identity"] == "capture_window_closed"
    assert read_current_listing_master(store)["US"].slice.session == _WED
    assert read_alpaca_sip_day(store, session=_NEXT_TUE) is None
    saved = read_alpaca_sip_day(store, session=_MON)
    assert saved is not None
    assert saved.day.closed_at == _MON_CLOSE

    writes = store.put_keys.copy()
    code, retry, calls, _ = run(
        stamp,
        origin=origin,
        event="workflow_dispatch",
        received_at=None,
        capture_sec_identity=no_new_identity,
    )
    assert code == 0, retry
    assert calls == ["/v2/calendar"]
    assert retry["sip_prices"]["status"] == "already_saved"
    assert read_alpaca_sip_day(store, session=_MON) == saved
    assert store.put_keys == writes


def test_calendar_returning_across_ny_midnight_keeps_its_frozen_verified_close(run, monkeypatch):
    origin = datetime(2026, 12, 1, 4, 43, 50, tzinfo=UTC)
    before = datetime(2026, 12, 1, 4, 59, 58, tzinfo=UTC)
    after = datetime(2026, 12, 1, 5, 0, 2, tzinfo=UTC)
    clock = [before]
    receive = us_market_daily.receive_us_daily_calendar

    def cross_after_calendar(*args, **kwargs):
        calendar, wire = receive(*args, **kwargs)
        # The genuine request window ends on its own pre-midnight NY date.
        assert calendar.end == _MON
        assert calendar.is_open(_MON) is True
        assert calendar.is_open(_NEXT_TUE) is None
        assert calendar.received_at == before
        # An unpinned/current-date operation still needs today's real calendar.
        assert us_market_daily.latest_closed_us_session(calendar, cutoff=after) is None
        clock[0] = after
        return calendar, wire

    monkeypatch.setattr(us_market_daily, "receive_us_daily_calendar", cross_after_calendar)
    code, report, calls, store = run(
        before,
        clock_ref=clock,
        origin=origin,
        event="workflow_dispatch",
        received_at=_FRI_ORIGIN,
        bars_session=_MON,
        bars_end="2026-12-01T04:44:02Z",
    )
    assert code == 0, report
    assert calls == ["/v2/calendar", "/v2/stocks/bars"]
    assert report["sip_prices"]["session"] == _MON.isoformat()
    assert report["sip_prices"]["closed_at"] == _MON_CLOSE.isoformat()
    assert report["listing_master"]["status"] == "refresh_date_changed"
    assert read_alpaca_sip_day(store, session=_NEXT_TUE) is None


def test_older_run_still_stops_before_calendar_or_provider(run):
    stamp = datetime(2026, 11, 29, 5, tzinfo=UTC)
    result, report, calls, _ = run(stamp, origin=_FRI_ORIGIN, received_at=None)
    assert result == 1
    assert not calls
    assert report["status"] == "failed"


def test_prior_price_download_crossing_close_keeps_real_receipt_clock(run):
    close = datetime(2026, 11, 30, 21, tzinfo=UTC)
    started = close - timedelta(minutes=1)
    clock = [started]

    def delayed_previous_prices(request, symbols):
        assert symbols == ["AAPL", "ETF"]
        clock[0] = close + timedelta(minutes=1)
        return _whole(request, _payload(symbols))

    code, report, calls, store = run(started, clock_ref=clock, bars_reply=delayed_previous_prices)
    assert report["listing_master"]["status"] == "updated"
    assert code == 0
    assert report["sip_prices"]["status"] == "saved"
    assert calls == ["/v2/calendar", "/v2/assets", "/v2/stocks/bars"]
    current = read_current_listing_master(store)["US"]
    assert current.slice.session == _MON
    assert current.received_at == started
    assert store.put_keys.index(f"{PREFIX}{_FRI.isoformat()}.json") < len(store.put_keys) - 1
    assert store.put_keys[-1] == LISTING_MASTER_CURRENT_KEY


def test_relabelled_old_receipt_is_not_a_prior_roster_in_live_or_frozen_price_planning(run):
    from baibai_jobs.integration.us_daily_plan import plan_current_alpaca_research_prices

    def seed(store):
        original = prepare_alpaca_research_inventory(
            AlpacaAssetsReceipt(_FRI_ORIGIN, json.dumps(_ROWS).encode())
        ).current
        apply_listing_market_update(
            store, "US", lambda _: replace(original, slice=replace(original.slice, session=_MON))
        )
        frozen = read_current_listing_master(store)["US"]
        close = datetime(2026, 11, 30, 21, tzinfo=UTC)
        assert frozen.received_at == _FRI_ORIGIN
        assert (
            plan_current_alpaca_research_prices(
                frozen,
                today_open=False,
                price_session=_MON,
                price_close_at=close,
                cutoff=close + timedelta(minutes=1),
                adjustment="raw",
                previous_session=_FRI,
            )
            is None
        )

    code, report, calls, store = run(received_at=None, seed_sec=seed)
    assert code == 1  # There is no valid prior-day native scope in this setup.
    assert report["listing_master"]["status"] == "updated"
    assert calls == ["/v2/calendar", "/v2/assets"]
    assert read_current_listing_master(store)["US"].received_at == _MON_ORIGIN


def test_shared_master_read_crossing_close_keeps_calendar_checked_price_session(run, monkeypatch):
    close = datetime(2026, 11, 30, 21, tzinfo=UTC)
    started = close - timedelta(minutes=1)
    clock = [started]
    read = us_market_daily.read_current_listing_master_bytes

    def delayed_read(store):
        pin = read(store)
        clock[0] = close + timedelta(minutes=1)
        return pin

    monkeypatch.setattr(us_market_daily, "read_current_listing_master_bytes", delayed_read)
    code, report, calls, store = run(started, clock_ref=clock)
    assert report["sip_prices"]["status"] == "saved"
    assert code == 0
    assert report["listing_master"]["status"] == "updated"
    assert report["listing_master"]["received_at"] == clock[0].isoformat()
    assert calls == ["/v2/calendar", "/v2/assets", "/v2/stocks/bars"]
    saved = read_alpaca_sip_day(store, session=_FRI)
    assert saved is not None
    assert saved.day.closed_at == _SHORT_CLOSE
    assert read_alpaca_sip_day(store, session=_MON) is None
    assert read_current_listing_master(store)["US"].slice.session == _MON


def test_roster_delayed_to_next_ny_day_is_not_relabeled_or_used_for_earlier_prices(run):
    arrived = datetime(2026, 12, 1, 5, tzinfo=UTC)
    result, report, calls, store = run(close_after_assets=arrived)
    assert result == 1
    assert calls == ["/v2/calendar", "/v2/assets", "/v2/stocks/bars"]
    assert report["sip_prices"]["status"] == "saved"
    assert report["listing_master"]["status"] == "refresh_date_changed"
    assert read_current_listing_master(store)["US"].slice.session == _WED


def test_complete_same_pin_must_match_the_actual_current_members(run):
    stamp = _FRI_ORIGIN + timedelta(days=1)
    code, _, _, store = run(stamp)
    assert code == 0
    changed = AlpacaAssetsReceipt(
        _WED_ORIGIN + timedelta(minutes=1), json.dumps([_asset(999, "AAPL"), *_ROWS[1:]]).encode()
    )
    apply_listing_market_update(
        store,
        "US",
        lambda prior: prepare_alpaca_research_inventory(changed, previous=prior).current,
    )
    puts = store.put_keys.copy()
    code, report, calls, _ = run(stamp, received_at=None)
    assert code == 1
    assert report["sip_prices"]["status"] == "saved_scope_mismatch"
    assert calls == ["/v2/calendar"]
    assert store.put_keys == puts


@pytest.mark.parametrize("field", ["asset_id", "mic", "symbol", "missing", "unverified"])
def test_saved_actual_rows_not_just_their_declared_scope_must_match(run, field):
    stamp = _FRI_ORIGIN + timedelta(days=1)
    code, _, _, store = run(stamp, quoted=("AAPL",))
    assert code == 0
    key = f"{PREFIX}{_FRI}.json"
    day = json.loads(store.values[key].body)
    if field == "unverified":
        day["missing"], day[field] = [], [str(UUID(int=999))]
    elif field == "missing":
        day[field] = [str(UUID(int=999))]
    else:
        day["bars"][0][field] = {"asset_id": str(UUID(int=999)), "mic": "XNYS", "symbol": "NEW"}[
            field
        ]
    store.store_object(key, json.dumps(day).encode())
    puts = store.put_keys.copy()
    code, report, calls, _ = run(stamp, received_at=None)
    assert code == 1
    assert report["sip_prices"]["status"] == (
        "failed" if field == "unverified" else "saved_scope_mismatch"
    )
    assert calls == ["/v2/calendar"]
    assert store.put_keys == puts


def test_partial_receipt_with_wrong_observed_listing_does_not_request_its_valid_pending_group(
    run, partial_day
):
    stamp, _, store, _ = partial_day
    key = f"{PREFIX}{_FRI}.json"
    day = json.loads(store.values[key].body)
    day["bars"][0]["mic"] = "XNYS"
    store.store_object(key, json.dumps(day).encode())
    puts = store.put_keys.copy()
    code, report, calls, _ = run(stamp, received_at=None)
    assert code == 1
    assert report["sip_prices"]["status"] == "failed"
    assert calls == ["/v2/calendar"]
    assert store.put_keys == puts


def _native_split_fixture(log, *, expect_master, active_symbol="AAPL"):
    def respond(request, store):
        path = urlsplit(str(request.url)).path
        log.append(path)
        assert read_current_listing_master(store)["US"].slice.session == expect_master
        raw = read_alpaca_sip_day(store, session=_FRI)
        assert raw is not None
        assert not raw.day.unverified
        q = parse_qs(urlsplit(str(request.url)).query)
        start, end = (date.fromisoformat(q[k][0]) for k in ("start", "end"))
        if path == "/v2/calendar":
            return _whole(
                request,
                [
                    {
                        "date": d.isoformat(),
                        "open": "09:30",
                        "close": "13:00" if d == _FRI else "16:00",
                    }
                    for d in (*_DAYS, _MON)
                    if start <= d <= end
                ],
            )
        assert q["adjustment"] == ["split"]
        assert q["symbols"] == [",".join(sorted((active_symbol, "ETF")))]
        assert start == _DAYS[-21]
        assert end == _FRI
        days = [d for d in _DAYS if start <= d <= end]

        def row(i, d):
            price = 8 if i == 19 else 8.2 if i == 20 else 10
            return {
                "t": datetime.combine(d, time.min, ZoneInfo("America/New_York")).isoformat(),
                "o": price,
                "h": price,
                "l": price,
                "c": price,
                "v": 10,
            }

        return _whole(
            request,
            {
                "bars": {active_symbol: [row(i, d) for i, d in enumerate(days)]},
                "next_page_token": None,
            },
        )

    return respond


def test_real_daily_keeps_wednesday_roster_for_friday_prices_through_monday_rotation(run):
    from baibai_jobs.integration.us_split_current import (
        SPLIT_CURRENT_KEY,
        read_current_us_technical,
    )

    log = []
    result, report, _, store = run(
        quoted=("AAPL",),
        outgoing_at=_FRI_ORIGIN,
        identity_seen=_FRI_ORIGIN - timedelta(days=60),
        split_reply=_native_split_fixture(log, expect_master=_MON),
    )
    assert result == 0
    assert report["split_technical"] == "updated"
    assert store.put_keys[-1] == SPLIT_CURRENT_KEY
    assert log.count("/v2/calendar") == 12
    assert log.count("/v2/stocks/bars") == 1
    ready = read_current_us_technical(store, cutoff=_MON_ORIGIN)
    assert ready is not None
    assert ready.technical.listing_session == _WED
    assert ready.technical.price_session == _FRI
    assert ready.technical.candidate_targets()[0].listing_key == ("XNAS", "AAPL")
    assert {t.listing_key[1] for t in ready.technical.missing_current} == {"ETF"}
    saved = read_alpaca_sip_day(store, session=_FRI)
    assert saved is not None
    assert ready.raw_sha256 == saved.sha256
    assert read_current_listing_master(store)["US"].slice.session == _MON
    before = store.put_keys.copy()
    code, again, core, _ = run(
        received_at=None, split_reply=_native_split_fixture(log, expect_master=_MON)
    )
    assert code == 0
    assert again["split_technical"] == "covered"
    assert again["split_retry_pin"] == "reused"
    assert core == ["/v2/calendar"]
    assert log.count("/v2/stocks/bars") == 1
    assert store.put_keys == before


def test_first_failed_split_reuses_fixed_old_scope_after_the_master_rotates(run, monkeypatch):
    from baibai_jobs.integration.us_split_current import (
        SPLIT_CURRENT_KEY,
        SPLIT_RETRY_LISTING_KEY,
        read_current_us_technical,
    )

    old = None
    moved = [_asset(4, "AAPL", "NYSE"), _asset(5, "NEW")]
    recorded_targets = []

    def seed_prior(store):
        nonlocal old
        body = json.dumps(_ROWS).encode()
        seen = AlpacaAssetsReceipt(_FRI_ORIGIN - timedelta(days=60), body)
        original = AlpacaAssetsReceipt(_WED_ORIGIN, body)
        first = prepare_alpaca_research_inventory(seen).current
        old = prepare_alpaca_research_inventory(original, previous=first).current
        apply_listing_market_update(store, "US", lambda _: old)
        _seed_outgoing(store, _FRI_ORIGIN, _ROWS)

    class SecProbe:
        def capture_identity(self, target, *, deadline):
            assert target.listing.slice.session == _MON
            return "partial"

    def check_filing_target(_source, *, target, **_kwargs):
        assert target.listing == old
        assert target.price_close_at == _SHORT_CLOSE
        recorded_targets.append(target)
        return {"status": "checked"}

    monkeypatch.setattr(us_market_daily, "USSecDailySource", lambda *_args, **_kwargs: SecProbe())
    monkeypatch.setattr(us_market_daily, "_advance_sec_filings", check_filing_target)
    code, report, _, store = run(
        received_at=None, seed_sec=seed_prior, assets=moved, quoted=("AAPL",)
    )
    assert code == 0
    assert report["split_technical"] == "source_unavailable"
    assert report["sec_prepared"] == "split_unavailable"
    assert SPLIT_CURRENT_KEY not in store.values
    assert SPLIT_RETRY_LISTING_KEY in store.values
    assert store.put_keys[-3:] == [
        SPLIT_RETRY_LISTING_KEY,
        US_PREVIOUS_LISTING_KEY,
        LISTING_MASTER_CURRENT_KEY,
    ]
    master = read_current_listing_master(store)
    assert master["US"].slice.session == _MON
    assert {row.key for row in master["US"].slice.rows} == {("XNYS", "AAPL"), ("XNAS", "NEW")}
    saved = read_alpaca_sip_day(store, session=_FRI)
    assert saved is not None
    log = []

    def prepare(store, *, target, raw, deadline, clock, recovered=None, **_kwargs):
        assert recovered is None
        pin = us_market_daily._read_sec_split_pin(
            store,
            raw,
            deadline=deadline,
            clock=clock,
            previous_session=_WED,
        )
        assert pin.target == target
        assert pin.target.listing == old
        return "source_unavailable"  # No claim of a real SEC result in this fixture.

    monkeypatch.setattr(
        us_market_daily, "_prepare_sec_financial", lambda store, _source, **kw: prepare(store, **kw)
    )
    code, report, calls, _ = run(
        received_at=None, split_reply=_native_split_fixture(log, expect_master=_MON)
    )
    assert code == 0
    assert report["sip_prices"]["status"] == "already_saved"
    assert report["split_retry_pin"] == "reused"
    assert report["split_technical"] == "updated"
    assert report["sec_prepared"] == "source_unavailable"
    assert calls == ["/v2/calendar"]
    assert log.count("/v2/stocks/bars") == 1
    assert len(recorded_targets) == 2
    assert read_current_listing_master(store) == master
    assert read_alpaca_sip_day(store, session=_FRI) == saved
    recovered = read_current_us_technical(store, cutoff=_MON_ORIGIN)
    assert recovered is not None
    assert recovered.raw_sha256 == saved.sha256
    assert recovered.technical.candidate_targets()[0].listing_key == ("XNAS", "AAPL")


@pytest.mark.parametrize("damage", ["later_session", "postclose", "different_uuid"])
def test_wrong_split_retry_pin_does_not_become_a_price_session(run, damage):
    from baibai_jobs.integration.us_split_current import SPLIT_CURRENT_KEY, SPLIT_RETRY_LISTING_KEY

    code, _, _, store = run(outgoing_at=_FRI_ORIGIN)
    assert code == 0
    old = json.loads(store.values[SPLIT_RETRY_LISTING_KEY].body)
    us = old["US"]
    if damage == "later_session":
        us["slice"]["session"] = str(_MON)
    elif damage == "postclose":
        us["received_at"] = _SHORT_CLOSE.isoformat()
    else:
        us["slice"]["rows"][0]["instrument_id"] = f"us:alpaca:{UUID(int=99)}"
    store.store_object(SPLIT_RETRY_LISTING_KEY, json.dumps(old).encode())
    before = store.put_keys.copy()

    def no_split(_request, _store):
        pytest.fail("invalid prior pin must not make an Alpaca split request")

    code, report, calls, _ = run(received_at=None, split_reply=no_split)
    assert code == 0
    assert report["split_technical"] == "previous_listing_unavailable"
    assert report["sip_prices"]["scope_status"] == "previous_listing_unavailable"
    assert calls == ["/v2/calendar"]
    assert SPLIT_CURRENT_KEY not in store.values
    assert store.put_keys == before


def test_optional_retry_cas_conflict_does_not_block_the_current_master(run, monkeypatch):
    from baibai_jobs.integration.us_split_current import SPLIT_RETRY_LISTING_KEY

    def conflict(*_args, **_kwargs):
        raise LakeCASConflict("fixture failure")

    monkeypatch.setattr(us_market_daily, "save_us_split_retry_listing", conflict)
    code, report, _, store = run()
    assert code == 0
    assert report["split_retry_pin"] == "unavailable:LakeCASConflict"
    assert report["listing_master"]["status"] == "updated"
    assert read_current_listing_master(store)["US"].slice.session == _MON
    assert SPLIT_RETRY_LISTING_KEY not in store.values


def test_complete_raw_keeps_only_prior_roster_if_split_and_its_retry_pin_are_unavailable(
    run, monkeypatch
):
    save_pin = us_market_daily.save_us_split_retry_listing

    def conflict(*_args, **_kwargs):
        raise LakeCASConflict("fixture failure")

    monkeypatch.setattr(us_market_daily, "save_us_split_retry_listing", conflict)
    code, report, _, store = run(
        outgoing_at=_FRI_ORIGIN,
        identity_seen=_FRI_ORIGIN - timedelta(days=60),
        quoted=("AAPL",),
    )
    assert code == 1
    assert report["sip_prices"]["status"] == "saved"
    assert report["split_technical"] == "source_unavailable"
    assert report["split_retry_pin"] == "unavailable:LakeCASConflict"
    assert report["listing_master"]["status"] == "retry_listing_not_retained"
    saved = read_alpaca_sip_day(store, session=_FRI)
    assert saved is not None
    assert read_current_listing_master(store)["US"].slice.session == _FRI
    retained = read_previous_us_listing(store)
    assert retained is not None
    assert retained[1].slice.session == _WED

    monkeypatch.setattr(us_market_daily, "save_us_split_retry_listing", save_pin)
    code, report, calls, _ = run(
        received_at=None,
        split_reply=_native_split_fixture([], expect_master=_MON),
    )
    assert code == 0
    assert calls == ["/v2/calendar", "/v2/assets"]
    assert report["sip_prices"]["status"] == "already_saved"
    assert report["sip_prices"]["listing_session"] == _WED.isoformat()
    assert report["listing_master"]["status"] == "updated"
    assert report["split_technical"] == "updated"
    assert read_alpaca_sip_day(store, session=_FRI) == saved


def test_covered_split_does_not_hold_master_on_optional_retry_pin_failure(run, monkeypatch):
    stamp = _FRI_ORIGIN + timedelta(days=1)
    code, report, _, store = run(
        stamp,
        outgoing_at=_FRI_ORIGIN,
        identity_seen=_FRI_ORIGIN - timedelta(days=60),
        split_reply=_native_split_fixture([], expect_master=_FRI),
    )
    assert code == 0
    assert report["split_technical"] == "updated"

    def conflict(*_args, **_kwargs):
        raise LakeCASConflict("fixture failure")

    monkeypatch.setattr(us_market_daily, "save_us_split_retry_listing", conflict)
    code, report, calls, _ = run(received_at=None)
    assert code == 0
    assert calls == ["/v2/calendar", "/v2/assets"]
    assert report["split_technical"] == "covered"
    assert report["listing_master"]["status"] == "updated"
    assert read_current_listing_master(store)["US"].slice.session == _MON


def test_optional_retry_put_respects_the_existing_job_deadline(run, monkeypatch):
    from baibai_jobs.integration import us_split_current

    now = [_MON_ORIGIN]
    checked = us_split_current._checked

    def delayed_pin(store, key, *, max_bytes):
        result = checked(store, key, max_bytes=max_bytes)
        if key == us_split_current.SPLIT_RETRY_LISTING_KEY:
            now[0] = _MON_ORIGIN + timedelta(minutes=80)
        return result

    monkeypatch.setattr(us_split_current, "_checked", delayed_pin)
    code, report, _, store = run(clock_ref=now)
    assert code == 0
    assert report["split_technical"] == "budget_exhausted"
    assert report["listing_master"]["status"] == "updated"
    assert us_split_current.SPLIT_RETRY_LISTING_KEY not in store.put_keys


@pytest.mark.parametrize("cutoff_edge", ["before_pin_read", "between_read_and_put"])
def test_raw_retry_budget_expiry_is_reported_before_the_next_master_rotates(
    run, monkeypatch, cutoff_edge
):
    from baibai_jobs.integration import us_split_current

    pin_reads = []
    clock = [_MON_ORIGIN]
    deadline = _MON_ORIGIN + timedelta(minutes=80)
    checked = us_split_current._checked

    def pin_read(store, key, *, max_bytes):
        result = checked(store, key, max_bytes=max_bytes)
        if key == us_split_current.SPLIT_RETRY_LISTING_KEY:
            pin_reads.append(key)
            clock[0] = deadline
        return result

    def unavailable(request, _symbols):
        if cutoff_edge == "before_pin_read":
            clock[0] = deadline
        return _whole(request, {}, status=403)

    monkeypatch.setattr(us_split_current, "_checked", pin_read)
    code, report, calls, store = run(
        clock_ref=clock, bars_reply=unavailable, outgoing_at=_FRI_ORIGIN
    )
    assert code == 1
    assert calls == ["/v2/calendar", "/v2/assets", "/v2/stocks/bars"]
    assert report["sip_prices"]["status"] == "prices_unavailable"
    assert report["split_retry_pin"] == "budget_exhausted"
    assert report["listing_master"] == {
        "status": "retry_listing_not_retained",
        "session": _MON.isoformat(),
        "pending_price_session": _FRI.isoformat(),
        "listing_session": _WED.isoformat(),
    }
    assert len(pin_reads) == (0 if cutoff_edge == "before_pin_read" else 1)
    assert us_split_current.SPLIT_RETRY_LISTING_KEY not in store.values
    assert read_current_listing_master(store)["US"].slice.session == _FRI
    assert read_previous_us_listing(store)[1].slice.session == _WED

    new_attempt = deadline + timedelta(minutes=1)
    monkeypatch.setattr(us_split_current, "_checked", checked)
    code, report, calls, _ = run(new_attempt, received_at=None, event="workflow_dispatch")
    assert code == 0
    assert calls == ["/v2/calendar", "/v2/assets", "/v2/stocks/bars"]
    assert report["sip_prices"]["status"] == "saved"
    assert report["sip_prices"]["listing_session"] == _WED.isoformat()
    assert report["listing_master"]["status"] == "updated"
    assert read_alpaca_sip_day(store, session=_FRI) is not None


def test_rotation_needs_no_retry_pin_when_the_split_is_already_saved(run):
    from baibai_jobs.integration.us_split_current import SPLIT_RETRY_LISTING_KEY

    sat = _FRI_ORIGIN + timedelta(days=1)
    log = []
    code, report, _, store = run(
        sat,
        identity_seen=_FRI_ORIGIN - timedelta(days=60),
        split_reply=_native_split_fixture(log, expect_master=_WED),
    )
    assert code == 0
    assert report["split_technical"] == "updated"
    assert SPLIT_RETRY_LISTING_KEY not in store.values
    store.get_keys.clear()
    code, report, _, _ = run(received_at=None)
    assert code == 0
    assert report["split_technical"] == "covered"
    assert report["listing_master"]["status"] == "updated"
    assert SPLIT_RETRY_LISTING_KEY not in store.get_keys
    assert SPLIT_RETRY_LISTING_KEY not in store.values


def test_weekend_reuses_exact_raw_and_pin_for_missing_split_then_no_duplicate_vendor_get(run):
    stamp = _FRI_ORIGIN + timedelta(days=1)
    code, report, _, store = run(stamp, identity_seen=_FRI_ORIGIN - timedelta(days=60))
    assert code == 0
    assert report["split_technical"] == "source_unavailable"
    log = []
    kwargs = {"received_at": None, "split_reply": _native_split_fixture(log, expect_master=_WED)}
    code, report, _, _ = run(stamp, **kwargs)
    assert code == 0
    assert report["sip_prices"]["status"] == "already_saved"
    assert report["split_technical"] == "updated"
    before = store.put_keys.copy()
    code, report, _, _ = run(stamp, **kwargs)
    assert code == 0
    assert report["split_technical"] == "covered"
    assert log.count("/v2/stocks/bars") == 1
    assert store.put_keys == before


def test_previous_split_can_publish_after_today_assets_failure(run):
    from baibai_jobs.integration.us_split_current import SPLIT_CURRENT_KEY

    log = []
    code, report, _, store = run(
        assets_status=500,
        identity_seen=_FRI_ORIGIN - timedelta(days=60),
        split_reply=_native_split_fixture(log, expect_master=_WED),
    )
    assert code == 1
    assert report["sip_prices"]["status"] == "saved"
    assert report["listing_master"] == {"status": "failed", "reason": "OSError"}
    assert report["split_technical"] == "updated"
    assert log.count("/v2/stocks/bars") == 1
    assert store.put_keys[-1] == SPLIT_CURRENT_KEY


def test_global_r2_stop_during_today_refresh_also_stops_optional_split(run, monkeypatch):
    from baibai_jobs.integration.us_split_current import SPLIT_CURRENT_KEY

    def stop(*args, **kwargs):
        raise R2OperationStopped("fixture global stop")

    def unexpected_preflight(*args, **kwargs):
        raise AssertionError("optional R2 preflight started after a global stop")

    monkeypatch.setattr(us_market_daily, "apply_listing_market_update", stop)
    monkeypatch.setattr(us_market_daily, "split_acquisition_status", unexpected_preflight)
    log = []
    code, report, _, store = run(
        identity_seen=_FRI_ORIGIN - timedelta(days=60),
        split_reply=_native_split_fixture(log, expect_master=_WED),
        capture_sec_identity=unexpected_preflight,
    )
    assert code == 1
    assert report["sip_prices"]["status"] == "saved"
    assert report["listing_master"] == {"status": "failed", "reason": "R2OperationStopped"}
    assert report["split_technical"] == "unavailable:R2OperationStopped"
    assert report["sec_identity"] == "unavailable:R2OperationStopped"
    assert not log
    assert SPLIT_CURRENT_KEY not in store.put_keys


def test_optional_expired_budget_does_not_change_raw_or_master_success(run):
    log = []
    code, report, _, _ = run(
        _MON_ORIGIN + timedelta(minutes=81),
        origin=_MON_ORIGIN,
        split_reply=_native_split_fixture(log, expect_master=_MON),
    )
    assert code == 0
    assert report["sip_prices"]["status"] == "saved"
    assert report["listing_master"]["status"] == "updated"
    assert report["split_technical"] == "budget_exhausted"
    assert not log


def test_optional_expiry_between_planning_and_native_send_stops_get(run, monkeypatch):
    from baibai_jobs.integration import us_split_starter

    read_calendars = us_split_starter._read_calendar_windows
    clock = [_MON_ORIGIN]
    log = []

    def cross_cutoff(*args, **kwargs):
        clock[:] = [_MON_ORIGIN + timedelta(minutes=15)]
        return read_calendars(*args, **kwargs)

    monkeypatch.setattr(us_split_starter, "_read_calendar_windows", cross_cutoff)
    code, report, _, _ = run(
        clock_ref=clock,
        split_reply=_native_split_fixture(log, expect_master=_MON),
    )
    assert code == 0
    assert report["sip_prices"]["status"] == "saved"
    assert report["listing_master"]["status"] == "updated"
    assert report["split_technical"] == "budget_exhausted"
    assert not log


@pytest.mark.parametrize(("start_minute", "cutoff_minute"), [(0, 15), (79, 80)])
def test_optional_cutoff_during_encoding_never_starts_split_put(
    run, monkeypatch, start_minute, cutoff_minute
):
    from baibai_jobs.integration import us_split_current

    encode = us_split_current.encode_source
    stamp = _MON_ORIGIN + timedelta(minutes=start_minute)
    clock = [stamp]
    encoded = []

    def cross_cutoff(*args, **kwargs):
        data = encode(*args, **kwargs)
        encoded.append(len(data))
        clock[:] = [_MON_ORIGIN + timedelta(minutes=cutoff_minute)]
        return data

    monkeypatch.setattr(us_split_current, "encode_source", cross_cutoff)
    code, report, _, store = run(
        stamp,
        origin=_MON_ORIGIN,
        clock_ref=clock,
        identity_seen=_FRI_ORIGIN - timedelta(days=60),
        split_reply=_native_split_fixture([], expect_master=_MON),
    )
    assert code == 0
    assert report["sip_prices"]["status"] == "saved"
    assert report["listing_master"]["status"] == "updated"
    assert report["split_technical"] == "budget_exhausted"
    assert len(encoded) == 1
    assert encoded[0] > 0
    assert store.put_keys[-1] == LISTING_MASTER_CURRENT_KEY
    assert us_split_current.SPLIT_CURRENT_KEY not in store.put_keys
