from __future__ import annotations

import base64
import json
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from urllib.parse import parse_qs, urlsplit

import pytest
from httpx2 import ByteStream, MockTransport, Response
from tests.helpers.r2_store import CheckedMemoryR2Store

import baibai_jobs.integration.us_history_sample as job
from baibai_engine.data_collection.providers.alpaca import BarsResponse
from baibai_engine.storage.objects.r2 import LakeCASConflict, LakePublishError, R2Error

_YEAR = 2025
_NOW = datetime(2026, 11, 1, tzinfo=UTC)
_KEY = f"{job.PREFIX}{_YEAR}.json"
_A = "2025-01-02T05:00:00Z"
_B = "2025-12-31T05:00:00Z"


def _bar(stamp=_A, **fields):
    return {"t": stamp, "o": 100, "h": 104, "l": 99, "c": 101, "v": 100, **fields}


def _wire(groups, token=None):
    return json.dumps({"bars": groups, "next_page_token": token}, indent=2).encode()


def _one_each():
    return {symbol: [_bar()] for symbol in job.SYMBOLS}


def _run(store, payloads, *, now=_NOW, year=_YEAR):
    reads = []
    pending = iter(payloads)

    def read(url):
        reads.append(url)
        item = next(pending)
        status, body = item if isinstance(item, tuple) else (200, item)
        return BarsResponse(status, now + timedelta(seconds=len(reads)), body)

    return job.run_history_sample(store, year=year, now=now, read_page=read), reads


def _no_read(_):
    pytest.fail("Alpaca must not be contacted")


def test_actual_cli_uses_exact_scope_and_preserves_native_pages(monkeypatch, capsys):
    original = (_wire(_one_each(), "end"), _wire({"SPY": [_bar(_B, v=0)]}))
    requests = []

    def reply(request):
        requests.append(request)
        return Response(
            200,
            headers={"Content-Type": "application/json"},
            stream=ByteStream(original[len(requests) - 1]),
            request=request,
        )

    class Store(CheckedMemoryR2Store):
        def get_checked_object(self, key, *, max_bytes, single_attempt):
            assert key == _KEY
            assert single_attempt is True
            return super().get_checked_object(key, max_bytes=max_bytes)

        def put_file(self, key, path, **options):
            assert options["if_none_match"] is True
            assert options["if_match"] is None
            return super().put_file(key, path, **options)

    store = Store()
    store.store_object("l1/alpaca/sip-split-window/v1/current.json.zst", b"unrelated current")
    monkeypatch.setattr(job, "Boto3R2Store", Store)
    monkeypatch.setattr(Store, "__new__", staticmethod(lambda *_args, **_kwargs: store))
    monkeypatch.setattr(Store, "__init__", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(job, "HTTPTransport", lambda **_: MockTransport(reply))
    monkeypatch.setattr(job, "_now", lambda: _NOW)
    monkeypatch.setenv("APCA_API_KEY_ID", "test-key")
    monkeypatch.setenv("APCA_API_SECRET_KEY", "test-secret")

    assert job.main(["--year", str(_YEAR)]) == 0
    out = capsys.readouterr().out
    msg = json.loads(out)
    assert msg["status"] == "saved"
    assert msg["pages"] == 2
    assert msg["coverage"] == {
        symbol: (
            {"count": 2, "first": "2025-01-02", "last": "2025-12-31"}
            if symbol == "SPY"
            else {"count": 1, "first": "2025-01-02", "last": "2025-01-02"}
        )
        for symbol in job.SYMBOLS
    }
    assert not msg["historical_availability_proven"]
    assert all(item not in out for item in ("body_b64", "request_url", "test-secret"))
    assert store.put_keys == [_KEY]
    assert store.get_bytes("l1/alpaca/sip-split-window/v1/current.json.zst") == b"unrelated current"
    annual = store.values[_KEY].body
    assert msg["sha256"] == sha256(annual).hexdigest()
    assert msg["bytes"] == len(annual)
    archive = json.loads(annual)
    assert archive["year"] == _YEAR
    for page, response, request, cursor in zip(
        archive["pages"], original, requests, (None, "end"), strict=True
    ):
        assert request.headers["APCA-API-KEY-ID"] == "test-key"
        assert str(request.url) == page["request_url"]
        actual = urlsplit(page["request_url"])
        assert (actual.scheme, actual.netloc, actual.path) == (
            "https",
            "data.alpaca.markets",
            "/v2/stocks/bars",
        )
        assert parse_qs(actual.query) == {
            "symbols": [",".join(job.SYMBOLS)],
            "start": ["2025-01-01"],
            "end": ["2025-12-31"],
            "limit": ["400"],
            "sort": ["asc"],
            "timeframe": ["1Day"],
            "feed": ["sip"],
            "adjustment": ["split"],
            "asof": ["-"],
            "currency": ["USD"],
            **({"page_token": [cursor]} if cursor else {}),
        }
        assert base64.b64decode(page["body_b64"], validate=True) == response
        assert page["body_sha256"] == sha256(response).hexdigest()
        assert datetime.fromisoformat(page["received_at"]) == _NOW
    assert b"test-secret" not in annual
    assert b"test-key" not in annual

    monkeypatch.delenv("APCA_API_KEY_ID")
    monkeypatch.delenv("APCA_API_SECRET_KEY")
    assert job.main(["--year", str(_YEAR)]) == 0
    retry = json.loads(capsys.readouterr().out)
    assert retry == {**msg, "status": "already_saved"}
    assert len(requests) == 2
    assert store.put_keys == [_KEY]


@pytest.mark.parametrize(
    ("now", "year"),
    [
        (datetime(2026, 1, 1, 4, 59, tzinfo=UTC), 2025),
        (_NOW, 2026),
        (_NOW, 2027),
        (_NOW.replace(tzinfo=None), 2025),
        (_NOW, 0),
        (_NOW, 2015),
    ],
)
def test_year_must_end_in_new_york_before_any_io(now, year):
    store = CheckedMemoryR2Store()
    with pytest.raises(ValueError, match="closed New York"):
        job.run_history_sample(store, year=year, now=now, read_page=_no_read)
    assert not store.get_keys
    assert not store.put_keys


@pytest.mark.parametrize(
    ("payloads", "reason"),
    [
        ([(403, b"not admitted")], "http_status"),
        ([_wire(_one_each(), "next"), (429, b"throttled")], "http_status"),
        ([b'{"bars": {}}'], "invalid_cursor"),
        ([_wire({"INVALID": [_bar()]})], "scope_mismatch"),
        ([_wire({"SPY": [_bar()] * 401})], "invalid_envelope"),
        ([_wire({}, f"next-{i}") for i in range(16)], "page_limit"),
        ([_wire({**_one_each(), "SPY": [_bar(o=float("inf"))]})], "invalid_envelope"),
    ],
)
def test_incomplete_response_never_gets_a_storage_key(payloads, reason):
    store = CheckedMemoryR2Store()
    (code, report), urls = _run(store, payloads)
    assert code == 1
    assert report["status"] == "capture_incomplete"
    assert report["reason"] == reason
    assert len(urls) == len(payloads)
    assert not store.values
    assert not store.put_keys


@pytest.mark.parametrize(
    "payloads",
    [
        [_wire({})],
        [_wire({"SPY": [_bar()]})],
        [_wire({**_one_each(), "SPY": [_bar("2024-12-31T05:00:00Z")]})],
        [_wire({**_one_each(), "SPY": [_bar("2025-01-02T05:01:00Z")]})],
        [_wire({**_one_each(), "SPY": [_bar(v=-1)]})],
        [_wire({**_one_each(), "SPY": [_bar(c=0)]})],
        [_wire({**_one_each(), "SPY": [_bar(o=True)]})],
        [_wire({**_one_each(), "SPY": [_bar(h=1)]})],
        [_wire(_one_each(), "next"), _wire({"SPY": [_bar()]})],
        [_wire({**_one_each(), "SPY": [_bar()] * 2})],
    ],
)
def test_invalid_or_duplicate_rows_never_get_a_storage_key(payloads):
    store = CheckedMemoryR2Store()
    with pytest.raises(ValueError, match=r"Alpaca|annual SIP"):
        _run(store, payloads)
    assert not store.values
    assert not store.put_keys


@pytest.mark.parametrize("damage", ["year", "sha", "time", "url", "terminal"])
def test_existing_object_is_verified_before_skip_and_never_overwritten(damage):
    store = CheckedMemoryR2Store()
    (code, _), _ = _run(store, [_wire(_one_each())])
    assert code == 0
    archive = json.loads(store.values[_KEY].body)
    page = archive["pages"][0]
    if damage == "year":
        archive["year"] = 2024
    elif damage == "sha":
        page["body_sha256"] = "1" * 64
    elif damage == "time":
        page["received_at"] = "2025-12-31T00:00:00Z"
    elif damage == "url":
        page["request_url"] = page["request_url"].replace("feed=sip", "feed=iex")
    elif damage == "terminal":
        body = _wire(_one_each(), "missing")
        page["body_b64"] = base64.b64encode(body).decode()
        page["body_sha256"] = sha256(body).hexdigest()
    store.store_object(_KEY, corrupt := json.dumps(archive).encode())
    with pytest.raises(ValueError, match="annual SIP"):
        job.run_history_sample(store, year=_YEAR, now=_NOW, read_page=_no_read)
    assert store.values[_KEY].body == corrupt
    assert store.put_keys == [_KEY]


@pytest.mark.parametrize("lost_ack", [False, True])
def test_one_create_then_verified_readback_whether_raced_or_ack_lost(lost_ack):
    existing = CheckedMemoryR2Store()
    (code, saved), _ = _run(existing, [_wire(_one_each())])
    assert code == 0

    class Store(CheckedMemoryR2Store):
        def put_file(self, key, path, **options):
            if lost_ack:
                super().put_file(key, path, **options)
                raise LakePublishError("lost response")
            self.put_keys.append(key)
            self.store_object(key, existing.values[key].body)
            raise LakeCASConflict("race won by another invocation")

    store = Store()
    (code, result), _ = _run(store, [_wire(_one_each())])
    assert code == 0
    assert result["status"] == ("saved" if lost_ack else "already_saved")
    assert store.put_keys == [_KEY]
    if not lost_ack:
        assert result["sha256"] == saved["sha256"]


@pytest.mark.parametrize("status", [401, 403, 429])
def test_explicit_r2_rejection_does_not_read_back_or_retry(status):
    class Store(CheckedMemoryR2Store):
        def put_file(self, key, path, **options):
            self.put_keys.append(key)
            raise R2Error("explicit rejection", http_status=status)

    store = Store()
    with pytest.raises(R2Error, match="explicit rejection"):
        _run(store, [_wire(_one_each())])
    assert store.get_keys == [_KEY]
    assert store.put_keys == [_KEY]
    assert not store.values
