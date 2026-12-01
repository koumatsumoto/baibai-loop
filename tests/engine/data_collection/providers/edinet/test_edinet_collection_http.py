"""Synthetic HTTP checks for Collection's EDINET byte receiver."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from email.utils import format_datetime

import pytest
import requests
from tests.helpers.http_doubles import FakeResponse, response

from baibai_engine.data_collection.providers.edinet import http
from baibai_engine.data_collection.providers.edinet.models import (
    EdinetAccessDeniedError,
    EdinetAcquisitionError,
    EdinetRateLimitError,
)
from baibai_engine.data_collection.transport.http import AcquisitionDeadlineExceeded
from baibai_jobs.maintenance.source_refresh.edinet import EDINETRefresh

KEY = "secret+/key"
DAY = date(2026, 10, 14)
NOW = datetime(2026, 10, 14, 3, 0, tzinfo=UTC)


class Session:
    def __init__(self, *answers: FakeResponse | Exception) -> None:
        self.answers = list(answers)
        self.calls: list[tuple[str, int, bool]] = []
        self.close_count = 0

    def get(self, url: str, *, timeout: int, allow_redirects: bool, stream: bool) -> FakeResponse:
        assert stream is True
        self.calls.append((url, timeout, allow_redirects))
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    def close(self) -> None:
        self.close_count += 1


@pytest.fixture
def clock(monkeypatch):
    current = NOW
    waits: list[float] = []

    class Clock:
        @staticmethod
        def now(_tz):
            return current

    def sleep(seconds: float) -> None:
        nonlocal current
        waits.append(seconds)
        current += timedelta(seconds=seconds)

    monkeypatch.setattr(http, "datetime", Clock)
    monkeypatch.setattr(http.time, "sleep", sleep)
    return waits


def limited(*, body: bool = False, retry_after: str | None = None) -> FakeResponse:
    reply = response(b'{"StatusCode":429}' if body else b"", status_code=200 if body else 429)
    if retry_after is not None:
        reply.headers["Retry-After"] = retry_after
    return reply


def test_job_cutoff_stops_body_429_before_waiting_or_retrying(clock, monkeypatch):
    monkeypatch.setattr("time.time", lambda: NOW.timestamp())
    monkeypatch.setenv("BAIBAI_ACQUISITION_DEADLINE", str(NOW.timestamp() + 10))
    session = Session(limited(body=True, retry_after="20"))
    with pytest.raises(AcquisitionDeadlineExceeded):
        http.EDINETHTTP(KEY, session=session).fetch_list(DAY)
    assert len(session.calls) == 1
    assert clock == []


def test_list_and_archive_requests_keep_exact_query_and_raw_body(clock):
    replies = [response(b"not JSON"), response(b"XBRL bytes"), response(b"CSV bytes")]
    session = Session(*replies)
    receiver = http.EDINETHTTP(KEY, session=session)

    listing = receiver.fetch_list(DAY)
    xbrl = receiver.fetch_archive("S100TEST", 1)
    csv = receiver.fetch_archive("S100TEST", 5)

    assert [(item.body, item.received_at) for item in (listing, xbrl, csv)] == [
        (b"not JSON", NOW),
        (b"XBRL bytes", NOW),
        (b"CSV bytes", NOW),
    ]
    list_url = "https://api.edinet-fsa.go.jp/api/v2/documents.json"
    archive_url = "https://api.edinet-fsa.go.jp/api/v2/documents/S100TEST"
    assert session.calls == [
        (
            f"{list_url}?date=2026-10-14&type=2&Subscription-Key=secret%2B%2Fkey",
            30,
            False,
        ),
        (
            f"{archive_url}?type=1&Subscription-Key=secret%2B%2Fkey",
            60,
            False,
        ),
        (
            f"{archive_url}?type=5&Subscription-Key=secret%2B%2Fkey",
            60,
            False,
        ),
    ]
    assert [item.close_count for item in replies] == [1, 1, 1]
    assert session.close_count == 0
    assert clock == []


@pytest.mark.parametrize("doc_id", ["../../secret", "s100test", "S12", "S100TEST?"])
def test_archive_rejects_non_normalized_document_id_before_request(doc_id):
    session = Session()
    with pytest.raises(ValueError, match="normalized document id"):
        http.EDINETHTTP(KEY, session=session).fetch_archive(doc_id, 5)
    assert session.calls == []


@pytest.mark.parametrize("source_type", [0, 2, 6, True, False])
def test_archive_rejects_non_archive_type_before_request(source_type):
    session = Session()
    with pytest.raises(ValueError, match=r"XBRL.*CSV"):
        http.EDINETHTTP(KEY, session=session).fetch_archive("S100TEST", source_type)
    assert session.calls == []


def test_api_key_is_required():
    with pytest.raises(ValueError, match="API key is required"):
        http.EDINETHTTP("")


def test_http_and_body_429_share_six_attempts_and_close_before_wait(clock, monkeypatch):
    replies = [limited(body=bool(index % 2)) for index in range(6)]
    session = Session(*replies)
    sleep = http.time.sleep

    def checked_sleep(seconds: float) -> None:
        assert replies[len(session.calls) - 1].close_count == 1
        sleep(seconds)

    monkeypatch.setattr(http.time, "sleep", checked_sleep)
    with pytest.raises(EdinetRateLimitError, match="after retries") as caught:
        http.EDINETHTTP(KEY, session=session).fetch_list(DAY)
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None
    assert len(session.calls) == 6
    assert [item.close_count for item in replies] == [1] * 6
    assert clock == [3.0, 6.0, 12.0, 24.0, 48.0]


@pytest.mark.parametrize("failure", [503, "timeout"])
def test_server_or_transport_failure_has_finite_six_attempt_budget(failure, clock):
    answers = [
        response(status_code=503)
        if failure == 503
        else requests.Timeout("https://api.edinet-fsa.go.jp/?Subscription-Key=" + KEY)
        for _ in range(6)
    ]
    session = Session(*answers)
    with pytest.raises(
        EdinetAcquisitionError, match=r"EDINET.*after retries|transport failed"
    ) as caught:
        http.EDINETHTTP(KEY, session=session).fetch_list(DAY)
    assert not isinstance(caught.value, EdinetRateLimitError)
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None
    assert KEY not in str(caught.value)
    assert len(session.calls) == 6
    assert clock == [3.0, 6.0, 12.0, 24.0, 48.0]
    if failure == 503:
        assert all(item.close_count == 1 for item in answers)


def test_sixth_attempt_can_succeed_after_mixed_failures(clock):
    replies = [response(status_code=503), limited(body=True), limited(), response(status_code=503)]
    accepted = response(b"final")
    session = Session(requests.Timeout("temporary"), *replies, accepted)
    result = http.EDINETHTTP(KEY, session=session).fetch_archive("S100TEST", 1)
    assert result.body == b"final"
    assert result.received_at == NOW + timedelta(seconds=93)
    assert len(session.calls) == 6
    assert [item.close_count for item in replies] == [1] * 4
    assert accepted.close_count == 1
    assert clock == [3.0, 6.0, 12.0, 24.0, 48.0]


@pytest.mark.parametrize("body", [False, True])
def test_retry_after_seconds_and_http_date_use_response_time(body, clock):
    deadline = format_datetime(NOW + timedelta(seconds=20), usegmt=True)
    first = limited(body=body, retry_after="7")
    second = limited(body=body, retry_after=deadline)
    accepted = response(b"ok")
    session = Session(first, second, accepted)
    result = http.EDINETHTTP(KEY, session=session).fetch_list(DAY)
    assert result.body == b"ok"
    assert result.received_at == NOW + timedelta(seconds=20)
    assert clock == [7.0, 13.0]
    assert [item.close_count for item in (first, second, accepted)] == [1, 1, 1]


@pytest.mark.parametrize(
    ("header", "expected_wait"),
    [
        ("invalid", 3.0),
        ("-1", 3.0),
        ("Wed, 14 Oct 2026 02:59:59 GMT", 0.0),
        ("0", 0.0),
        ("Wed, 14 Oct 2026 03:00:00", 3.0),
        ("²", 3.0),
        ("9" * 400, 3.0),
    ],
)
def test_invalid_or_past_retry_after_header(header, expected_wait, clock):
    session = Session(limited(retry_after=header), response(b"ok"))
    http.EDINETHTTP(KEY, session=session).fetch_list(DAY)
    assert clock == [expected_wait]


def test_server_error_honors_retry_after(clock):
    unavailable = response(status_code=503)
    unavailable.headers["Retry-After"] = "99"
    session = Session(unavailable, response(b"ok"))
    http.EDINETHTTP(KEY, session=session).fetch_list(DAY)
    assert clock == [99.0]
    assert unavailable.close_count == 1


@pytest.mark.parametrize("status", [401, 403, 404, 302, 307])
def test_auth_missing_and_redirect_fail_immediately_without_secret(status, clock):
    reply = response(b'{"StatusCode":429}', status_code=status)
    session = Session(reply)
    with pytest.raises(EdinetAcquisitionError, match=f"status {status}") as caught:
        http.EDINETHTTP(KEY, session=session).fetch_list(DAY)
    assert isinstance(caught.value, EdinetAccessDeniedError) is (status in {401, 403})
    if isinstance(caught.value, EdinetAccessDeniedError):
        assert caught.value.status_code == status
    assert len(session.calls) == 1
    assert session.calls[0][2] is False
    assert reply.close_count == 1
    assert clock == []
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None
    assert KEY not in str(caught.value)


def test_body_read_transport_error_is_closed_and_does_not_leak_secret(clock):
    class BrokenResponse:
        status_code = 200
        headers: dict[str, str] = {}

        def __init__(self) -> None:
            self.close_count = 0

        @property
        def content(self) -> bytes:
            raise requests.ConnectionError("https://api.edinet-fsa.go.jp/?Subscription-Key=" + KEY)

        def close(self) -> None:
            self.close_count += 1

    replies = [BrokenResponse() for _ in range(6)]
    session = Session(*replies)
    with pytest.raises(EdinetAcquisitionError, match="transport failed") as caught:
        http.EDINETHTTP(KEY, session=session).fetch_list(DAY)
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None
    assert KEY not in str(caught.value)
    assert [item.close_count for item in replies] == [1] * 6
    assert clock == [3.0, 6.0, 12.0, 24.0, 48.0]


def test_close_only_owned_session(monkeypatch):
    owned = Session()
    injected = Session()
    monkeypatch.setattr(http.requests, "Session", lambda: owned)
    http.EDINETHTTP(KEY).close()
    http.EDINETHTTP(KEY, session=injected).close()
    assert owned.close_count == 1
    assert injected.close_count == 0


def test_provider_creates_http_only_when_acquiring_and_closes_owned_session(tmp_path, monkeypatch):
    created: list[Session] = []

    def new_session() -> Session:
        session = Session(response(b"source archive"))
        created.append(session)
        return session

    monkeypatch.setattr(http.requests, "Session", new_session)
    provider = EDINETRefresh(KEY, sqlite_path=tmp_path / "market.sqlite")
    assert created == []
    assert provider.fetch_archive("S100TEST", 5).body == b"source archive"
    assert len(created) == 1
    provider.close()
    provider.close()
    assert created[0].close_count == 1


def test_unused_provider_closes_without_creating_http_session(tmp_path, monkeypatch):
    def unexpected_session() -> None:
        pytest.fail("unused EDINET refresh constructed an HTTP session")

    monkeypatch.setattr(http.requests, "Session", unexpected_session)
    provider = EDINETRefresh(KEY, sqlite_path=tmp_path / "market.sqlite")
    provider.close()


def test_provider_does_not_close_injected_session_after_acquisition(tmp_path):
    session = Session(response(b"source archive"))
    provider = EDINETRefresh(KEY, session=session, sqlite_path=tmp_path / "market.sqlite")
    assert provider.fetch_archive("S100TEST", 5).body == b"source archive"
    provider.close()
    assert session.close_count == 0


def test_server_retry_after_beyond_deadline_stops_without_early_request(clock, monkeypatch):
    monkeypatch.setattr("time.time", lambda: NOW.timestamp())
    monkeypatch.setenv("BAIBAI_ACQUISITION_DEADLINE", str(NOW.timestamp() + 10))
    unavailable = response(status_code=503)
    unavailable.headers["Retry-After"] = "99"
    session = Session(unavailable)
    with pytest.raises(AcquisitionDeadlineExceeded):
        http.EDINETHTTP(KEY, session=session).fetch_list(DAY)
    assert len(session.calls) == 1
    assert clock == []


@pytest.mark.parametrize("status", [200, 401, 403, 429, 503])
def test_real_session_uses_error_status_and_retry_after_before_a_broken_body(status, clock):
    class BrokenRaw:
        def __init__(self):
            self.body_reads = 0
            self.close_count = 0
            self.releases = 0

        def stream(self, amt, decode_content=False):
            self.body_reads += 1
            raise requests.ConnectionError("synthetic body failure " + KEY)
            yield b""  # pragma: no cover

        def close(self):
            self.close_count += 1

        def release_conn(self):
            self.releases += 1

    class Adapter(requests.adapters.BaseAdapter):
        def __init__(self):
            self.replies = []
            self.streams = []

        def send(self, request, **kwargs):
            self.streams.append(kwargs["stream"])
            reply = requests.Response()
            reply.status_code = status
            if status in {429, 503}:
                reply.headers["Retry-After"] = "17"
            reply.raw = BrokenRaw()
            reply.request = request
            reply.url = request.url
            self.replies.append(reply)
            return reply

        def close(self):
            pass

    adapter = Adapter()
    error_type = {
        401: EdinetAccessDeniedError,
        403: EdinetAccessDeniedError,
        429: EdinetRateLimitError,
    }.get(status, EdinetAcquisitionError)
    with requests.Session() as session:
        session.trust_env = False
        session.mount("https://api.edinet-fsa.go.jp/", adapter)
        with pytest.raises(error_type) as caught:
            http.EDINETHTTP(KEY, session=session).fetch_archive("S100ONE", 1)
    refused = status in {401, 403}
    assert len(adapter.replies) == (1 if refused else 6)
    assert all(adapter.streams)
    expected_waits = [] if refused else [17] * 5 if status in {429, 503} else [3, 6, 12, 24, 48]
    assert clock == expected_waits
    assert [reply.raw.body_reads for reply in adapter.replies] == [1 if status == 200 else 0] * len(
        adapter.replies
    )
    assert all(reply.raw.close_count == reply.raw.releases == 1 for reply in adapter.replies)
    assert isinstance(caught.value, EdinetAccessDeniedError) is refused
    assert KEY not in str(caught.value)
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None


@pytest.mark.parametrize(
    ("method", "args"),
    [
        ("fetch_list", (DAY,)),
        ("fetch_archive", ("S100TEST", 1)),
        ("fetch_archive", ("S100TEST", 5)),
    ],
)
def test_http_200_official_body_401_is_a_refusal_without_retry(method, args, clock):
    reply = response(b'{"StatusCode":401,"message":"private source text"}')
    session = Session(reply)
    receiver = http.EDINETHTTP(KEY, session=session)
    with pytest.raises(EdinetAccessDeniedError) as caught:
        getattr(receiver, method)(*args)
    assert caught.value.status_code == 401
    assert len(session.calls) == reply.close_count == 1
    assert clock == []
    assert KEY not in str(caught.value)
    assert "private source text" not in str(caught.value)
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None
