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
from tests.helpers.alpaca_assets import asset as _asset
from tests.helpers.r2_store import VerifiedMemoryR2Store
from tests.jobs.integration.test_listing_master_current import (
    _JP,
    _refresh,
    _Store,
    read_current_listing_master,
)
from tests.jobs.integration.test_us_daily_handoff import _ENV, _PRIVATE_HEADER, _whole
from tests.jobs.integration.test_us_daily_prices import _payload
from tests.jobs.integration.test_us_technical_input import _DAYS

from baibai_engine.data_collection.providers.alpaca_assets import AlpacaAssetsReceipt
from baibai_engine.data_collection.providers.alpaca_sip_native import PREFIX, read_alpaca_sip_day
from baibai_engine.machine_analysis.observations.prices.us_sip_close import retained_sip_daily_close
from baibai_engine.machine_analysis.observations.stocks.alpaca_listing_input import (
    prepare_alpaca_research_inventory,
)
from baibai_engine.machine_analysis.observations.stocks.listing_master_file import (
    encode_current_listing_master,
)
from baibai_engine.storage.objects.r2 import R2Error, R2OperationStopped
from baibai_jobs.integration import listing_master_current, us_market_daily
from baibai_jobs.integration.listing_master_current import (
    LISTING_MASTER_CURRENT_KEY,
    apply_listing_market_update,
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
    "listing_session": _MON.isoformat(),
    "listing_received_at": _MON_ORIGIN.isoformat(),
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
    _seed_listing(store, received_at, assets)


def _seed_master_roll():
    store = _NativeStore()
    _refresh(store, "JP", (_JP,))
    _seed_listing(store, _WED_ORIGIN, _ROWS)
    _seed_outgoing(store, _FRI_ORIGIN, _ROWS)
    receipt = AlpacaAssetsReceipt(_MON_ORIGIN, json.dumps([*_ROWS, _asset(4, "NEW")]).encode())
    return store, prepare_alpaca_research_inventory(receipt)


def test_oversized_current_master_keeps_current_us_and_jp_partitions(monkeypatch):
    store, inventory = _seed_master_roll()
    whole = store.values[LISTING_MASTER_CURRENT_KEY]
    before = store.put_keys.copy()
    entries = read_current_listing_master(store)
    entries["US"] = inventory.current
    exact_size = len(encode_current_listing_master(entries))

    assert len(whole.body) < exact_size - 1
    monkeypatch.setattr(listing_master_current, "LISTING_MASTER_MAX_BYTES", exact_size - 1)
    with pytest.raises(ValueError, match="invalid private JSON payload size"):
        us_market_daily._refresh_current_master(store, inventory)
    assert store.values[LISTING_MASTER_CURRENT_KEY] == whole
    assert store.put_keys == before

    monkeypatch.setattr(listing_master_current, "LISTING_MASTER_MAX_BYTES", exact_size)
    assert us_market_daily._refresh_current_master(store, inventory)["status"] == "updated"
    assert read_current_listing_master(store) == entries
    assert store.put_keys == [*before, LISTING_MASTER_CURRENT_KEY]


def test_us_master_retries_after_concurrent_jp_cas():
    store, inventory = _seed_master_roll()
    new_jp = replace(_JP, key=("XTKS", "72200"))
    before = len(store.put_keys)

    def refresh_jp():
        assert _refresh(store, "JP", (_JP, new_jp), day=_MON, received=_MON_ORIGIN) == "updated"

    store.before_put = refresh_jp
    assert us_market_daily._refresh_current_master(store, inventory)["status"] == "updated"

    current = read_current_listing_master(store)
    assert {row.key for row in current["JP"].slice.rows} == {_JP.key, new_jp.key}
    assert current["US"] == inventory.current
    assert ("XNAS", "AAPL") in {row.key for row in current["US"].slice.rows}
    assert store.put_keys[before:] == [
        LISTING_MASTER_CURRENT_KEY,  # the concurrent JP write
        LISTING_MASTER_CURRENT_KEY,  # the stale ETag failed
        LISTING_MASTER_CURRENT_KEY,  # the rebased US write kept JP's partition
    ]


def test_concurrent_fresher_empty_roster_keeps_its_receipt_clock():
    store, inventory = _seed_master_roll()

    newer = _MON_ORIGIN + timedelta(minutes=1)

    def refresh_us():
        _seed_listing(store, newer, [_asset(50, "PINK", "OTC")])

    store.before_put = refresh_us
    with pytest.raises(ValueError, match="older than the current scope"):
        us_market_daily._refresh_current_master(store, inventory)
    assert read_current_listing_master(store)["US"].received_at == newer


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
        scope="acquire",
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
            ["--run-created-at", (origin or stamp).isoformat(), "--event", event, "--scope", scope],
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
    origin = datetime(2026, 11, 30, 21, 43, tzinfo=UTC)
    code, report, calls, store = run(
        origin + timedelta(days=2), origin=origin, event="schedule", received_at=None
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
def test_monday_saves_friday_short_close_for_current_targets_without_reacquiring(
    run, reports_zero_volume, monkeypatch
):
    from baibai_jobs.integration import us_market_daily

    project = us_market_daily.prepare_alpaca_sip_day

    visits = []

    class Targets(tuple):
        def __iter__(self):
            visits.append(len(self))
            return super().__iter__()

    def check_one_roster(collection):
        plan = replace(collection.plan, targets=Targets(collection.plan.targets))
        return project(replace(collection, plan=plan))

    monkeypatch.setattr(us_market_daily, "prepare_alpaca_sip_day", check_one_roster)
    no_volume = ("ETF",) if reports_zero_volume else ()
    result, report, calls, store = run(
        bars_reply=_raw_reply(("AAPL", *no_volume), without_usable_volume=no_volume),
        outgoing_at=_FRI_ORIGIN,
        outgoing_assets=[_asset(101, "AAPL", "NYSE"), _asset(102, "NEXT")],
    )
    assert result == 0
    assert visits == [2]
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
    assert store.put_keys.index(f"{PREFIX}{_FRI.isoformat()}.json") < len(store.put_keys) - 1
    assert store.put_keys[-1] == LISTING_MASTER_CURRENT_KEY
    before = store.put_keys.copy()
    result, report, calls, _ = run(received_at=None)
    assert result == 0
    assert calls == ["/v2/calendar"]
    assert report["sip_prices"]["status"] == "already_saved"
    assert "listing_session" not in report["sip_prices"]
    assert report["sip_prices"]["scope_sha256"] == saved.day.scope_sha256
    assert report["listing_master"]["status"] == "already_current"
    assert store.put_keys == before


def test_consecutive_rotations_use_latest_targets_and_preserve_prior_close(run):
    # Friday may be observed after its half-day close and still serve Monday.
    friday_received = _SHORT_CLOSE + timedelta(minutes=1)
    friday = [_asset(101, "NEW"), _asset(102, "NEXT")]
    code, report, _, store = run(outgoing_at=friday_received, outgoing_assets=friday)
    assert code == 0
    assert report["sip_prices"]["listing_session"] == _MON.isoformat()

    def second(request, symbols):
        assert symbols == ["NEW", "NEXT"]
        return _whole(request, _payload(symbols, day=_MON))

    code, report, calls, store = run(
        _NEXT_TUE_ORIGIN,
        received_at=None,
        assets=friday,
        bars_session=_MON,
        bars_reply=second,
    )
    assert code == 0
    assert calls == ["/v2/calendar", "/v2/assets", "/v2/stocks/bars"]
    assert report["sip_prices"]["session"] == _MON.isoformat()
    assert report["sip_prices"]["closed_at"] == _MON_CLOSE.isoformat()
    assert report["sip_prices"]["listing_session"] == _NEXT_TUE.isoformat()
    assert report["sip_prices"]["listing_received_at"] == _NEXT_TUE_ORIGIN.isoformat()
    saved = read_alpaca_sip_day(store, session=_MON)
    assert saved is not None
    assert {row.asset_id for row in saved.day.bars} == {UUID(int=101), UUID(int=102)}
    assert read_current_listing_master(store)["US"].slice.session == _NEXT_TUE
    assert [key for key in store.values if key.startswith("market/listing-master/")] == [
        LISTING_MASTER_CURRENT_KEY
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
        **(
            {
                "listing_session": _WED.isoformat(),
                "listing_received_at": _WED_ORIGIN.isoformat(),
                "listing_warning": "older_master",
            }
            if stamp != _MON_ORIGIN
            else {}
        ),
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
    assert replay["sip_prices"] == {
        key: value for key, value in prices.items() if not key.startswith("listing_")
    }
    assert calls == ["/v2/calendar"]
    assert store.put_keys == writes
    assert read_alpaca_sip_day(store, session=_FRI) == saved


@pytest.fixture
def partial_day(run, request):
    same_session = getattr(request, "param", False)
    stamp = (
        _SHORT_CLOSE + timedelta(minutes=16)
        if same_session
        else datetime(2026, 11, 28, 13, 43, tzinfo=UTC)
    )
    assets = [_asset(n + 1, f"S{n:02d}") for n in range(41)]
    groups = []

    def first(request, symbols):
        groups.append(symbols[0])
        body = _payload(s for s in symbols if s != "S05")
        if "S27" in symbols:
            body["bars"]["S27"] = [{**body["bars"]["S27"][0], "v": -1}]
        return _whole(request, body)

    code, report, _, store = run(
        stamp,
        assets=assets,
        bars_reply=first,
        bars_end="2026-11-27T18:00:00Z" if same_session else None,
    )
    assert code == 0
    assert report["sip_prices"]["status"] == "partial"
    assert groups == ["S00", "S20", "S40"]
    saved = read_alpaca_sip_day(store, session=_FRI)
    assert saved is not None
    assert (len(saved.day.bars), len(saved.day.missing), len(saved.day.unverified)) == (20, 1, 20)
    return stamp, assets, store, saved


def test_partial_same_request_scope_fetches_only_unverified_groups(run, partial_day, monkeypatch):
    from baibai_jobs.integration import us_daily_prices

    stamp, _, store, saved = partial_day
    starts = []
    serialized_scopes = []
    canonical = us_daily_prices.canonical_json

    def count_scope(rows):
        assert len(rows) == saved.day.expected
        serialized_scopes.append(len(rows))
        return canonical(rows)

    monkeypatch.setattr(us_daily_prices, "canonical_json", count_scope)

    def denied(request, symbols):
        starts.append(symbols[0])
        return _whole(request, {}, status=403)

    def healthy(request, symbols):
        starts.append(symbols[0])
        return _whole(request, _payload(symbols))

    puts = store.put_keys.copy()
    code, report, _, _ = run(stamp, received_at=None, bars_reply=denied)
    assert code == 0
    assert report["sip_prices"]["http_errors"] == [403]
    assert starts == ["S20"]
    assert len(serialized_scopes) <= 2
    serialized_scopes.clear()
    assert store.put_keys == puts
    assert read_alpaca_sip_day(store, session=_FRI) == saved

    starts.clear()
    code, report, _, _ = run(stamp, received_at=None, bars_reply=healthy)
    assert code == 0
    assert report["sip_prices"]["status"] == "saved"
    assert starts == ["S20"]
    assert len(serialized_scopes) <= 2
    serialized_scopes.clear()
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
    assert serialized_scopes == []
    assert store.put_keys == puts
    assert read_alpaca_sip_day(store, session=_FRI) == repaired


@pytest.mark.parametrize(
    ("http_status", "covered"),
    [(401, False), (403, False), (429, False), (503, False), (403, True)],
)
def test_raw_sip_stop_preserves_cached_split_or_defers_new_requests(
    run, partial_day, monkeypatch, http_status, covered
):
    stamp, _, _, previous = partial_day
    if covered:
        # Reuse the already-verified split without consulting the provider.
        check = us_market_daily.split_acquisition_status
        monkeypatch.setattr(
            us_market_daily,
            "split_acquisition_status",
            lambda *a, **kw: replace(check(*a, **kw), status="covered"),
        )

    def refuse_raw(request, _symbols):
        return _whole(request, {}, status=http_status, fields={"Retry-After": "120"})

    def no_live_split(request, _store):
        pytest.fail(f"raw SIP paused, but split requested {request.url.path}")

    code, report, _, store = run(
        stamp, received_at=None, bars_reply=refuse_raw, split_reply=no_live_split
    )
    assert code == 0
    assert report["sip_prices"]["http_errors"] == [http_status]
    assert report["sip_prices"]["requests_stopped"] is True
    assert read_alpaca_sip_day(store, session=_FRI) == previous
    assert report["split_technical"] == ("covered" if covered else "not_attempted:sip_paused")


def test_partial_same_count_changed_identity_uses_independent_prices(run, partial_day):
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
    assert code == 0
    assert report["sip_prices"]["status"] == "saved"
    assert calls == ["/v2/calendar", *(["/v2/stocks/bars"] * 3)]
    assert store.put_keys != puts
    current = read_alpaca_sip_day(store, session=_FRI)
    assert current is not None
    assert current.day.scope_sha256 != saved.day.scope_sha256
    assert [bar.asset_id for bar in current.day.bars if bar.symbol == "S27"] == [UUID(int=200)]


@pytest.mark.parametrize("queued", [False, True])
def test_later_roster_cannot_replace_the_partial_scope_of_an_earlier_close(
    run, partial_day, queued
):
    partial_time, assets, store, saved = partial_day
    assets[27] = _asset(200, "S27")
    origin = partial_time if queued else _MON_ORIGIN
    stamp = origin + timedelta(days=1) if queued else origin
    received_at = _SHORT_CLOSE + timedelta(minutes=20) if queued else _MON_ORIGIN

    def no_split_request(request, _):
        pytest.fail(f"changed scope must not trigger split SIP: {request.url.path}")

    code, report, calls, _ = run(
        stamp,
        origin=origin,
        received_at=received_at,
        assets=assets,
        split_reply=no_split_request,
    )
    assert code == 0, report
    assert "/v2/stocks/bars" not in calls
    assert report["sip_prices"]["status"] == "partial"
    assert report["sip_prices"]["retry_status"] == "request_scope_changed"
    assert report["sip_prices"]["scope_sha256"] == saved.day.scope_sha256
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
        "listing_session": _FRI.isoformat(),
        "listing_received_at": _FRI_ORIGIN.isoformat(),
        "listing_warning": "older_master",
        "scope_sha256": saved.day.scope_sha256,
        "expected": 2,
        "observed": 2,
        "zero_volume": 0,
        "missing": 0,
        "unverified": 0,
    }
    assert read_current_listing_master(store)["US"].slice.session == _FRI


def test_no_current_targets_does_not_invent_a_price_attempt(run):
    code, report, calls, store = run(received_at=None, assets_status=403)
    assert code == 1
    assert calls == ["/v2/calendar", "/v2/assets"]
    assert report["sip_prices"] == {
        "status": "current_targets_unavailable",
        "session": _FRI.isoformat(),
        "closed_at": _SHORT_CLOSE.isoformat(),
    }
    assert report["listing_master"]["status"] == "failed"
    assert read_alpaca_sip_day(store, session=_FRI) is None


@pytest.mark.parametrize("receipt", [_TUE_ORIGIN, _FRI_ORIGIN])
def test_verified_fallback_master_collects_prices_with_real_date_and_warning(run, receipt):
    code, report, calls, store = run(received_at=receipt, assets_status=403)
    assert code == 0, report
    prices = report["sip_prices"]
    assert prices["status"] == "saved"
    assert prices["listing_session"] == receipt.date().isoformat()
    assert prices["listing_received_at"] == receipt.isoformat()
    assert prices["listing_warning"] == "older_master"
    assert prices["session"] == _FRI.isoformat()
    assert calls == ["/v2/calendar", "/v2/assets", "/v2/stocks/bars"]
    assert read_alpaca_sip_day(store, session=_FRI) is not None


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
        **({"http_errors": [403], "requests_stopped": True} if cause != "nonterminal_page" else {}),
        **(
            {"provider_reason": "recent_sip_data_not_permitted"}
            if cause == "recent_sip_denied"
            else {}
        ),
    }
    assert report["listing_master"]["status"] == "updated"
    assert read_current_listing_master(store)["US"].slice.session == _MON
    assert read_alpaca_sip_day(store, session=_FRI) is None


def test_all_failed_raw_can_retry_current_targets_without_a_sidecar(run):
    moved = [_asset(4, "AAPL", "NYSE"), _asset(5, "NEW")]

    def unavailable(request, symbols):
        assert symbols == ["AAPL", "NEW"]
        return _whole(request, {}, status=503)

    code, report, _, store = run(assets=moved, bars_reply=unavailable)
    assert code == 1
    assert report["sip_prices"]["status"] == "prices_unavailable"
    assert report["sip_prices"]["http_errors"] == [503]
    assert report["listing_master"]["status"] == "updated"
    assert read_alpaca_sip_day(store, session=_FRI) is None
    before = store.put_keys.copy()

    def actual_scope(request, symbols):
        assert symbols == ["AAPL", "NEW"]
        return _whole(request, _payload(symbols))

    code, report, calls, _ = run(received_at=None, bars_reply=actual_scope)
    assert code == 0
    assert report["sip_prices"]["status"] == "saved"
    assert calls == ["/v2/calendar", "/v2/stocks/bars"]
    assert store.put_keys == [*before, f"{PREFIX}{_FRI}.json"]
    saved = read_alpaca_sip_day(store, session=_FRI)
    assert saved is not None
    assert {(bar.mic, bar.symbol, bar.asset_id) for bar in saved.day.bars} == {
        ("XNYS", "AAPL", UUID(int=4)),
        ("XNAS", "NEW", UUID(int=5)),
    }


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
    assert code == 0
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
    assert code == 0
    assert report["sip_prices"]["status"] == "saved"
    assert calls == ["/v2/calendar", "/v2/assets", "/v2/stocks/bars"]
    assert report["listing_master"]["status"] == "updated"
    assert len(read_current_listing_master(store)["US"].slice.rows) == 2


def test_calendar_failure_does_not_acquire_prices_or_mutate_master(run):
    result, report, calls, store = run(calendar_status=403)
    assert result == 1
    assert calls == ["/v2/calendar"]
    assert report["status"] == "calendar_unavailable"
    assert report["http_status"] == 403
    assert read_current_listing_master(store)["US"].slice.session == _WED


def test_delayed_scheduled_creation_uses_latest_short_session_close(run):
    stamp = datetime(2026, 11, 27, 18, 16, tzinfo=UTC)
    result, report, calls, store = run(
        stamp,
        received_at=_TUE_ORIGIN,
        outgoing_at=_WED_ORIGIN,
        bars_session=_FRI,
        bars_end="2026-11-27T18:00:00Z",
    )
    assert result == 0, report
    assert calls == ["/v2/calendar", "/v2/assets", "/v2/stocks/bars"]
    assert report["sip_prices"]["status"] == "saved"
    assert report["sip_prices"]["session"] == _FRI.isoformat()
    assert report["sip_prices"]["listing_session"] == _FRI.isoformat()
    assert report["listing_master"]["status"] == "updated"
    assert report["listing_master"]["received_at"] == stamp.isoformat()
    assert read_alpaca_sip_day(store, session=_FRI) is not None


def test_aged_attempt_freezes_earlier_price_target_without_holding_current_master(run):
    stamp = datetime(2026, 11, 27, 18, 1, tzinfo=UTC)
    code, report, _, store = run(
        stamp,
        origin=_FRI_ORIGIN,
        received_at=_TUE_ORIGIN,
        outgoing_at=_WED_ORIGIN,
        bars_session=_WED,
    )
    assert code == 0
    assert report["sip_prices"]["status"] == "saved"
    assert report["sip_prices"]["session"] == _WED.isoformat()
    assert "split_retry_pin" not in report
    assert report["listing_master"]["status"] == "updated"
    assert read_current_listing_master(store)["US"].slice.session == _FRI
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


def test_relabelled_old_receipt_does_not_override_fresh_target_capture(run):
    def seed(store):
        original = prepare_alpaca_research_inventory(
            AlpacaAssetsReceipt(_FRI_ORIGIN, json.dumps(_ROWS).encode())
        ).current
        apply_listing_market_update(
            store, "US", lambda _: replace(original, slice=replace(original.slice, session=_MON))
        )

    code, report, calls, store = run(received_at=None, seed_sec=seed)
    assert code == 0
    assert report["sip_prices"]["status"] == "saved"
    assert report["listing_master"]["status"] == "updated"
    assert calls == ["/v2/calendar", "/v2/assets", "/v2/stocks/bars"]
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
    assert result == 0
    assert calls == ["/v2/calendar", "/v2/assets", "/v2/stocks/bars"]
    assert report["sip_prices"]["status"] == "saved"
    assert report["listing_master"]["status"] == "refresh_date_changed"
    assert read_current_listing_master(store)["US"].slice.session == _WED


def test_complete_raw_is_reused_after_current_roster_changes(run):
    stamp = _FRI_ORIGIN + timedelta(days=1)
    code, _, _, store = run(stamp)
    assert code == 0
    saved = read_alpaca_sip_day(store, session=_FRI)
    assert saved is not None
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
    assert code == 0
    assert report["sip_prices"]["status"] == "already_saved"
    assert "listing_session" not in report["sip_prices"]
    assert calls == ["/v2/calendar"]
    assert read_alpaca_sip_day(store, session=_FRI) == saved
    assert store.put_keys == puts


@pytest.mark.parametrize("field", ["closed_at", "duplicate_asset"])
def test_inconsistent_native_receipt_is_not_reused(run, field):
    stamp = _FRI_ORIGIN + timedelta(days=1)
    code, _, _, store = run(stamp, quoted=("AAPL",))
    assert code == 0
    key = f"{PREFIX}{_FRI}.json"
    day = json.loads(store.values[key].body)
    if field == "closed_at":
        day[field] = (_SHORT_CLOSE + timedelta(minutes=1)).isoformat()
    else:
        day["missing"] = [day["bars"][0]["asset_id"]]
    store.store_object(key, json.dumps(day).encode())
    puts = store.put_keys.copy()
    code, report, calls, _ = run(stamp, received_at=None)
    assert code == 1
    assert report["sip_prices"]["status"] == "failed"
    assert calls == ["/v2/calendar"]
    assert store.put_keys == puts


def test_missing_us_roster_keeps_saved_close_then_fresh_roster_targets_next_day(run):
    saturday = _FRI_ORIGIN + timedelta(days=1)
    code, _, _, store = run(saturday)
    assert code == 0
    saved = read_alpaca_sip_day(store, session=_FRI)
    assert saved is not None
    original_jp = read_current_listing_master(store)["JP"]
    # A current-master record can legitimately exist for Japan only.
    store.store_object(
        LISTING_MASTER_CURRENT_KEY, encode_current_listing_master({"JP": original_jp})
    )
    writes = store.put_keys.copy()

    code, report, calls, _ = run(saturday, received_at=None)
    assert code == 0
    assert report["sip_prices"]["status"] == "already_saved"
    assert report["listing_master"]["status"] == "market_closed"
    assert calls == ["/v2/calendar"]
    assert store.put_keys == writes

    fresh = [_asset(101, "NEW"), _asset(102, "NEXT")]
    code, report, calls, _ = run(received_at=None, assets=fresh)
    assert code == 0
    assert report["sip_prices"]["status"] == "already_saved"
    assert report["listing_master"]["status"] == "updated"
    assert calls == ["/v2/calendar", "/v2/assets"]

    def next_close(request, symbols):
        assert symbols == ["NEW", "NEXT"]
        return _whole(request, _payload(symbols, day=_MON))

    code, report, calls, _ = run(
        _NEXT_TUE_ORIGIN, received_at=None, assets=fresh, bars_session=_MON, bars_reply=next_close
    )
    assert code == 0
    assert report["sip_prices"]["status"] == "saved"
    assert report["sip_prices"]["session"] == _MON.isoformat()
    assert calls == ["/v2/calendar", "/v2/assets", "/v2/stocks/bars"]
    assert read_alpaca_sip_day(store, session=_FRI) == saved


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
    assert code == 0
    assert report["sip_prices"]["status"] == "partial"
    assert report["sip_prices"]["retry_status"] == "request_scope_changed"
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
    assert code == 0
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


@pytest.mark.parametrize(
    ("stage", "status"),
    [
        ("preflight", None),
        ("put", None),
        ("history", None),
        ("preflight", 401),
        ("put", 403),
        ("history", 429),
        ("preflight", 500),
        ("put", 500),
        ("history", 500),
    ],
)
def test_split_storage_failure_respects_stop_without_erasing_raw(run, monkeypatch, stage, status):
    from baibai_jobs.integration import us_history_current
    from baibai_jobs.integration.us_split_current import SPLIT_CURRENT_KEY

    method, target_key = {
        "preflight": ("get_checked_object", SPLIT_CURRENT_KEY),
        "put": ("put_file", SPLIT_CURRENT_KEY),
        "history": ("head", us_history_current.CURRENT_US_SPLIT_HISTORY),
    }[stage]
    original = getattr(_NativeStore, method)
    attempts = []
    sec_calls = []

    def fail_at_key(store, key, *args, **kwargs):
        if key == target_key:
            attempts.append(key)
            if status is None:
                raise R2OperationStopped("fixture split stop")
            raise R2Error("fixture split failure", http_status=status)
        return original(store, key, *args, **kwargs)

    def capture(*args, **kwargs):
        sec_calls.append(True)
        return "updated"

    log = []
    with monkeypatch.context() as patch:
        patch.setattr(_NativeStore, method, fail_at_key)
        patch.setattr(us_history_current, "Boto3R2Store", _NativeStore)
        code, report, _, store = run(
            identity_seen=_FRI_ORIGIN - timedelta(days=60),
            split_reply=_native_split_fixture(log, expect_master=_MON),
            capture_sec_identity=capture,
        )
    assert report["sip_prices"]["status"] == "saved"
    assert report["listing_master"]["status"] == "updated"
    assert attempts == [target_key]
    assert log.count("/v2/stocks/bars") == int(stage != "preflight")
    assert (SPLIT_CURRENT_KEY in store.values) == (stage == "history")
    saved = read_alpaca_sip_day(store, session=_FRI)
    assert saved is not None
    assert saved.day.bars
    rejected = status in {401, 403, 429}
    if status is None:
        assert report["split_technical"] == "unavailable:R2OperationStopped"
        assert report["sec_identity"] == "unavailable:R2OperationStopped"
    elif rejected:
        assert report["split_technical"] == "unavailable:r2_rejected"
        assert report["sec_identity"] == "not_attempted:r2_rejected"
    else:
        assert (
            report["split_technical"]
            == {
                "preflight": "unavailable",
                "put": "unavailable:R2Error",
                "history": "updated",
            }[stage]
        )
        assert report["sec_identity"] == "updated"
    assert sec_calls == ([True] if status == 500 else [])
    assert code == int(status is None)

    # A later independent run after the fixture's rejection is lifted reuses the saved raw.
    if (status is None or rejected) and stage != "history":
        before = store.put_keys.copy()
        resumed_log = []
        code, report, calls, _ = run(
            received_at=None,
            split_reply=_native_split_fixture(resumed_log, expect_master=_MON),
        )
        assert code == 0
        assert calls == ["/v2/calendar"]
        assert report["sip_prices"]["status"] == "already_saved"
        assert report["split_technical"] == "updated"
        assert resumed_log.count("/v2/stocks/bars") == 1
        assert read_alpaca_sip_day(store, session=_FRI) == saved
        assert f"{PREFIX}{_FRI}.json" not in store.put_keys[len(before) :]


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
    origin = _FRI_ORIGIN + timedelta(days=1)
    stamp = origin + timedelta(minutes=start_minute)
    clock = [stamp]
    encoded = []

    def cross_cutoff(*args, **kwargs):
        data = encode(*args, **kwargs)
        encoded.append(len(data))
        clock[:] = [origin + timedelta(minutes=cutoff_minute)]
        return data

    monkeypatch.setattr(us_split_current, "encode_source", cross_cutoff)
    code, report, _, store = run(
        stamp,
        origin=origin,
        event="workflow_dispatch",
        clock_ref=clock,
        identity_seen=_FRI_ORIGIN - timedelta(days=60),
        split_reply=_native_split_fixture([], expect_master=_WED),
    )
    assert code == 0
    assert report["sip_prices"]["status"] == "saved"
    assert report["listing_master"]["status"] == "market_closed"
    assert report["split_technical"] == "budget_exhausted"
    assert len(encoded) == 1
    assert encoded[0] > 0
    assert store.put_keys[-1] == f"{PREFIX}{_FRI}.json"
    assert us_split_current.SPLIT_CURRENT_KEY not in store.put_keys


def test_current_only_new_raw_uses_same_run_assets_without_a_us_master(run, monkeypatch):
    projections = []

    def project(receipt, *, previous):
        inventory = prepare_alpaca_research_inventory(receipt, previous=previous)
        projections.append(inventory.current)
        return inventory

    monkeypatch.setattr(us_market_daily, "prepare_alpaca_research_inventory", project)
    fresh = [_asset(101, "NEXT"), _asset(102, "NEW")]

    def check_scope(request, symbols):
        assert symbols == ["NEW", "NEXT"]
        return _whole(request, _payload(symbols))

    code, report, calls, store = run(received_at=None, assets=fresh, bars_reply=check_scope)
    assert code == 0
    assert report["sip_prices"]["status"] == "saved"
    assert report["sip_prices"]["session"] == _FRI.isoformat()
    assert report["sip_prices"]["listing_session"] == _MON.isoformat()
    assert report["listing_master"]["status"] == "updated"
    assert calls == ["/v2/calendar", "/v2/assets", "/v2/stocks/bars"]
    saved = read_alpaca_sip_day(store, session=_FRI)
    assert saved is not None
    assert {bar.symbol for bar in saved.day.bars} == {"NEW", "NEXT"}
    assert projections == [read_current_listing_master(store)["US"]]


def test_current_only_new_raw_accepts_actual_postclose_roster(run):
    late_receipt = _SHORT_CLOSE + timedelta(minutes=1)
    saturday = _FRI_ORIGIN + timedelta(days=1)
    code, report, calls, _ = run(saturday, received_at=late_receipt)
    assert code == 0
    assert report["sip_prices"]["status"] == "saved"
    assert report["sip_prices"]["session"] == _FRI.isoformat()
    assert report["sip_prices"]["listing_warning"] == "older_master"
    assert report["sip_prices"]["listing_received_at"] == late_receipt.isoformat()
    assert calls == ["/v2/calendar", "/v2/stocks/bars"]


@pytest.mark.parametrize("answer", ["denied", "all_missing", "sparse", "later_denied", "complete"])
@pytest.mark.parametrize("partial_day", [True], indirect=True)
def test_current_only_partial_collects_changed_targets_without_relabeling(run, partial_day, answer):
    stamp, assets, store, _saved = partial_day
    saved = read_alpaca_sip_day(store, session=_FRI)
    assert saved is not None
    assert saved.day.bars
    assert saved.day.unverified
    original = store.values[f"{PREFIX}{_FRI.isoformat()}.json"].body
    changed = [
        *(row for row in assets if row["symbol"] not in {"S00", "S01", "S02", "S03"}),
        _asset(201, "S01"),  # Same ticker, different asset.
        _asset(3, "S02", "NYSE"),  # Same asset and ticker, different market.
        _asset(4, "RENAMED"),  # Same asset, different ticker.
        _asset(200, "NEW"),
    ]
    seen = []

    def reply(request, symbols):
        seen.extend(symbols)
        if answer == "denied":
            return _whole(request, {}, status=403)
        if answer == "later_denied" and "S27" in symbols:
            return _whole(
                request,
                {"message": "subscription does not permit querying recent SIP data"},
                status=403,
            )
        if answer == "complete":
            return _whole(request, _payload(symbols))
        if answer == "all_missing":
            return _whole(request, _payload(()))
        payload = _payload(set(symbols) & {"NEW", "S04", "S06"})
        if "S04" in symbols:
            payload["bars"]["S04"] = [{**payload["bars"]["S04"][0], "v": 0}]
        if "S06" in symbols:
            payload["bars"]["S06"] = [{**payload["bars"]["S06"][0], "c": 11}]
        return _whole(request, payload)

    attempt = stamp + timedelta(minutes=1)
    _seed_listing(store, attempt, changed)
    code, report, calls, _ = run(
        attempt, received_at=None, bars_end="2026-11-27T18:01:00Z", bars_reply=reply
    )
    assert code == 0
    assert report["listing_master"]["status"] == "already_current"
    assert "/v2/stocks/bars" in calls
    assert "NEW" in seen
    current = read_alpaca_sip_day(store, session=_FRI)
    assert (
        report["sip_prices"]["current_target_observations"]
        == {
            "denied": 0,
            "all_missing": 0,
            "sparse": 3,
            "later_denied": 3,
            "complete": 41,
        }[answer]
    )
    if answer in {"denied", "all_missing"}:
        assert report["sip_prices"]["status"] == "partial"
        assert (
            report["sip_prices"]["retry_status"]
            == "current_capture_did_not_replace_previous_prices"
        )
        assert current == saved
    else:
        assert current is not None
        assert current.day.scope_sha256 != saved.day.scope_sha256
        assert current.day.expected == 41
        expected_symbols = {row["symbol"] for row in changed}
        if answer == "later_denied":
            assert report["sip_prices"]["status"] == "partial"
            assert report["sip_prices"]["http_errors"] == [403]
            assert report["sip_prices"]["requests_stopped"] is True
            assert report["sip_prices"]["provider_reason"] == "recent_sip_data_not_permitted"
            assert report["sip_prices"]["unverified"] == 20
            assert set(seen) == expected_symbols - {"S40"}
            assert current.day.unverified == tuple(UUID(int=i) for i in range(21, 41))
            assert calls.count("/v2/stocks/bars") == 2
        else:
            assert set(seen) == expected_symbols
            assert not current.day.unverified
        by_symbol = {bar.symbol: bar for bar in current.day.bars}
        if answer in {"sparse", "later_denied"}:
            retained = {
                bar.symbol: bar
                for bar in saved.day.bars
                if bar.symbol not in {"S00", "S01", "S02", "S03", "S04", "S06"}
            }
            assert set(by_symbol) == {"NEW", "S06"} | retained.keys()
            assert {symbol: by_symbol[symbol] for symbol in retained} == retained
            if answer == "later_denied":
                old = retained["S40"]
                selection = {
                    "instrument_id": old.instrument_id,
                    "venue": "XNAS",
                    "ticker": "S40",
                    "cutoff": old.received_at,
                }
                assert retained_sip_daily_close(current, **selection) == retained_sip_daily_close(
                    saved, **selection
                )
            assert by_symbol["S06"].close == 11
            assert [bar.symbol for bar in current.day.zero_volume] == ["S04"]
            assert UUID(int=201) in current.day.missing
            assert UUID(int=3) in current.day.missing
            assert UUID(int=4) in current.day.missing
            assert UUID(int=1) not in current.day.missing
        else:
            assert set(by_symbol) == set(seen)
        assert len(saved.day.bars) == 20
        assert store.values[f"l1/alpaca/sip-captures/v1/{saved.sha256}.json"].body == original


@pytest.mark.parametrize("denied", [True, False], ids=["forbidden", "invalid"])
@pytest.mark.parametrize("partial_day", [True], indirect=True)
def test_complete_saved_coverage_can_still_result_from_a_partial_sip_refresh(
    run, partial_day, denied
):
    stamp, assets, store, previous = partial_day
    changed = [
        row
        for row in assets
        if row["symbol"] != "S05" and (row["symbol"] < "S20" or row["symbol"] == "S40")
    ]
    changed.append(_asset(200, "NEW"))

    def reply(request, symbols):
        if "S40" not in symbols:
            return _whole(request, _payload(("NEW",)))
        if denied:
            return _whole(request, {}, status=403)
        invalid = _payload(("S40",))
        invalid["bars"]["S40"][0]["v"] = -1
        return _whole(request, invalid)

    attempt = stamp + timedelta(minutes=1)
    _seed_listing(store, attempt, changed)
    code, report, calls, _ = run(
        attempt, received_at=None, bars_end="2026-11-27T18:01:00Z", bars_reply=reply
    )
    assert code == 0
    assert calls.count("/v2/stocks/bars") == 2
    prices = report["sip_prices"]
    assert prices["status"] == "partial"
    assert prices.get("http_errors") == ([403] if denied else None)
    assert prices.get("requests_stopped", False) is denied
    assert prices["current_target_observations"] == 1
    assert (prices["observed"], prices["missing"], prices["unverified"]) == (21, 0, 0)
    current = read_alpaca_sip_day(store, session=_FRI)
    assert current is not None
    assert set(previous.day.bars) < set(current.day.bars)
    assert not current.day.unverified


def test_current_only_usable_retained_price_survives_failed_roster_refresh(run):
    saturday = _FRI_ORIGIN + timedelta(days=1)
    _, _, _, store = run(saturday)
    saved = read_alpaca_sip_day(store, session=_FRI)
    before = list(store.put_keys)
    code, report, calls, _ = run(received_at=None, assets_status=403)
    assert code == 0
    assert report["sip_prices"]["status"] == "already_saved"
    assert report["listing_master"]["status"] == "failed"
    assert calls == ["/v2/calendar", "/v2/assets"]
    assert read_alpaca_sip_day(store, session=_FRI) == saved
    assert store.put_keys == before


@pytest.mark.parametrize("has_split", [False, True])
def test_missing_roster_can_reuse_retained_split_but_never_start_an_unscoped_request(
    run, has_split
):
    from baibai_jobs.integration.us_split_current import read_current_us_technical

    saturday = _FRI_ORIGIN + timedelta(days=1)
    code, report, _, store = run(
        saturday,
        split_reply=_native_split_fixture([], expect_master=_WED) if has_split else None,
    )
    assert code == 0
    assert report["split_technical"] == ("updated" if has_split else "source_unavailable")
    saved = read_alpaca_sip_day(store, session=_FRI)
    assert saved is not None
    assert saved.day.bars

    # An unrelated market may be the only remaining current target list.
    jp = read_current_listing_master(store)["JP"]
    store.store_object(LISTING_MASTER_CURRENT_KEY, encode_current_listing_master({"JP": jp}))
    before = store.put_keys.copy()

    def no_unscoped_request(*_args):
        pytest.fail("no new Alpaca targeted request may use an absent US list")

    code, report, calls, _ = run(saturday, received_at=None, split_reply=no_unscoped_request)
    assert code == 0
    assert report["sip_prices"]["status"] == "already_saved"
    assert report["split_technical"] == ("covered" if has_split else "current_targets_unavailable")
    assert calls == ["/v2/calendar"]
    assert store.put_keys == before
    assert read_alpaca_sip_day(store, session=_FRI) == saved
    ready = read_current_us_technical(store, cutoff=saturday)
    if has_split:
        assert ready is not None
        assert ready.technical.price_session == _FRI
        assert ready.technical.closed_at == _SHORT_CLOSE
    else:
        assert ready is None
