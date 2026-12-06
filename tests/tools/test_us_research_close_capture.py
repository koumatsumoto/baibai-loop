"""The manual capture returns only private originals accepted by the real Research reader."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
from uuid import UUID
from zoneinfo import ZoneInfo

import pytest
from httpx2 import ByteStream, MockTransport, Response
from tests.helpers.r2_store import CheckedMemoryR2Store, VerifiedMemoryR2Store
from tests.helpers.us_research_admission import observe_alpaca_us
from tools.experiments import us_research_close_capture as job
from tools.experiments.us_research_report import _calendar_proof, _daily_close_proof

from baibai_engine.data_collection.providers.alpaca import BARS_URL, DailyBarsQuery
from baibai_engine.data_collection.providers.alpaca_calendar import CALENDAR_URL
from baibai_engine.investment_judgment.us_proposal import sip_daily_close_fields
from baibai_engine.machine_analysis.observations.stocks.listing_master_file import (
    encode_current_listing_master,
)
from baibai_engine.primitives.json import canonical_json
from baibai_engine.storage.objects.r2 import LakePublishError
from baibai_jobs.integration.listing_master_current import LISTING_MASTER_CURRENT_KEY

_DAY = date(2026, 11, 30)
_NOW = datetime(2026, 12, 1, 5, 16, tzinfo=UTC)
_CLOSE = datetime(2026, 11, 30, 21, tzinfo=UTC)
_KEY = job.proof_key("123456789", "1")
_PRIVATE_BYTES = "test-only-cookie"
_CALENDAR = (
    b'[ {"date":"2026-11-27","open":"09:30","close":"13:00"},\r\n'
    b'  {"date":"2026-11-30","open":"09:30","close":"16:00"},\r\n'
    b'  {"date":"2026-12-01","open":"09:30","close":"16:00"} ]'
)
_CALENDAR_AT_CLOSE = _CALENDAR.replace(
    b',\r\n  {"date":"2026-12-01","open":"09:30","close":"16:00"}', b""
)
_PRICE = (
    b'{ "bars": {"TEST":[{"t":"2026-11-30T05:00:00Z","o":12.50,"h":13,'
    b'"l":12,"c":12.7890,"v":150}]},\r\n "next_page_token":null }'
)


class _Store(CheckedMemoryR2Store, VerifiedMemoryR2Store):
    def get_verified_object(self, key, *, sha256, max_bytes, single_attempt):
        assert single_attempt is True
        assert max_bytes == (512 * 1024 if key == _KEY else 1024)
        return super().get_verified_object(key, sha256=sha256, max_bytes=max_bytes)

    def head(self, key, *, single_attempt=False):
        if key == LISTING_MASTER_CURRENT_KEY:
            assert single_attempt is True
        return super().head(key)

    def put_file(self, key, path, **options):
        assert key == _KEY
        assert options["if_none_match"] is True
        assert options["if_match"] is None
        assert path.stat().st_mode & 0o777 == 0o600
        return super().put_file(key, path, **options)


@pytest.fixture
def fixture(monkeypatch, tmp_path):
    store = _Store()
    current = observe_alpaca_us(((("XNYS", "TEST"), 1),), at=datetime(2026, 11, 27, 16, tzinfo=UTC))
    assert current.slice.rows[0].instrument_id is not None
    instrument = current.slice.rows[0].instrument_id
    asset_id = instrument.removeprefix("us:alpaca:")
    assert UUID(asset_id)  # Use the exact synthetic provider-native identity from the roster.
    listing = encode_current_listing_master({"US": current})
    store.store_object(LISTING_MASTER_CURRENT_KEY, listing)
    event_path = tmp_path / "event.json"
    env = {
        "GITHUB_EVENT_NAME": "workflow_dispatch",
        "GITHUB_REPOSITORY": "koumatsumoto/baibai-loop",
        "GITHUB_REF": "refs/heads/main",
        "GITHUB_EVENT_PATH": str(event_path),
        "GITHUB_RUN_ID": "123456789",
        "GITHUB_RUN_ATTEMPT": "1",
        "APCA_API_KEY_ID": "test-key",
        "APCA_API_SECRET_KEY": "test-secret",
    }
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("BAIBAI_ACQUISITION_DEADLINE", raising=False)
    monkeypatch.setattr(job, "_now", lambda: _NOW)
    connections = []

    def open_store(**kwargs):
        assert kwargs == {
            "bucket": "baibai-stores",
            "verify_put_with_head": False,
            "socket_timeout_seconds": 10,
        }
        connections.append("r2")
        return store

    monkeypatch.setattr(job, "Boto3R2Store", open_store)
    requests = []

    def write_request(**overrides):
        body = canonical_json(
            {
                "nonce": "12345678-abcd-4123-8abc-1234567890ab",
                "ticker": "TEST",
                "venue": "XNYS",
                "asset_id": asset_id,
                "expected_date": _DAY.isoformat(),
                "listing_master_sha256": sha256(listing).hexdigest(),
                **overrides,
            }
        ).encode()
        digest = sha256(body).hexdigest()
        store.store_object(job.request_key(digest), body)
        event_path.write_text(
            json.dumps({"inputs": {"feed": "sip-close-proof", "research_request": digest}})
        )
        return digest

    def setup_transport(
        *,
        calendar=_CALENDAR,
        bars=_PRICE,
        calendar_status=200,
        bars_status=200,
        calendar_replies: list[int] | None = None,
        bar_replies: list[int] | None = None,
        retry_after: str = "0",
    ):
        calendar_sequence = iter(calendar_replies) if calendar_replies is not None else None
        sequence = iter(bar_replies) if bar_replies is not None else None

        def reply(request):
            requests.append(str(request.url))
            assert request.method == "GET"
            assert request.headers["APCA-API-KEY-ID"] == "test-key"
            assert request.headers["APCA-API-SECRET-KEY"] == "test-secret"
            assert request.headers["Accept-Encoding"] == "identity"
            is_calendar = str(request.url).startswith(CALENDAR_URL + "?")
            assert is_calendar or str(request.url).startswith(BARS_URL + "?")
            body, status = (calendar, calendar_status) if is_calendar else (bars, bars_status)
            if is_calendar and calendar_sequence is not None:
                status = next(calendar_sequence)
            if not is_calendar and sequence is not None:
                status = next(sequence)
            return Response(
                status,
                headers={
                    "Content-Type": "application/json",
                    "Content-Length": str(len(body)),
                    "Set-Cookie": _PRIVATE_BYTES,
                    **({"Retry-After": retry_after} if status == 429 else {}),
                },
                stream=ByteStream(body),
                request=request,
            )

        def transport(*, trust_env, retries):
            assert not trust_env
            assert retries == 0
            connections.append("alpaca")
            return MockTransport(reply)

        monkeypatch.setattr(job, "HTTPTransport", transport)

    digest = write_request()
    setup_transport()
    return SimpleNamespace(
        store=store,
        requests=requests,
        connections=connections,
        stage_request=write_request,
        transport=setup_transport,
        digest=digest,
        listing=listing,
        current=current,
        instrument=instrument,
    )


@pytest.mark.parametrize(
    ("observed_at", "wire_end"),
    [
        pytest.param(_NOW, None, id="whole-New-York-date-ready"),
        pytest.param(_CLOSE + timedelta(minutes=16), _CLOSE, id="first-available-after-close"),
        pytest.param(
            _NOW - timedelta(seconds=1),
            datetime(2026, 12, 1, 4, 59, 59, tzinfo=UTC),
            id="NY-date-end-before-whole-day-ready",
        ),
    ],
)
def test_private_capture_preserves_exact_source_and_reads_through_the_research_contract(
    fixture, tmp_path, capsys, monkeypatch, observed_at, wire_end
):
    monkeypatch.setattr(job, "_now", lambda: observed_at)
    ny_day = observed_at.astimezone(ZoneInfo("America/New_York")).date()
    calendar_body = _CALENDAR_AT_CLOSE if ny_day == _DAY else _CALENDAR
    fixture.transport(calendar=calendar_body)
    assert job.main() == 0
    assert capsys.readouterr() == ("", "")
    assert fixture.store.get_keys == [
        job.request_key(fixture.digest),
        LISTING_MASTER_CURRENT_KEY,
        _KEY,
    ]
    assert fixture.store.put_keys == [_KEY]
    assert fixture.store.head_keys == [LISTING_MASTER_CURRENT_KEY, _KEY]
    assert not fixture.store.delete_keys
    assert fixture.store.values[LISTING_MASTER_CURRENT_KEY].body == fixture.listing
    assert len(fixture.requests) == 2
    assert parse_qs(urlsplit(fixture.requests[0]).query) == {
        "start": ["2026-11-23"],
        "end": [ny_day.isoformat()],
        "date_type": ["TRADING"],
    }
    assert (
        fixture.requests[1]
        == DailyBarsQuery(("TEST",), _DAY, _DAY, "-", "raw", feed="sip", end_at=wire_end).url()
    )
    payload = fixture.store.values[_KEY].body
    proof = json.loads(payload)
    assert proof["request_sha256"] == fixture.digest
    assert proof["listing_master_sha256"] == sha256(fixture.listing).hexdigest()
    assert proof["instrument_id"] == fixture.instrument
    assert proof["expected_date"] == _DAY.isoformat()
    assert proof["ticker"] == "TEST"
    assert proof["venue"] == "XNYS"
    assert _PRIVATE_BYTES.encode() not in payload
    assert b"test-secret" not in payload
    assert set(proof["members"]) == {"calendar.json", "capture.json", "page-01.json"}
    for name, member in proof["members"].items():
        (tmp_path / name).write_bytes(member.encode())
    assert (tmp_path / "page-01.json").read_bytes() == _PRICE
    assert json.loads((tmp_path / "calendar.json").read_bytes())["body"].encode() == calendar_body
    verified_calendar = _calendar_proof(tmp_path / "calendar.json")
    session = verified_calendar.session(_DAY)
    assert session is not None
    assert session.close_at.astimezone(UTC) == _CLOSE
    manifest = tmp_path / "capture.json"
    spec = json.loads(manifest.read_bytes())
    assert spec["start"] == spec["end"] == _DAY.isoformat()
    assert ("end_at" in spec) == (wire_end is not None)
    if wire_end is not None:
        assert spec["end_at"] == wire_end.isoformat()
    draft = SimpleNamespace(
        expected_session_et=_DAY, session_close_at=session.close_at, cutoff_at=observed_at
    )
    capture, _ = _daily_close_proof(draft, manifest)
    assert capture.query.end_at == wire_end
    observed = sip_daily_close_fields(
        capture,
        ticker="TEST",
        session_et=_DAY,
        session_close_at=session.close_at,
        cutoff_at=observed_at,
    )
    assert observed["price_usd"] == "12.7890"
    assert observed["native_response_sha256"] == sha256(_PRICE).hexdigest()

    if wire_end is not None:
        # Offset spelling may change; the original canonical request and source do not.
        spec["end_at"] = wire_end.astimezone(ZoneInfo("America/New_York")).isoformat()
        manifest.write_bytes(canonical_json(spec).encode())
        assert _daily_close_proof(draft, manifest)[0] == capture

        draft.cutoff_at = observed_at - timedelta(microseconds=1)
        with pytest.raises(ValueError, match="not a complete raw SIP capture"):
            _daily_close_proof(draft, manifest)
        draft.cutoff_at = observed_at

        spec["end_at"] = wire_end.replace(tzinfo=None).isoformat()
        manifest.write_bytes(canonical_json(spec).encode())
        with pytest.raises(ValueError, match="exact transfer time"):
            _daily_close_proof(draft, manifest)

        spec["end_at"] = wire_end.isoformat()
        spec["pages"][0]["received_at"] = (observed_at - timedelta(seconds=1)).isoformat()
        manifest.write_bytes(canonical_json(spec).encode())
        with pytest.raises(ValueError, match="fixed session and receipt window"):
            _daily_close_proof(draft, manifest)


@pytest.mark.parametrize(
    ("fault", "status", "requests"),
    [
        ("untrusted_ref", 2, 0),
        ("invalid_digest", 2, 0),
        ("different_asset", 2, 0),
        ("changed_listing_pin", 2, 0),
        ("calendar_403", 4, 1),
        ("closed_calendar_day", 2, 1),
        ("new_later_session", 2, 1),
        ("not_settled", 3, 1),
        ("crosses_next_close", 2, 2),
        ("empty_after_next_close", 2, 2),
        ("empty_changed_listing", 2, 2),
        ("bars_403", 4, 2),
        ("page_not_terminal", 5, 2),
        ("empty", 7, 2),
        ("zero_volume", 9, 2),
        ("zero_volume_wrong_day", 2, 2),
        ("zero_volume_invalid_ohlc", 2, 2),
        ("zero_volume_changed_listing", 2, 2),
        ("unmapped_symbol", 5, 2),
    ],
)
def test_no_private_write_without_one_valid_current_source_observation(
    fixture, monkeypatch, tmp_path, capsys, fault, status, requests
):
    if fault == "untrusted_ref":
        monkeypatch.setenv("GITHUB_REF", "refs/heads/topic")
    elif fault == "invalid_digest":
        (tmp_path / "event.json").write_text(
            json.dumps({"inputs": {"feed": "sip-close-proof", "research_request": "not-a-digest"}})
        )
    elif fault == "different_asset":
        fixture.stage_request(asset_id="12345678-1234-1234-1234-1234567890ab")
    elif fault == "changed_listing_pin":
        fixture.stage_request(listing_master_sha256="a" * 64)
    elif fault == "calendar_403":
        fixture.transport(calendar_status=403)
    elif fault == "closed_calendar_day":
        fixture.stage_request(expected_date="2026-11-29")
    elif fault == "new_later_session":
        fixture.stage_request(expected_date="2026-11-27")
    elif fault == "not_settled":
        monkeypatch.setattr(job, "_now", lambda: _CLOSE + timedelta(minutes=15, seconds=59))
        fixture.transport(calendar=_CALENDAR_AT_CLOSE)
    elif fault in {"crosses_next_close", "empty_after_next_close"}:
        clocks = iter(
            [
                datetime(2026, 12, 1, 20, 59, 55, tzinfo=UTC),  # Starts before the next close.
                datetime(2026, 12, 1, 20, 59, 56, tzinfo=UTC),
                datetime(2026, 12, 1, 20, 59, 58, tzinfo=UTC),
                datetime(2026, 12, 1, 21, 0, 1, tzinfo=UTC),  # Bar is received after it.
                datetime(2026, 12, 1, 21, 0, 2, tzinfo=UTC),
            ]
        )
        monkeypatch.setattr(job, "_now", lambda: next(clocks))
        if fault == "empty_after_next_close":
            fixture.transport(bars=b'{"bars":{},"next_page_token":null}')
    elif fault == "empty_changed_listing":
        fixture.transport(bars=b'{"bars":{},"next_page_token":null}')
        monkeypatch.setattr(fixture.store, "head", lambda *args, **kwargs: None)
    elif fault == "bars_403":
        fixture.transport(bars_status=403)
    elif fault == "page_not_terminal":
        fixture.transport(bars=_PRICE.replace(b"null", b'"opaque"'))
    elif fault == "empty":
        fixture.transport(bars=b'{"bars":{},"next_page_token":null}')
    elif fault.startswith("zero_volume"):
        bars = _PRICE.replace(b'"v":150', b'"v":0')
        if fault == "zero_volume_wrong_day":
            bars = bars.replace(b"2026-11-30", b"2026-11-27")
        elif fault == "zero_volume_invalid_ohlc":
            bars = bars.replace(b'"l":12', b'"l":0')
        elif fault == "zero_volume_changed_listing":
            monkeypatch.setattr(fixture.store, "head", lambda *args, **kwargs: None)
        fixture.transport(bars=bars)
    elif fault == "unmapped_symbol":
        fixture.transport(bars=_PRICE.replace(b'"TEST"', b'"OTHER"'))
    assert job.main() == status
    assert len(fixture.requests) == requests
    assert not fixture.store.put_keys
    assert not fixture.store.delete_keys
    assert capsys.readouterr() == ("", "")
    if fault in {"untrusted_ref", "invalid_digest"}:
        assert not fixture.connections


def test_private_capture_uses_current_target_first_observed_after_close(fixture):
    newer = datetime(2026, 11, 30, 21, 1, tzinfo=UTC)
    current = fixture.current
    late = replace(current.slice.rows[0], identity_since=_DAY, identity_observed_at=newer)
    current = replace(
        current, received_at=newer, slice=replace(current.slice, rows=(late,), session=_DAY)
    )
    changed = encode_current_listing_master({"US": current})
    fixture.store.store_object(LISTING_MASTER_CURRENT_KEY, changed)
    fixture.stage_request(listing_master_sha256=sha256(changed).hexdigest())
    assert job.main() == 0
    assert len(fixture.requests) == 2
    assert fixture.store.put_keys == [_KEY]
    proof = json.loads(fixture.store.values[_KEY].body)
    assert (proof["ticker"], proof["expected_date"], proof["instrument_id"]) == (
        "TEST",
        _DAY.isoformat(),
        fixture.instrument,
    )


def test_existing_or_mismatched_private_object_cannot_be_replaced_or_reported_saved(
    fixture, monkeypatch
):
    fixture.store.store_object(_KEY, b"previous receipt")
    assert job.main() == 6
    assert fixture.store.values[_KEY].body == b"previous receipt"
    assert _KEY not in fixture.store.get_keys
    assert not fixture.store.delete_keys
    # Reject a different readback after the one permitted create attempts.
    fixture.store.values.pop(_KEY)
    get = fixture.store.get_verified_object

    def corrupt(key, **kwargs):
        if key == _KEY:
            raise LakePublishError("private readback mismatch")
        return get(key, **kwargs)

    monkeypatch.setattr(fixture.store, "get_verified_object", corrupt)
    assert job.main() == 6
    assert fixture.store.put_keys == [_KEY, _KEY]
    assert not fixture.store.delete_keys


def test_private_request_digest_is_checked_before_contacting_alpaca(fixture):
    request_key = job.request_key(fixture.digest)
    fixture.store.store_object(request_key, b"changed request")
    assert job.main() == 6
    assert not fixture.requests
    assert not fixture.store.put_keys


def test_changed_master_after_acquisition_does_not_create_a_private_receipt(fixture, monkeypatch):
    original = fixture.store.head

    def changed(key, **kwargs):
        if key == LISTING_MASTER_CURRENT_KEY:
            fixture.store.store_object(key, b"new version")
        return original(key, **kwargs)

    monkeypatch.setattr(fixture.store, "head", changed)
    assert job.main() == 2
    assert len(fixture.requests) == 2
    assert fixture.store.head_keys == [LISTING_MASTER_CURRENT_KEY]
    assert not fixture.store.put_keys


def test_calendar_receipt_must_also_fit_the_canonical_research_reader(fixture):
    first, rest = _CALENDAR.split(b"}", 1)
    prefix, suffix = first + b',"provider_field":"', b'"}' + rest
    gap = 16 * 1024 - len(prefix) - len(suffix)
    native = prefix + bytes([92, 92]) * (gap // 2) + b"x" * (gap % 2) + suffix
    assert len(native) == 16 * 1024
    assert len(json.loads(native)) == 3
    fixture.transport(calendar=native)
    # The provider accepts the whole body; its escaped proof must fit the existing consumer.
    assert job.main() == 5
    assert len(fixture.requests) == 2
    assert not fixture.store.put_keys


@pytest.mark.parametrize(
    ("replies", "expected"), [([429, 200], 0), ([429, 429], 8), ([503, 200], 0)]
)
def test_research_recovers_one_rate_limit_without_saving_unverified_price(
    fixture, replies, expected
):
    fixture.transport(bar_replies=replies)
    assert job.main() == expected
    assert len(fixture.requests) == 3  # One calendar and at most two raw SIP requests.
    assert fixture.requests[1] == fixture.requests[2]
    assert bool(fixture.store.put_keys) is (expected == 0)

    if expected == 0:
        members = json.loads(fixture.store.values[_KEY].body)["members"]
        assert json.loads(members["capture.json"])["request_id"].endswith("-retry")
        assert members["page-01.json"].encode() == _PRICE


def test_research_does_not_shorten_provider_retry_after(fixture):
    fixture.transport(bar_replies=[429], retry_after="180")
    assert job.main() == 6  # The full delay does not fit the existing acquisition budget.
    assert len(fixture.requests) == 2
    assert not fixture.store.put_keys


@pytest.mark.parametrize(("second_status", "expected"), [(200, 0), (429, 8), (403, 4)])
def test_research_recovers_the_same_calendar_or_retains_the_last_denial(
    fixture, second_status, expected
):
    fixture.transport(calendar_replies=[429, second_status])
    assert job.main() == expected
    assert fixture.requests[0] == fixture.requests[1]
    assert len(fixture.requests) == (3 if expected == 0 else 2)
    assert bool(fixture.store.put_keys) is (expected == 0)
