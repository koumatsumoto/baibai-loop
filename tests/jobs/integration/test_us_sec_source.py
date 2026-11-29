"""Exercise live-shaped SEC capture, clocked original readback and cursor persistence."""

import json
from datetime import timedelta
from urllib.parse import urlsplit

import pytest
from httpx2 import ByteStream, MockTransport, Response
from tests.engine.data_collection.providers.test_sec_edgar_native import _Store
from tests.engine.machine_analysis.observations.financials import test_us_sec_inputs as sec_fixture
from tests.jobs.integration.test_us_daily_handoff import _whole

from baibai_engine.data_collection.providers.sec_daily_index import sec_daily_index_url
from baibai_engine.data_collection.providers.sec_edgar import SecEdgarQuery
from baibai_engine.data_collection.providers.sec_edgar_native import read_sec_intake_current
from baibai_jobs.integration import us_sec_source
from baibai_jobs.integration.us_sec_daily import USSecDailyTarget
from baibai_jobs.integration.us_sec_source import (
    USSecDailySource,
    USSecSourceConfig,
    read_saved_sec_directory,
    read_saved_sec_json,
)

_ACCESSION = "0001652044-26-000001"


def _source(store, target, *, denied=None, missing_day=None, include_capture_log=False):
    clock = [target.price_close_at - timedelta(minutes=20)]
    starts = []

    def server(request):
        url = str(request.url)
        starts.append(url)
        assert request.headers["User-Agent"] == "Baibai Loop team@baibai.test"
        assert "authorization" not in request.headers
        assert "apca-api-key-id" not in request.headers
        if url == denied:
            return _whole(request, {}, status=429)
        path = urlsplit(url).path
        if path.endswith("company_tickers_exchange.json"):
            return _whole(
                request,
                {
                    "fields": ["cik", "name", "ticker", "exchange"],
                    "data": sec_fixture._ALPHABET,
                },
            )
        if "/submissions/" in path:
            return _whole(request, json.loads(sec_fixture._submissions("GOOG", "GOOGL").body))
        day = next(day for day in _days(target) if url == sec_daily_index_url(day))
        if day == missing_day:
            return _whole(request, {}, status=404)
        body = _index(day)
        return Response(
            200,
            request=request,
            stream=ByteStream(body),
            headers={"Content-Type": "text/plain", "Content-Length": str(len(body))},
        )

    def pace(seconds):
        clock[0] += timedelta(seconds=seconds)

    config = USSecSourceConfig.model_validate_json('{"contact_email":"team@baibai.test"}')
    result = USSecDailySource(
        store,
        config,
        MockTransport(server),
        clock=lambda: clock[0],
        wait=pace,
        monotonic_clock=lambda: clock[0].timestamp(),
    )
    return (result, starts, clock) if include_capture_log else (result, starts)


def _days(target):
    day = target.listing.slice.session
    return (day - timedelta(days=2), day - timedelta(days=1))


def _index(day):
    return (
        "Description: Master Index of EDGAR Dissemination Feed\n"
        f"Last Data Received: {day:%B %d, %Y}\n\n"
        "CIK|Company Name|Form Type|Date Filed|Filename\n"
        "------------------------------------------------------------------\n"
        f"1652044|Fixture Inc.|10-Q|{day}|edgar/data/1652044/{_ACCESSION}.txt\n"
    ).encode()


@pytest.fixture
def target():
    return USSecDailyTarget(sec_fixture._master(), sec_fixture._CLOSE)


def test_declares_contact_and_reopens_exact_native_receipts_without_a_second_provider_call(target):
    store = _Store()
    source, starts = _source(store, target)
    assert source.capture_identity(target, deadline=target.price_close_at) == "updated"
    assert len(starts) == 2  # Two stock classes, one SEC issuer.
    saved = read_sec_intake_current(store)
    proof = saved.checkpoint.preclose_identity(
        listing_session=target.listing.slice.session,
        listing_sha256=target.listing_sha256,
        price_close_at=target.price_close_at,
    )
    directory = read_saved_sec_directory(store, proof.directory)
    ref = proof.submissions[sec_fixture._CIK]
    original = read_saved_sec_json(store, ref, SecEdgarQuery("submissions", sec_fixture._CIK))
    assert original.receipt_id == ref.receipt_id
    assert original.received_at == ref.received_at
    assert original.attempt_id == ref.attempt_id
    assert directory.received_at < original.received_at < target.price_close_at
    assert source.capture_identity(target, deadline=target.price_close_at) == "unchanged"
    assert len(starts) == 2


def test_daily_original_cursor_and_queue_stop_at_first_unpublished_day(target):
    store = _Store()
    first, missing = _days(target)
    source, starts = _source(store, target, missing_day=missing)
    assert source.capture_identity(target, deadline=target.price_close_at) == "updated"
    saved, plan = source.queue_periodic_filings(
        target,
        deadline=target.price_close_at,
        expected_index_days=[first, missing],
        max_filings=1,
    )
    assert starts[-2:] == [sec_daily_index_url(first), sec_daily_index_url(missing)]
    assert saved.checkpoint.scanned_through == first
    key = (sec_fixture._CIK, _ACCESSION)
    assert plan.requested == (key,)
    assert saved.checkpoint.pending == (key,)  # Found, not yet acquired.
    assert saved.checkpoint.last_daily_index.url == sec_daily_index_url(first)


def test_preclose_429_pauses_requests_and_reports_partial_without_erasing_service_state(target):
    store = _Store()
    denied = SecEdgarQuery("submissions", sec_fixture._CIK).url
    source, starts = _source(store, target, denied=denied)
    assert source.capture_identity(target, deadline=target.price_close_at) == "partial"
    assert len(starts) == 2
    saved = read_sec_intake_current(store)
    assert not saved.checkpoint.identity.submissions
    assert source.capture_identity(target, deadline=target.price_close_at) == "partial"
    assert len(starts) == 3


def test_cursor_cannot_be_published_after_deadline_even_if_the_original_arrived(
    target, monkeypatch
):
    store = _Store()
    source, _, clock = _source(store, target, include_capture_log=True)
    assert source.capture_identity(target, deadline=target.price_close_at) == "updated"
    before = read_sec_intake_current(store)
    save = us_sec_source._save_sec_daily_index

    def slow_write(*args):
        original = save(*args)
        clock[0] = target.price_close_at
        return original

    monkeypatch.setattr(us_sec_source, "_save_sec_daily_index", slow_write)
    saved, plan = source.queue_periodic_filings(
        target,
        deadline=target.price_close_at,
        expected_index_days=_days(target),
        max_filings=1,
    )
    assert saved == before
    assert not plan.requested
    assert read_sec_intake_current(store) == before
