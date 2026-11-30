from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from uuid import UUID

import pytest
from botocore.exceptions import ReadTimeoutError
from httpx2 import MockTransport
from tests.helpers.r2_store import CheckedMemoryR2Store, VerifiedMemoryR2Store
from tests.jobs.integration.test_us_daily_live import _daily_rows, _response

from baibai_engine.data_collection.providers.alpaca_assets import ASSETS_URL
from baibai_engine.data_collection.providers.alpaca_http import AlpacaCredentials
from baibai_engine.data_collection.providers.alpaca_sip_native import PREFIX, read_alpaca_sip_day
from baibai_engine.storage.objects.r2 import R2Error
from baibai_jobs.integration import us_market_daily
from baibai_jobs.integration.listing_master_current import LISTING_MASTER_CURRENT_KEY
from baibai_jobs.integration.us_current_roster_backfill import (
    read_current_roster_sip_backfill,
    run_current_roster_sip_backfill,
)

_DAY = date(2026, 11, 27)
_CLOSE = datetime(2026, 11, 27, 18, tzinfo=UTC)
_NOW = datetime(2026, 11, 29, 9, 30, tzinfo=UTC)
_KEY = f"l1/alpaca/sip-daily/current-roster/v1/{_DAY}.json"
_NATIVE = f"{PREFIX}{_DAY}.json"
_CREDS = AlpacaCredentials("fixture-paper", "fixture-paper-secret")


def _assets(*symbols):
    return [
        {
            "id": str(UUID(int=index)),
            "class": "us_equity",
            "exchange": "NYSE" if symbol == "KO" else "NASDAQ",
            "symbol": symbol,
            "status": "active",
            "tradable": False,
        }
        for index, symbol in enumerate(symbols, 1)
    ]


def _handler(request, *, assets, bars, calls):
    assert request.method == "GET"
    assert request.headers["APCA-API-KEY-ID"] == _CREDS.key
    assert request.headers["APCA-API-SECRET-KEY"] == _CREDS.secret
    if request.url.path == "/v2/calendar":
        assert request.url.params["start"] == request.url.params["end"] == str(_DAY)
        calls.append("calendar")
        return _response(request, [{"date": str(_DAY), "open": "09:30", "close": "13:00"}])
    if request.url.path == "/v2/assets":
        assert str(request.url) == ASSETS_URL
        calls.append("assets")
        return _response(request, assets)
    assert request.url.path == "/v2/stocks/bars"
    assert request.url.params["start"] == request.url.params["end"] == str(_DAY)
    assert request.url.params["feed"] == "sip"
    assert request.url.params["asof"] == "-"
    assert request.url.params["adjustment"] == "raw"
    symbols = request.url.params["symbols"].split(",")
    calls.append(tuple(symbols))
    return bars(request, symbols)


def _healthy(request, symbols):
    return _response(request, _daily_rows(symbols))


@pytest.mark.parametrize(
    "receipt_outcome", ["acknowledged", "response_lost", "never_committed", "other_body", "denied"]
)
def test_cli_writes_only_scoped_native_day_and_reads_the_actual_later_roster(
    monkeypatch, capsys, receipt_outcome
):
    class ResponseStore(CheckedMemoryR2Store):
        def put_file(self, key, path, **options):
            if receipt_outcome == "acknowledged":
                return super().put_file(key, path, **options)
            if receipt_outcome in {"response_lost", "other_body"}:
                super().put_file(key, path, **options)
                if receipt_outcome == "other_body":
                    other = json.loads(path.read_bytes())
                    other["current_roster"]["received_count"] += 1
                    self.store_object(key, json.dumps(other).encode())
            else:
                self.put_keys.append(key)
                if receipt_outcome == "denied":
                    raise R2Error("fixture authorization refusal", http_status=403)
            raise R2Error("R2 put-object timed out") from ReadTimeoutError(
                endpoint_url="https://fixture.invalid"
            )

    store = ResponseStore()
    store.store_object(LISTING_MASTER_CURRENT_KEY, b"do not rotate shared master")
    store.store_object(_NATIVE, b"do not replace canonical day")
    calls = []

    def traded_zero_and_omitted(request, symbols):
        assert symbols == ["AAPL", "GOOG", "KO"]
        response = _daily_rows(["KO", "GOOG"])
        response["bars"]["GOOG"] = [{**response["bars"]["GOOG"][0], "v": 0}]
        return _response(request, response)

    monkeypatch.setattr(us_market_daily, "Boto3R2Store", lambda **_: store)
    monkeypatch.setattr(us_market_daily, "_now", lambda: _NOW)
    monkeypatch.setattr(us_market_daily, "alpaca_paper_credentials_from_env", lambda: _CREDS)
    monkeypatch.setattr(
        us_market_daily,
        "HTTPTransport",
        lambda **_: MockTransport(
            lambda req: _handler(
                req, assets=_assets("KO", "AAPL", "GOOG"), bars=traded_zero_and_omitted, calls=calls
            )
        ),
    )
    monkeypatch.setattr(us_market_daily, "USSecDailySource", lambda *_a, **_kw: pytest.fail("SEC"))
    args = [
        "--event",
        "workflow_dispatch",
        "--run-created-at",
        _NOW.isoformat(),
        "--current-roster-backfill",
        str(_DAY),
    ]
    succeeded = receipt_outcome in {"acknowledged", "response_lost"}
    assert us_market_daily.main(args) == int(not succeeded)
    report = json.loads(capsys.readouterr().out)
    assert store.put_keys == [_KEY]
    assert store.get_keys == [_KEY] * (1 if receipt_outcome == "denied" else 2)
    assert store.values[_NATIVE].body == b"do not replace canonical day"
    assert store.values[LISTING_MASTER_CURRENT_KEY].body == b"do not rotate shared master"
    if not succeeded:
        assert report == {"status": "failed", "reason": "R2Error"}
        assert (_KEY in store.values) is (receipt_outcome == "other_body")
        return
    assert report["scope"] == "current_alpaca_roster"
    assert report["historical_listing_identity_verified"] is False
    assert report["roster_received_at"] == _NOW.isoformat()
    assert (report["observed"], report["zero_volume"], report["missing"], report["unverified"]) == (
        1,
        1,
        1,
        0,
    )
    assert calls == ["calendar", "assets", ("AAPL", "GOOG", "KO")]
    saved = read_current_roster_sip_backfill(store, session=_DAY)
    assert saved is not None
    assert saved.roster.received_at == _NOW
    assert saved.roster.slice.session == _NOW.date()
    assert saved.prices.session == _DAY
    assert saved.prices.closed_at == _CLOSE
    assert [bar.symbol for bar in saved.prices.bars] == ["KO"]
    assert saved.prices.missing == (UUID(int=2),)
    (zero,) = saved.prices.zero_volume
    assert zero.symbol == "GOOG"
    assert zero.volume == 0
    assert zero.received_at == _NOW
    assert saved.prices.expected == 3
    assert store.put_keys == [_KEY]
    assert store.values[_NATIVE].body == b"do not replace canonical day"
    assert store.values[LISTING_MASTER_CURRENT_KEY].body == b"do not rotate shared master"
    calls.clear()
    assert us_market_daily.main(args) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "already_saved"
    assert calls == []
    assert store.put_keys == [_KEY]


def test_explicit_session_has_to_be_closed_at_real_run_start():
    store = VerifiedMemoryR2Store()
    calls = []
    code, report = run_current_roster_sip_backfill(
        store,
        session=_DAY,
        run_created_at=_CLOSE - timedelta(minutes=1),
        credentials=_CREDS,
        transport=MockTransport(lambda req: _handler(req, assets=[], bars=_healthy, calls=calls)),
        clock=lambda: _NOW,
    )
    assert code == 1
    assert report["status"] == "session_not_closed"
    assert calls == ["calendar"]
    assert store.put_keys == []


@pytest.mark.parametrize(
    ("event", "session"), [("schedule", str(_DAY)), ("workflow_dispatch", "20261127")]
)
def test_bad_cli_scope_is_rejected_before_opening_any_store(event, session, monkeypatch):
    monkeypatch.setattr(us_market_daily, "Boto3R2Store", lambda **_: pytest.fail("R2"))
    with pytest.raises(SystemExit) as stopped:
        us_market_daily.main(
            [
                "--event",
                event,
                "--run-created-at",
                _NOW.isoformat(),
                "--current-roster-backfill",
                session,
            ]
        )
    assert stopped.value.code == 2


def test_retry_only_unverified_batches_uses_initial_roster_without_fabricating_absence():
    store = VerifiedMemoryR2Store()
    symbols = tuple(f"A{i:02d}" for i in range(21))
    calls = []

    def denied_last(request, requested):
        if requested == [symbols[-1]]:
            return _response(request, {}, status=403)
        return _healthy(request, requested)

    def invoke(now, bars, assets):
        return run_current_roster_sip_backfill(
            store,
            session=_DAY,
            run_created_at=now,
            credentials=_CREDS,
            transport=MockTransport(
                lambda req: _handler(req, assets=assets, bars=bars, calls=calls)
            ),
            clock=lambda: now,
        )

    code, report = invoke(_NOW, denied_last, _assets(*symbols))
    assert code == 1
    assert report["status"] == "partial"
    assert (report["observed"], report["missing"], report["unverified"]) == (20, 0, 1)
    assert report["http_errors"] == [403]
    calls.clear()
    later = _NOW + timedelta(hours=1)
    code, report = invoke(later, _healthy, _assets("NEW"))
    assert code == 0
    assert report["status"] == "saved"
    assert calls == ["calendar", (symbols[-1],)]
    saved = read_current_roster_sip_backfill(store, session=_DAY)
    assert saved is not None
    assert saved.roster.received_at == _NOW
    assert len(saved.prices.bars) == 21
    assert saved.prices.bars[-1].received_at == later
    assert store.put_keys == [_KEY, _KEY]
    assert read_alpaca_sip_day(store, session=_DAY) is None
