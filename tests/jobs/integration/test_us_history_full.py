from __future__ import annotations

import itertools
import json
from base64 import b64decode
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from io import BytesIO
from types import SimpleNamespace
from urllib.parse import parse_qs
from uuid import UUID
from zoneinfo import ZoneInfo

import pytest
from botocore.exceptions import ClientError, NoCredentialsError, ReadTimeoutError
from botocore.stub import Stubber
from httpx2 import ByteStream, MockTransport, Response
from tests.engine.storage.test_r2_verified_read import make_store
from tests.helpers.alpaca_assets import asset as _asset
from tests.helpers.r2_store import CheckedMemoryR2Store

from baibai_engine.data_collection.providers.alpaca_assets import ASSETS_URL
from baibai_engine.data_collection.providers.alpaca_http import AlpacaCredentials
from baibai_engine.storage.objects.r2 import R2Error
from baibai_jobs.integration import us_history_full as job
from baibai_jobs.integration.listing_master_current import LISTING_MASTER_CURRENT_KEY
from baibai_jobs.integration.us_history_scope import US_HISTORY_PREFIX, history_period_prefix
from baibai_jobs.integration.us_history_store import history_shard_key

_NOW = datetime(2026, 11, 29, 14, tzinfo=UTC)
_LATER = _NOW + timedelta(minutes=1)
_NY = ZoneInfo("America/New_York")
_YEAR = 2025
_MANIFEST = history_period_prefix(_YEAR) + "manifest.json"
_ROSTER = history_period_prefix(_YEAR) + "roster.json"
_FIRST = history_shard_key(_YEAR, 0)
_SECOND = history_shard_key(_YEAR, 1)
_CHECKPOINT = history_period_prefix(_YEAR) + "checkpoints/0000.json"


class _RunClock:
    def __init__(self, started=_NOW):
        self.started = started
        self.elapsed = 0.0

    def wall(self):
        return self.started + timedelta(seconds=self.elapsed)

    def monotonic(self):
        return self.elapsed

    def wait(self, delay):
        self.elapsed += delay


class _CreateOnly(CheckedMemoryR2Store):
    def put_file(self, key, path, **kwargs):
        assert kwargs["if_none_match"] is True
        assert kwargs["if_match"] is None
        return super().put_file(key, path, **kwargs)


def _encode(data):
    return json.dumps(data, indent=2).encode()


def _bar(day, *, volume):
    native_local_midnight = datetime.combine(day, datetime.min.time(), tzinfo=_NY)
    stamp = native_local_midnight.astimezone(UTC).isoformat().replace("+00:00", "Z")
    return {"t": stamp, "o": 100, "h": 104, "l": 99, "c": 101, "v": volume}


def _bars(groups, token=None):
    return _encode({"bars": groups, "next_page_token": token})


def _priced(day=date(2025, 1, 2)):
    return (200, _bars({"DIRECT": [_bar(day, volume=100)]}))


def _good_year():
    return (_priced(), (200, _bars({})))


def _response(request, status, body):
    return Response(
        status,
        headers={"Content-Type": "application/json"},
        stream=ByteStream(body),
        request=request,
    )


def _run(
    store,
    *,
    year=_YEAR,
    through=None,
    started=_NOW,
    admit_assets=True,
    new_symbol=None,
    admit_calendar=True,
    bars=(),
    calendars_closed=frozenset(),
    skip_month=None,
    max_shards=None,
):
    requests = []
    clock = _RunClock(started)
    pending = iter(bars)
    asset_rows = [
        _asset(90, "DIRECT", exchange="NYSE"),
        _asset(91, "PAPER", tradable=False),
        _asset(92, "OTHERMKT", exchange="OTC"),
    ]

    symbols = ["DIRECT", "PAPER"]
    if new_symbol is not None:
        symbols.append(new_symbol)
        asset_rows.append(_asset(93, new_symbol, exchange="NYSE"))

    def calendar_rows(start, end):
        if start.month == skip_month:
            return []
        day = start
        while (day.weekday() >= 5 or day in calendars_closed) or day.day == 1:
            day += timedelta(days=1)
        days = {day} if day <= end else set()
        if through == end and end.weekday() < 5 and end not in calendars_closed:
            days.add(end)
        return [
            {
                "date": item.isoformat(),
                "open": "09:30",
                "close": "13:00" if item == date(2026, 11, 27) else "16:00",
            }
            for item in sorted(days)
        ]

    def handler(request):
        parameters = parse_qs(request.url.query.decode())
        assert request.method == "GET"
        assert request.headers["APCA-API-KEY-ID"] == "test-key"
        assert request.headers["APCA-API-SECRET-KEY"] == "test-secret"
        requests.append((request.url.path, parameters, clock.elapsed))
        if request.url.path == "/v2/assets":
            assert admit_assets, "unnecessary roster refresh"
            assert str(request.url) == ASSETS_URL
            return _response(request, 200, _encode(asset_rows))
        if request.url.path == "/v2/calendar":
            assert admit_calendar, "unnecessary calendar refresh"
            assert parameters["date_type"] == ["TRADING"]
            start, end = (date.fromisoformat(parameters[k][0]) for k in ("start", "end"))
            return _response(request, 200, _encode(calendar_rows(start, end)))
        assert request.url.host == "data.alpaca.markets"
        assert request.url.path == "/v2/stocks/bars"
        assert parameters["symbols"] == [",".join(sorted(symbols))]
        assert parameters["feed"] == ["sip"]
        assert parameters["asof"] == ["-"]
        assert parameters["adjustment"] == ["split"]
        assert parameters["limit"] == ["400"]
        status, response = next(pending)
        return _response(request, status, response)

    with MockTransport(handler) as transport:
        code, report = job.run_history_full(
            store,
            year=year,
            through=through,
            max_shards=max_shards,
            credentials=lambda: AlpacaCredentials("test-key", "test-secret"),
            transport=transport,
            clock=clock.wall,
            monotonic_clock=clock.monotonic,
            wait=clock.wait,
        )
    assert next(pending, None) is None, report
    return code, report, requests


def test_terminal_missing_zero_and_unverified_stay_separate_across_actual_resume():
    store = _CreateOnly()
    store.store_object(LISTING_MASTER_CURRENT_KEY, b"untouched current")
    first_day = date(2025, 1, 2)
    order = (
        (200, _bars({"DIRECT": [_bar(first_day, volume=12345)]}, "next")),
        (200, _bars({"PAPER": [_bar(first_day, volume=0)]})),
        (503, b"service unavailable with internal info"),
    )
    code, first, requests = _run(store, bars=order)
    assert code == 1
    assert first["status"] == "capture_incomplete"
    assert first["http_status"] == 503
    assert first["shards_planned"] == 2
    assert first["shards_verified"] == 1
    assert first["shards_saved_this_run"] == 1
    assert first["expected"] == 24
    assert first["unverified"] == 12
    assert first["missing"] == 10
    assert first["priced"] == first["zero_volume"] == 1
    assert first["source_requests"] == len(requests) == 16
    assert all(b[2] - a[2] >= 1.71499 for a, b in itertools.pairwise(requests))
    assert requests[-2][1]["page_token"] == ["next"]
    assert _FIRST in store.values
    assert _CHECKPOINT in store.values
    assert _SECOND not in store.values
    assert _MANIFEST not in store.values
    original_calendar = store.values[history_period_prefix(_YEAR) + "calendar.json"].body
    original_shard = store.values[_FIRST].body
    parsed = json.loads(original_shard)
    assert [b64decode(page[3], validate=True) for page in parsed["pages"]] == [
        payload for _, payload in order[:2]
    ]
    assert all("test-secret" not in part for part in [original_shard.decode(), json.dumps(first)])

    store.get_keys.clear()
    store.head_keys.clear()
    code, done, resumed = _run(
        store, started=_LATER, admit_assets=False, admit_calendar=False, bars=((200, _bars({})),)
    )
    assert resumed[0][1]["start"] == ["2025-07-02"]
    assert len(resumed) == done["source_requests"] == 1
    assert code == 0
    assert done["status"] == "saved"
    assert done["scope"] == "current_alpaca_roster"
    assert done["missing"] == 22
    assert done["unverified"] == 0
    assert done["zero_volume"] == done["priced"] == 1
    assert done["shards_verified"] == 2
    assert done["shards_verified_by_head"] == 1
    assert done["shards_saved_this_run"] == 1
    assert _FIRST in store.head_keys
    assert _FIRST not in store.get_keys
    assert store.values[_FIRST].body == original_shard
    assert store.values[history_period_prefix(_YEAR) + "calendar.json"].body == original_calendar
    assert store.values[LISTING_MASTER_CURRENT_KEY].body == b"untouched current"
    assert store.put_keys == [
        _ROSTER,
        history_period_prefix(_YEAR) + "calendar.json",
        _FIRST,
        _CHECKPOINT,
        _SECOND,
        _MANIFEST,
    ]
    assert not store.delete_keys
    manifest = store.values[_MANIFEST].body
    assert sha256(manifest).hexdigest() == done["sha256"]
    assert [item["sha256"] for item in json.loads(manifest)["shards"]] == [
        sha256(store.values[k].body).hexdigest() for k in (_FIRST, _SECOND)
    ]
    store.get_keys.clear()
    store.head_keys.clear()
    again_code, again, again_requests = _run(
        store, started=_LATER, admit_assets=False, admit_calendar=False
    )
    assert again_code == 0
    assert again["status"] == "already_saved"
    for field in ("sha256", "expected", "priced", "zero_volume", "missing", "unverified"):
        assert again[field] == done[field]
    assert again["shards_verified_by_head"] == 0
    assert not again_requests
    assert not store.head_keys
    assert store.get_keys == [_MANIFEST]
    assert store.put_keys.count(_MANIFEST) == 1


def test_new_period_requests_new_current_assets_even_with_an_older_sealed_capture():
    store = _CreateOnly()
    result, previous, _ = _run(store, bars=_good_year())
    assert result == 0
    fixed_roster = store.values[_ROSTER].body
    # An already sealed first-campaign capture may exist under the original address.
    store.values[US_HISTORY_PREFIX + "roster.json"] = store.values.pop(_ROSTER)
    through = date(2026, 1, 5)
    code, bounded, requests = _run(
        store,
        year=2026,
        through=through,
        started=datetime(2028, 11, 29, 14, tzinfo=UTC),
        new_symbol="NEW",
        bars=(_priced(date(2026, 1, 2)),),
    )
    assert code == 0
    assert bounded["through"] == through.isoformat()
    assert bounded["last_session"] == through.isoformat()
    assert bounded["first_session"] == "2026-01-02"
    assert set(requests[0][1]["start"]) == {"2026-01-01"}
    assert requests[-1][1]["end"] == [through.isoformat()]
    period_prefix = history_period_prefix(2026, through=through)
    assert period_prefix != history_period_prefix(2026)
    assert bounded["eligible_symbols"] == 3
    assert "/v2/assets" in [req[0] for req in requests]
    assert store.values[period_prefix + "roster.json"].body != fixed_roster
    assert store.values[US_HISTORY_PREFIX + "roster.json"].body == fixed_roster
    before = list(store.put_keys)
    code, reread, calls = _run(store, started=_LATER, admit_assets=False, admit_calendar=False)
    assert code == 0
    assert reread["sha256"] == previous["sha256"]
    assert not calls
    assert store.put_keys == before
    assert (
        sha256(store.values[period_prefix + "manifest.json"].body).hexdigest() == bounded["sha256"]
    )
    assert sha256(store.values[_MANIFEST].body).hexdigest() == previous["sha256"]
    assert not [
        key for key in store.values if key.startswith(history_period_prefix(2026) + "chunks/")
    ]
    assert all(
        "DIRECT" not in json.dumps(report) and "test-secret" not in json.dumps(report)
        for report in (previous, bounded)
    )


@pytest.mark.parametrize(
    ("year", "through", "expected_requests"),
    [
        (2025, None, ["/v2/assets"]),
        (2026, date(2026, 11, 27), ["/v2/calendar", "/v2/assets"]),
    ],
)
def test_shard_ceiling_rejects_a_new_scope_before_any_private_write(
    year, through, expected_requests
):
    store = _CreateOnly()
    code, report, requests = _run(store, year=year, through=through, max_shards=1)
    assert code == 1
    assert report["status"] == "budget_exhausted"
    assert report["reason"] == "shard_limit_exceeded"
    assert report["eligible_symbols"] == 2
    assert report["shards_planned"] == 2
    assert not store.put_keys
    assert not store.values
    assert [path for path, _, _ in requests] == expected_requests


def test_shard_ceiling_preserves_an_unfinished_period_and_does_not_block_sealed_readback():
    store = _CreateOnly()
    code, first, _ = _run(store, max_shards=2, bars=(_priced(), (503, b"retry later")))
    assert code == 1
    assert first["shards_verified"] == 1
    prior = {key: row.body for key, row in store.values.items()}
    puts = list(store.put_keys)
    code, report, requests = _run(
        store, started=_LATER, admit_assets=False, admit_calendar=False, max_shards=1
    )
    assert code == 1
    assert report["reason"] == "shard_limit_exceeded"
    assert not requests
    assert store.put_keys == puts
    assert {key: row.body for key, row in store.values.items()} == prior
    code, done, requests = _run(
        store,
        started=_LATER,
        admit_assets=False,
        admit_calendar=False,
        max_shards=2,
        bars=((200, _bars({})),),
    )
    assert code == 0
    assert done["status"] == "saved"
    assert len(requests) == done["shards_saved_this_run"] == 1
    assert all(store.values[key].body == body for key, body in prior.items())
    code, verified, requests = _run(
        store, started=_LATER, admit_assets=False, admit_calendar=False, max_shards=1
    )
    assert code == 0
    assert verified["status"] == "already_saved"
    assert not requests


def test_at_shard_ceiling_the_same_year_has_identical_queries_and_archive_bytes(monkeypatch):
    monkeypatch.setattr(job, "uuid4", lambda: UUID(int=0))
    original = _CreateOnly()
    bounded = _CreateOnly()
    assert _run(bounded, max_shards=2, bars=_good_year()) == _run(original, bars=_good_year())
    assert bounded.put_keys == original.put_keys
    assert bounded.values == original.values


@pytest.mark.parametrize("value", ["0", "10001", "invalid"])
def test_actual_cli_rejects_invalid_shard_ceiling_without_opening_r2(monkeypatch, value):
    monkeypatch.setattr(job, "Boto3R2Store", lambda **_: pytest.fail("invalid ceiling opened R2"))
    with pytest.raises(SystemExit) as invalid:
        job.main(["--year", str(_YEAR), "--max-shards", value])
    assert invalid.value.code == 2


def test_through_has_to_be_a_proved_exchange_session():
    store = _CreateOnly()
    code, report, requests = _run(store, year=2026, through=date(2026, 1, 3))
    assert code == 1
    assert report["status"] == "session_not_closed"
    assert report["expected"] is None
    assert [path for path, _, _ in requests] == ["/v2/calendar"]
    assert not store.put_keys


@pytest.mark.parametrize(
    "started",
    [
        datetime(2026, 11, 27, 17, 59, tzinfo=UTC),  # Before the short session closes.
        datetime(2026, 11, 27, 18, tzinfo=UTC),  # The 13:00 NY close still isn't end of day.
        datetime(2026, 11, 28, 4, 59, 59, tzinfo=UTC),  # UTC advanced; NY is still Friday.
    ],
)
def test_no_immutable_run_until_throughs_ny_day_has_ended(started):
    store = _CreateOnly()
    code, report, requests = _run(store, year=2026, through=date(2026, 11, 27), started=started)
    assert code == 1
    assert report["status"] == "session_not_closed"
    assert report["reason"] == "through_ny_day_not_completed"
    assert report["expected"] is None
    assert not requests
    assert not store.get_keys
    assert not store.head_keys
    assert not store.put_keys


def test_full_year_has_no_second_archive_under_an_explicit_year_end(monkeypatch, capsys):
    store = _CreateOnly()
    with pytest.raises(ValueError, match="omit --through"):
        _run(store, through=date(_YEAR, 12, 31), admit_assets=False, admit_calendar=False)
    assert not store.get_keys
    assert not store.head_keys
    assert not store.put_keys

    monkeypatch.setattr(
        job, "Boto3R2Store", lambda **_: pytest.fail("invalid period must not open R2")
    )
    with pytest.raises(SystemExit) as invalid:
        job.main(["--year", str(_YEAR), "--through", f"{_YEAR}-12-31"])
    assert invalid.value.code == 2
    assert "omit --through" in capsys.readouterr().err


def test_full_history_can_start_at_exact_ny_midnight_after_through():
    through = date(2026, 11, 27)
    store = _CreateOnly()
    code, report, requests = _run(
        store,
        year=2026,
        through=through,
        started=datetime(2026, 11, 28, 5, tzinfo=UTC),
        bars=(_priced(date(2026, 1, 2)), _priced(through)),
    )
    assert code == 0
    assert report["last_session"] == "2026-11-27"
    assert report["priced"] == 2
    assert report["unverified"] == 0
    assert requests[-1][1]["end"] == ["2026-11-27"]


def test_cold_valid_through_checks_calendar_before_choosing_universe_without_duplicate():
    store = _CreateOnly()
    code, _, requests = _run(
        store,
        year=2026,
        through=date(2026, 1, 5),
        bars=(_priced(date(2026, 1, 2)),),
    )
    assert code == 0
    assert [path for path, _, _ in requests] == ["/v2/calendar", "/v2/assets", "/v2/stocks/bars"]
    assert (
        store.put_keys[0] == history_period_prefix(2026, through=date(2026, 1, 5)) + "roster.json"
    )


@pytest.mark.parametrize("status", [401, 403, 429])
def test_rejection_on_later_provider_page_stops_without_retry_or_half_shard(status):
    store = _CreateOnly()
    code, report, requests = _run(
        store,
        bars=((200, _bars({}, "next")), (status, b"untrusted provider failure")),
    )
    assert code == 1
    assert report["status"] == "capture_incomplete"
    assert report["http_status"] == status
    assert report["unverified"] == report["expected"] == 24
    assert report["missing"] == report["priced"] == report["shards_verified"] == 0
    assert len([path for path, _, _ in requests if path == "/v2/stocks/bars"]) == 2
    assert _FIRST not in store.values
    assert _MANIFEST not in store.values


def test_budget_stops_new_shards_without_marking_them_absent(monkeypatch):
    store = _CreateOnly()
    monkeypatch.setattr(job, "_RUN_BUDGET_SECONDS", 23.5)
    code, report, requests = _run(store, bars=((200, _bars({})),))
    assert code == 1
    assert report["status"] == "budget_exhausted"
    assert report["source_requests"] == len(requests) == 14
    assert report["missing"] == report["unverified"] == 12
    assert store.put_keys[-2:] == [_FIRST, _CHECKPOINT]
    assert _MANIFEST not in store.values
    store.get_keys.clear()
    code, resumed, _ = _run(
        store,
        started=_LATER,
        admit_assets=False,
        admit_calendar=False,
        bars=(_priced(date(2025, 7, 2)),),
    )
    assert code == 0
    assert resumed["shards_verified_by_head"] == 1
    assert _FIRST not in store.get_keys


def test_whole_empty_calendar_month_is_not_valid_annual_scope():
    store = _CreateOnly()
    code, report, requests = _run(store, skip_month=5)
    assert code == 1
    assert report["status"] == "calendar_unavailable"
    assert report["reason"] == "empty_month"
    assert all(path != "/v2/stocks/bars" for path, _, _ in requests)
    assert store.put_keys == [_ROSTER]


@pytest.mark.parametrize("zero", [False, True])
def test_period_without_any_priced_observation_stays_negative_after_resume(zero):
    store = _CreateOnly()
    groups = {"DIRECT": [_bar(date(2025, 1, 2), volume=0)]} if zero else {}
    code, report, _ = _run(store, bars=((200, _bars(groups)), (200, _bars({}))))
    assert code == 1
    assert report["status"] == "no_priced_observations"
    assert report["unverified"] == report["priced"] == 0
    assert report["zero_volume"] == int(zero)
    assert report["missing"] == 24 - int(zero)
    assert report["shards_verified"] == 2
    assert _MANIFEST not in store.values
    assert store.put_keys[-1] == _CHECKPOINT
    store.get_keys.clear()
    put_count = len(store.put_keys)
    code, again, requests = _run(store, started=_LATER, admit_assets=False, admit_calendar=False)
    assert code == 1
    assert again["status"] == "no_priced_observations"
    assert again["shards_verified_by_head"] == 2
    assert again["missing"] == report["missing"]
    assert again["zero_volume"] == report["zero_volume"]
    assert not requests
    assert not {_FIRST, _SECOND} & set(store.get_keys)
    assert len(store.put_keys) == put_count


@pytest.mark.parametrize("changed", ["etag", "size", "sha256"])
def test_in_progress_shard_with_changed_header_is_not_used_for_resume(changed):
    store = _CreateOnly()
    initial, _, _ = _run(store, bars=(_priced(), (503, b"retry later")))
    assert initial == 1
    item = store.values[_FIRST]
    if changed == "etag":
        item.etag = "different-version"
    elif changed == "size":
        item.body += b" "
    else:
        item.metadata["sha256"] = "0" * 64
    store.get_keys.clear()
    store.head_keys.clear()
    put_count = len(store.put_keys)
    code, report, requests = _run(store, started=_LATER, admit_assets=False, admit_calendar=False)
    assert code == 1
    assert report["status"] == "failed"
    assert report["shards_verified"] == report["shards_verified_by_head"] == 0
    assert store.head_keys == [_FIRST]
    assert not {_FIRST, _SECOND} & set(store.get_keys)
    assert not requests
    assert len(store.put_keys) == put_count


def test_periodic_checkpoint_is_written_before_requesting_the_next_shard(monkeypatch):
    monkeypatch.setattr(job, "_CHECKPOINT_SHARDS", 1)
    store = _CreateOnly()
    code, report, _ = _run(store, bars=_good_year())
    assert code == 0
    assert report["shards_verified"] == 2
    assert store.put_keys[2:] == [
        _FIRST,
        _CHECKPOINT,
        _SECOND,
        history_period_prefix(_YEAR) + "checkpoints/0001.json",
        _MANIFEST,
    ]


@pytest.mark.parametrize(
    ("key", "fault", "stage", "http_status", "verified", "calls"),
    [
        (_CHECKPOINT, "probe", "checkpoint_probe", None, 0, ["get"]),
        (_CHECKPOINT, "create", "checkpoint_create", None, 1, ["get", "put", "get"]),
        (_CHECKPOINT, "readback", "checkpoint_readback", 500, 1, ["get", "put", "get"]),
        (_CHECKPOINT, "reconcile", "checkpoint_reconcile", None, 1, ["get", "put", "get"]),
        (_SECOND, "probe", "shard_probe", None, 1, ["get"]),
        (_FIRST, "create", "shard_create", 500, 0, ["get", "put", "get"]),
        (_FIRST, "readback", "shard_readback", None, 0, ["get", "put", "get"]),
        (_FIRST, "reconcile", "shard_reconcile", 500, 0, ["get", "put", "get"]),
        (_MANIFEST, "create", "manifest_create", None, 2, ["get", "put", "get"]),
        (_MANIFEST, "readback", "manifest_readback", None, 2, ["get", "put", "get"]),
        (_MANIFEST, "reconcile", "manifest_reconcile", None, 2, ["get", "put", "get"]),
    ],
)
def test_archive_reports_the_failing_request_without_retry_or_private_details(
    monkeypatch, key, fault, stage, http_status, verified, calls
):
    monkeypatch.setattr(job, "_CHECKPOINT_SHARDS", 1)
    seen = []

    class Fault(_CreateOnly):
        def put_file(self, candidate, path, **kwargs):
            if candidate == key:
                seen.append("put")
                if fault in {"create", "reconcile"}:
                    # When reconciliation itself fails, its status must not inherit this one.
                    raise R2Error(
                        "private PUT", http_status=502 if fault == "reconcile" else http_status
                    )
            return super().put_file(candidate, path, **kwargs)

        def get_checked_object(self, candidate, *, max_bytes):
            if candidate == key:
                seen.append("get")
                if fault == "probe" or (fault in {"readback", "reconcile"} and "put" in seen):
                    raise R2Error("private GET", http_status=http_status)
            return super().get_checked_object(candidate, max_bytes=max_bytes)

    bars = () if key == _CHECKPOINT and fault == "probe" else (_priced(),)
    store = Fault()
    code, report, _ = _run(store, bars=_good_year() if key == _MANIFEST else bars)
    assert code == 1
    assert (report["status"], report["error_type"], report["storage_stage"]) == (
        "failed",
        "R2Error",
        stage,
    )
    assert report["shards_verified"] == verified
    assert report.get("http_status") == http_status
    assert ("http_status" in report) == (http_status is not None)
    assert report.get("storage_failure_kind") == ("unclassified" if http_status is None else None)
    assert "private" not in json.dumps(report)
    assert seen == calls


def test_checkpoint_readback_failure_does_not_replace_the_provider_failure():
    class CheckpointFault(_CreateOnly):
        def get_checked_object(self, key, *, max_bytes):
            if key == _CHECKPOINT and key in self.values:
                raise R2Error("private checkpoint response", http_status=500)
            return super().get_checked_object(key, max_bytes=max_bytes)

    store = CheckpointFault()
    code, report, _ = _run(store, bars=(_priced(), (503, b"private bars response")))
    assert code == 1
    assert (report["status"], report["reason"], report["http_status"]) == (
        "capture_incomplete",
        "http_status",
        503,
    )
    assert report["checkpoint_error_type"] == "R2Error"
    assert report["checkpoint_storage_stage"] == "checkpoint_readback"
    assert report["checkpoint_http_status"] == 500
    assert "storage_stage" not in report
    assert report["shards_verified"] == 1
    assert store.put_keys.count(_CHECKPOINT) == 1
    assert _MANIFEST not in store.values


@pytest.mark.parametrize(
    ("checkpoint_status", "error_type"),
    [(401, "R2Error"), (403, "R2OperationStopped"), (429, "R2OperationStopped"), (500, "R2Error")],
)
def test_budget_stop_keeps_checkpoint_http_status_separate(
    monkeypatch, checkpoint_status, error_type
):
    adapter = make_store(R2_STOP_ON_REJECTION="1")

    class CheckpointReadback(_CreateOnly):
        def get_checked_object(self, key, *, max_bytes):
            if key == _CHECKPOINT and key in self.values:
                return adapter.get_checked_object(key, max_bytes=max_bytes, single_attempt=True)
            return super().get_checked_object(key, max_bytes=max_bytes)

    store = CheckpointReadback()
    monkeypatch.setattr(job, "_RUN_BUDGET_SECONDS", 23.5)
    with closing(adapter), Stubber(adapter._client(single_attempt=True)) as stub:
        stub.add_client_error(
            "get_object",
            service_error_code=str(checkpoint_status),
            service_message="private storage response",
            http_status_code=checkpoint_status,
            expected_params={"Bucket": adapter.bucket, "Key": _CHECKPOINT},
        )
        code, report, requests = _run(store, bars=(_priced(),))
        stub.assert_no_pending_responses()

    assert (code, report["status"]) == (1, "budget_exhausted")
    assert report["checkpoint_error_type"] == error_type
    assert report["checkpoint_storage_stage"] == "checkpoint_readback"
    assert report["checkpoint_http_status"] == checkpoint_status
    assert "checkpoint_failure_kind" not in report
    assert "http_status" not in report
    assert "private storage response" not in json.dumps(report)
    assert report["shards_verified"] == 1
    assert len(requests) == 14
    assert store.put_keys[-2:] == [_FIRST, _CHECKPOINT]
    assert store.put_keys.count(_CHECKPOINT) == 1
    assert _MANIFEST not in store.values


@pytest.mark.parametrize(
    ("cause", "kind"),
    [
        (ReadTimeoutError(endpoint_url="https://private.invalid"), "transport_uncertain"),
        (ClientError({"Error": {"Code": "PrivateCode"}}, "GetObject"), "unclassified"),
        (NoCredentialsError(), "unclassified"),
    ],
)
@pytest.mark.parametrize("tail", [False, True], ids=["periodic", "after-provider-stop"])
def test_statusless_checkpoint_get_retries_only_transport_once_and_preserves_failure(
    monkeypatch, cause, kind, tail
):
    adapter = make_store(R2_STOP_ON_REJECTION="1")
    gets = []

    def failed_get(**request):
        gets.append(request)
        raise cause

    class CheckpointReadback(_CreateOnly):
        def get_checked_object(self, key, *, max_bytes):
            if key == _CHECKPOINT and key in self.values:
                return adapter.get_checked_object(key, max_bytes=max_bytes)
            return super().get_checked_object(key, max_bytes=max_bytes)

    if not tail:
        monkeypatch.setattr(job, "_CHECKPOINT_SHARDS", 1)
    store = CheckpointReadback()
    with closing(adapter):
        monkeypatch.setattr(adapter._client(), "get_object", failed_get)
        bars = (_priced(), (503, b"private")) if tail else (_priced(),)
        code, report, _ = _run(store, bars=bars)

    assert code == 1
    assert report["status"] == ("capture_incomplete" if tail else "failed")
    assert report["checkpoint_error_type" if tail else "error_type"] == "R2Error"
    assert report["checkpoint_storage_stage" if tail else "storage_stage"] == "checkpoint_readback"
    assert report["checkpoint_failure_kind" if tail else "storage_failure_kind"] == kind
    assert ("storage_failure_kind" if tail else "checkpoint_failure_kind") not in report
    assert report.get("http_status") == (503 if tail else None)
    assert "checkpoint_http_status" not in report
    assert "private" not in json.dumps(report).lower()
    assert gets == [{"Bucket": adapter.bucket, "Key": _CHECKPOINT}] * (
        2 if kind == "transport_uncertain" else 1
    )
    assert store.put_keys[-2:] == [_FIRST, _CHECKPOINT]
    assert _MANIFEST not in store.values


@pytest.mark.parametrize(
    "recovery",
    ["match", "missing", "different", "bad_digest", "missing_etag", "rejected", "throttled"],
)
def test_post_create_checkpoint_transport_recovery_is_one_checked_get(monkeypatch, recovery):
    monkeypatch.setattr(job, "_CHECKPOINT_SHARDS", 1)
    memory = _CreateOnly()
    adapter = make_store(R2_STOP_ON_REJECTION="1")
    checked_get = adapter.get_checked_object
    reads = []

    def client(*, single_attempt=False):
        def get_object(**request):
            reads.append((single_attempt, request))
            if not single_attempt:
                raise ReadTimeoutError(endpoint_url="https://private.invalid")
            errors = {
                "missing": ("NoSuchKey", 404),
                "rejected": ("AccessDenied", 403),
                "throttled": ("SlowDown", 429),
            }
            if recovery in errors:
                code, status = errors[recovery]
                raise ClientError(
                    {"Error": {"Code": code}, "ResponseMetadata": {"HTTPStatusCode": status}},
                    "GetObject",
                )
            stored = memory.values[_CHECKPOINT]
            body = b'{"other_checkpoint":true}' if recovery == "different" else stored.body
            response = {
                "Body": BytesIO(body),
                "ContentLength": len(body),
                "Metadata": {
                    "sha256": "0" * 64 if recovery == "bad_digest" else sha256(body).hexdigest(),
                },
                "ETag": f'"{stored.etag}"',
            }
            if recovery == "missing_etag":
                del response["ETag"]
            return response

        return SimpleNamespace(get_object=get_object)

    def put_file(key, path, *, single_attempt=False, **kwargs):
        if key == _CHECKPOINT:
            assert single_attempt
        return memory.put_file(key, path, **kwargs)

    def get_checked_object(key, *, max_bytes, single_attempt=False):
        if key == _CHECKPOINT and key in memory.values:
            return checked_get(key, max_bytes=max_bytes, single_attempt=single_attempt)
        return memory.get_checked_object(key, max_bytes=max_bytes)

    with closing(adapter):
        monkeypatch.setattr(adapter, "_client", client)
        monkeypatch.setattr(adapter, "put_file", put_file)
        monkeypatch.setattr(adapter, "get_checked_object", get_checked_object)
        monkeypatch.setattr(adapter, "head", memory.head)
        bars = _good_year() if recovery == "match" else (_priced(),)
        code, report, _ = _run(adapter, bars=bars)

    request = {"Bucket": adapter.bucket, "Key": _CHECKPOINT}
    assert reads == [(False, request), (True, request)]
    assert memory.put_keys.count(_CHECKPOINT) == 1
    if recovery == "match":
        assert code == 0
        assert report["status"] == "saved"
        assert report["shards_verified"] == 2
        assert _MANIFEST in memory.values
    else:
        assert code == 1
        assert report["status"] == "failed"
        assert report["shards_verified"] == 1
        assert _SECOND not in memory.values
        assert _MANIFEST not in memory.values
        if recovery in {"rejected", "throttled"}:
            assert report["error_type"] == "R2OperationStopped"
            assert report["storage_stage"] == "checkpoint_readback"
            assert report["http_status"] == (403 if recovery == "rejected" else 429)
            assert "checkpoint_http_status" not in report


@pytest.mark.parametrize(
    ("key", "fault", "stage"),
    [
        (_CHECKPOINT, "probe", "checkpoint_probe"),
        (_CHECKPOINT, "reconcile", "checkpoint_reconcile"),
        (_MANIFEST, "readback", "manifest_readback"),
    ],
)
def test_transport_uncertainty_does_not_add_a_read_at_other_stages(monkeypatch, key, fault, stage):
    monkeypatch.setattr(job, "_CHECKPOINT_SHARDS", 1)
    operations = []

    class Fault(_CreateOnly):
        def put_file(self, candidate, path, **kwargs):
            if candidate == key:
                operations.append("put")
                if fault == "reconcile":
                    raise R2Error("uncertain put") from ReadTimeoutError(
                        endpoint_url="https://r2.invalid"
                    )
            return super().put_file(candidate, path, **kwargs)

        def get_checked_object(self, candidate, *, max_bytes):
            if candidate == key:
                operations.append("get")
                if fault == "probe" or "put" in operations:
                    raise R2Error("uncertain get") from ReadTimeoutError(
                        endpoint_url="https://r2.invalid"
                    )
            return super().get_checked_object(candidate, max_bytes=max_bytes)

    bars = () if fault == "probe" else _good_year() if key == _MANIFEST else (_priced(),)
    code, report, _ = _run(Fault(), bars=bars)
    assert code == 1
    assert report["status"] == "failed"
    assert report["storage_stage"] == stage
    assert report["storage_failure_kind"] == "transport_uncertain"
    assert operations == (["get"] if fault == "probe" else ["get", "put", "get"])


def test_existing_campaign_checkpoint_resumes_its_own_saved_query_without_refresh():
    store = _CreateOnly()
    code, _, _ = _run(store, bars=(_priced(), (503, b"retry later")))
    assert code == 1
    # Only an existing unfinished capture needs the original request to finish its shard.
    store.values[US_HISTORY_PREFIX + "roster.json"] = store.values.pop(_ROSTER)
    code, summary, requests = _run(
        store, started=_LATER, admit_assets=False, admit_calendar=False, bars=((200, _bars({})),)
    )
    assert code == 0
    assert summary["shards_saved_this_run"] == 1
    assert [path for path, _, _ in requests] == ["/v2/stocks/bars"]
    assert _ROSTER not in store.values


def test_checkpoint_cannot_rebind_when_roster_is_missing():
    store = _CreateOnly()
    code, _, _ = _run(store, bars=(_priced(), (503, b"retry later")))
    assert code == 1
    assert _CHECKPOINT in store.values
    del store.values[_ROSTER]
    code, failed, requests = _run(store, started=_LATER, admit_assets=False, admit_calendar=False)
    assert code == 1
    assert failed["status"] == "failed"
    assert not requests
    assert _ROSTER not in store.values


def test_completed_acquisition_reads_its_seal_not_old_rosters_or_shards():
    store = _CreateOnly()
    success, saved, _ = _run(store, bars=_good_year())
    assert success == 0
    store.values = {_MANIFEST: store.values[_MANIFEST]}
    store.get_keys.clear()
    store.head_keys.clear()
    store.put_keys.clear()
    code, summary, calls = _run(store, started=_LATER, admit_assets=False, admit_calendar=False)
    assert code == 0
    assert summary["status"] == "already_saved"
    assert summary["sha256"] == saved["sha256"]
    assert store.get_keys == [_MANIFEST]
    assert not store.head_keys
    assert not store.put_keys
    assert not calls


def test_lost_manifest_write_response_reconciles_once():
    class Lost(_CreateOnly):
        def put_file(self, key, path, **kwargs):
            result = super().put_file(key, path, **kwargs)
            if key == _MANIFEST:
                raise R2Error("attempt accepted; response was lost")
            return result

    store = Lost()
    code, report, _ = _run(store, bars=_good_year())
    assert code == 0
    assert report["status"] == "saved"
    assert store.put_keys.count(_MANIFEST) == 1
    assert sha256(store.values[_MANIFEST].body).hexdigest() == report["sha256"]
    assert "storage_stage" not in report


def test_actual_cli_reads_completed_period_without_provider_credentials(monkeypatch, capsys):
    store = _CreateOnly()
    code, original, _ = _run(
        store, year=2026, through=date(2026, 1, 5), bars=(_priced(date(2026, 1, 2)),)
    )
    assert code == 0
    monkeypatch.setattr(job, "Boto3R2Store", lambda **kw: store)
    monkeypatch.setattr(job, "_now", lambda: _LATER)
    monkeypatch.setattr(
        job,
        "HTTPTransport",
        lambda **kw: MockTransport(lambda _: pytest.fail("sealed readback cannot use a provider")),
    )
    monkeypatch.delenv("APCA_API_KEY_ID", raising=False)
    monkeypatch.delenv("APCA_API_SECRET_KEY", raising=False)
    assert job.main(["--year", "2026", "--through", "2026-01-05"]) == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["status"] == "already_saved"
    assert summary["sha256"] == original["sha256"]
    assert summary["source_requests"] == 0
    assert summary["through"] == "2026-01-05"
    with pytest.raises(SystemExit) as wrong:
        job.main(["--year", "2026", "--through", "20260105"])
    assert wrong.value.code == 2
