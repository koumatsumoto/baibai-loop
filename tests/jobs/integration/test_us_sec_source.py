"""Exercise live-shaped SEC capture, clocked original readback and cursor persistence."""

import json
from datetime import UTC, date, datetime, timedelta
from urllib.parse import urlsplit

import pytest
from httpx2 import ByteStream, MockTransport, Response
from tests.engine.data_collection.providers.test_sec_edgar_native import _Store
from tests.engine.machine_analysis.observations.financials import test_us_sec_inputs as sec_fixture
from tests.jobs.integration.test_us_daily_handoff import _whole

from baibai_engine.data_collection.providers.sec_daily_directory import SecIndexQuarter
from baibai_engine.data_collection.providers.sec_daily_index import sec_daily_index_url
from baibai_engine.data_collection.providers.sec_edgar import SecEdgarQuery
from baibai_engine.data_collection.providers.sec_edgar_native import (
    SEC_INTAKE_CURRENT_KEY,
    read_sec_intake_current,
)
from baibai_engine.storage.objects.r2 import Boto3R2Store, R2OperationStopped
from baibai_jobs.integration import us_sec_source
from baibai_jobs.integration.us_sec_daily import USSecDailyTarget
from baibai_jobs.integration.us_sec_source import (
    USSecDailySource,
    USSecSourceConfig,
    read_saved_sec_directory,
    read_saved_sec_json,
)

_ACCESSION = "0001652044-26-000001"


def _source(
    store,
    target,
    *,
    denied=None,
    denied_status=429,
    missing_day=None,
    include_capture_log=False,
    catalogs=None,
    native_days=None,
    request_times=None,
    index_form="10-Q",
):
    clock = [target.price_close_at - timedelta(minutes=20)]
    starts = []
    if catalogs is None:
        first, _ = _days(target)
        catalogs = {SecIndexQuarter.for_day(first): (f"master.{first:%Y%m%d}.idx",)}

    def server(request):
        url = str(request.url)
        starts.append(url)
        if request_times is not None:
            request_times.append(clock[0])
        assert request.headers["User-Agent"] == "Baibai Loop team@baibai.test"
        assert "authorization" not in request.headers
        assert "apca-api-key-id" not in request.headers
        if url == denied:
            return _whole(request, {}, status=denied_status)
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
        if catalogs is not None:
            for quarter, names in catalogs.items():
                if url == quarter.directory_url:
                    if names is None:
                        return _whole(request, {}, status=404)
                    return _whole(
                        request,
                        {
                            "directory": {
                                "name": quarter.path,
                                "item": [{"name": name} for name in names],
                            },
                        },
                    )
        day = next(day for day in (native_days or _days(target)) if url == sec_daily_index_url(day))
        if day == missing_day:
            return _whole(request, {}, status=404)
        body = _index(day, form=index_form)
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


def _index(day, *, form="10-Q"):
    return (
        "Description: Master Index of EDGAR Dissemination Feed\n"
        f"Last Data Received: {day:%B %d, %Y}\n\n"
        "CIK|Company Name|Form Type|Date Filed|Filename\n"
        "------------------------------------------------------------------\n"
        f"1652044|Fixture Inc.|{form}|{day}|edgar/data/1652044/{_ACCESSION}.txt\n"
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
    proof = target.current_identity(saved.checkpoint, cutoff=target.price_close_at)
    assert proof is not None
    directory = read_saved_sec_directory(store, proof.directory)
    ref = proof.submissions[sec_fixture._CIK]
    original = read_saved_sec_json(store, ref, SecEdgarQuery("submissions", sec_fixture._CIK))
    assert original.receipt_id == ref.receipt_id
    assert original.received_at == ref.received_at
    assert original.attempt_id == ref.attempt_id
    assert directory.received_at < original.received_at < target.price_close_at
    assert source.capture_identity(target, deadline=target.price_close_at) == "unchanged"
    assert len(starts) == 2


def test_cold_catalog_latest_unverified_does_not_advance_to_older_master(target):
    store = _Store()
    first, missing = _days(target)
    quarter = SecIndexQuarter.for_day(first)
    source, starts = _source(
        store,
        target,
        missing_day=missing,
        catalogs={quarter: (f"master.{first:%Y%m%d}.idx", f"master.{missing:%Y%m%d}.idx")},
    )
    assert source.capture_identity(target, deadline=target.price_close_at) == "updated"
    before = read_sec_intake_current(store)
    writes = store.put_keys.count(SEC_INTAKE_CURRENT_KEY)
    result = source.advance_periodic_filings(target, deadline=target.price_close_at, max_filings=0)
    assert starts[2:] == [quarter.directory_url, sec_daily_index_url(missing)]
    assert result.discovery_status == "index_not_verified"
    assert result.checkpoint == before
    assert result.plan.scanned_through is None
    assert result.plan.requested == result.plan.deferred == ()
    assert result.outcomes == {}
    assert store.put_keys.count(SEC_INTAKE_CURRENT_KEY) == writes
    assert read_sec_intake_current(store) == before


def test_resumed_catalog_keeps_verified_prefix_at_first_unreadable_master(target):
    store = _Store()
    first, missing = _days(target)
    prior = first - timedelta(days=1)
    quarter = SecIndexQuarter.for_day(first)
    catalogs = {quarter: (f"master.{prior:%Y%m%d}.idx",)}
    source, starts = _source(
        store,
        target,
        missing_day=missing,
        catalogs=catalogs,
        native_days=(prior, first, missing),
    )
    assert source.capture_identity(target, deadline=target.price_close_at) == "updated"
    previous = source.advance_periodic_filings(
        target, deadline=target.price_close_at, max_filings=0
    )
    assert previous.checkpoint.checkpoint.scanned_through == prior
    assert previous.checkpoint.checkpoint.last_daily_index.url == sec_daily_index_url(prior)
    catalogs[quarter] += (f"master.{first:%Y%m%d}.idx", f"master.{missing:%Y%m%d}.idx")
    start = len(starts)
    writes = store.put_keys.count(SEC_INTAKE_CURRENT_KEY)
    result = source.advance_periodic_filings(target, deadline=target.price_close_at, max_filings=0)
    assert starts[start:] == [
        quarter.directory_url,
        sec_daily_index_url(first),
        sec_daily_index_url(missing),
    ]
    assert result.discovery_status == "index_not_verified"
    assert result.plan.scanned_through == first
    key = (sec_fixture._CIK, _ACCESSION)
    assert result.plan.requested == ()
    assert result.checkpoint.checkpoint.pending == (key,)
    assert result.checkpoint.checkpoint.last_daily_index.url == sec_daily_index_url(first)
    assert result.outcomes == {}
    assert store.put_keys.count(SEC_INTAKE_CURRENT_KEY) == writes + 1
    assert read_sec_intake_current(store) == result.checkpoint


def test_annual_amendment_index_metadata_is_pending_not_qualified_or_acquired(target):
    store = _Store()
    first, _ = _days(target)
    source, _ = _source(store, target, index_form="10-K/A")
    assert source.capture_identity(target, deadline=target.price_close_at) == "updated"
    result = source.advance_periodic_filings(target, deadline=target.price_close_at, max_filings=0)
    key = (sec_fixture._CIK, _ACCESSION)
    assert result.plan.requested == ()
    saved = result.checkpoint.checkpoint
    assert saved.pending == (key,)
    assert saved.scanned_through == first
    assert saved.last_daily_index.received_at.date() > first
    assert not saved.issuers
    assert result.outcomes == {}


@pytest.mark.parametrize("denied_status", [403, 429])
def test_identity_rejection_blocks_further_provider_starts_even_in_the_filing_stage(
    target, denied_status
):
    store = _Store()
    denied = SecEdgarQuery("submissions", sec_fixture._CIK).url
    source, starts = _source(store, target, denied=denied, denied_status=denied_status)
    assert source.capture_identity(target, deadline=target.price_close_at) == "partial"
    assert len(starts) == 2
    saved = read_sec_intake_current(store)
    assert not saved.checkpoint.identity.submissions

    result = source.advance_periodic_filings(target, deadline=target.price_close_at, max_filings=0)
    assert result.checkpoint == saved
    assert not result.plan.requested
    assert result.outcomes == {}
    assert source.capture_identity(target, deadline=target.price_close_at) == "partial"
    assert len(starts) == 2

    # A separate invocation can recover; the stored proven directory is not erased.
    retry, retry_starts = _source(store, target)
    assert retry.capture_identity(target, deadline=target.price_close_at) == "updated"
    assert retry_starts == [denied]


def test_successful_identity_and_filings_share_one_sec_pacer_across_hosts(target):
    store = _Store()
    times = []
    source, starts = _source(store, target, request_times=times)
    assert source.capture_identity(target, deadline=target.price_close_at) == "updated"
    first, _ = _days(target)
    result = source.advance_periodic_filings(target, deadline=target.price_close_at, max_filings=0)
    assert result.plan.scanned_through == first
    assert urlsplit(starts[-3]).hostname == "data.sec.gov"
    assert starts[-2:] == [SecIndexQuarter.for_day(first).directory_url, sec_daily_index_url(first)]
    assert urlsplit(starts[-2]).hostname == urlsplit(starts[-1]).hostname == "www.sec.gov"
    assert times[-2] - times[-3] == times[-1] - times[-2] == timedelta(seconds=0.25)
    assert result.outcomes == {}


def test_cursor_cannot_be_published_after_deadline_even_if_the_original_arrived(
    target, monkeypatch
):
    store = _Store()
    source, _, clock = _source(store, target, include_capture_log=True)
    assert source.capture_identity(target, deadline=target.price_close_at) == "updated"
    before = read_sec_intake_current(store)
    save = us_sec_source.write_sec_original

    def slow_write(*args):
        original = save(*args)
        clock[0] = target.price_close_at
        return original

    monkeypatch.setattr(us_sec_source, "write_sec_original", slow_write)
    result = source.advance_periodic_filings(target, deadline=target.price_close_at, max_filings=0)
    assert result.checkpoint == before
    assert not result.plan.requested
    assert result.outcomes == {}
    assert read_sec_intake_current(store) == before


def test_default_discovery_uses_ny_month_boundary_and_one_pacer_for_catalog_and_master(target):
    store = _Store()
    quarter = SecIndexQuarter(2026, 4)
    nov27, nov30, dec1 = date(2026, 11, 27), date(2026, 11, 30), date(2026, 12, 1)
    names = (
        "master.20261127.idx",
        "form.20261128.idx",
        "master.20261130.idx",
        "master.20261201.idx",
    )
    times = []
    source, starts, clock = _source(
        store,
        target,
        include_capture_log=True,
        catalogs={quarter: names},
        native_days=(nov27, nov30, dec1),
        request_times=times,
    )
    assert source.capture_identity(target, deadline=target.price_close_at) == "updated"
    # UTC December 1 is still November 30 in New York: only its latest prior
    # observed file is admissible and the form-only date is not scheduled.
    clock[0] = datetime(2026, 12, 1, 0, 30, tzinfo=UTC)
    result = source.advance_periodic_filings(
        target, deadline=clock[0] + timedelta(minutes=20), max_filings=0
    )
    saved, plan = result.checkpoint, result.plan
    assert result.outcomes == {}
    assert plan.requested == ()
    assert starts[-2:] == [quarter.directory_url, sec_daily_index_url(nov27)]
    assert times[-1] - times[-2] == timedelta(seconds=0.25)
    assert saved.checkpoint.scanned_through == plan.scanned_through == nov27
    # Once the NY date has actually changed, the published November 30 file
    # advances the old cursor; December 1 is not relabelled a completed index.
    clock[0] = datetime(2026, 12, 1, 16, tzinfo=UTC)
    result = source.advance_periodic_filings(
        target, deadline=clock[0] + timedelta(minutes=20), max_filings=0
    )
    saved, plan = result.checkpoint, result.plan
    assert result.outcomes == {}
    assert plan.requested == ()
    assert starts[-2:] == [quarter.directory_url, sec_daily_index_url(nov30)]
    assert saved.checkpoint.scanned_through == plan.scanned_through == nov30
    assert saved.checkpoint.last_daily_index.url == sec_daily_index_url(nov30)


def test_missing_catalog_cannot_change_cursor_or_fall_back_to_a_guessed_master_day(target):
    store = _Store()
    quarter = SecIndexQuarter(2026, 4)
    source, starts = _source(store, target, catalogs={quarter: None})
    assert source.capture_identity(target, deadline=target.price_close_at) == "updated"
    before = read_sec_intake_current(store)
    result = source.advance_periodic_filings(target, deadline=target.price_close_at, max_filings=0)
    saved, plan = result.checkpoint, result.plan
    assert result.discovery_status == "directory_http_not_found"
    assert starts[2:] == [quarter.directory_url]
    assert saved == before
    assert plan.scanned_through is None
    assert not plan.requested
    assert read_sec_intake_current(store) == before


def test_unreadable_master_stops_before_loading_a_later_quarter(target):
    store = _Store()
    prev, current = SecIndexQuarter(2026, 3), SecIndexQuarter(2026, 4)
    sep29, sep30, nov25 = date(2026, 9, 29), date(2026, 9, 30), date(2026, 11, 25)
    # Cold discovery can use the previous quarter when the current catalog is empty.
    catalogs = {prev: ("master.20260929.idx",), current: ()}
    source, starts = _source(
        store,
        target,
        catalogs=catalogs,
        native_days=(sep29, sep30, nov25),
        missing_day=sep30,
    )
    assert source.capture_identity(target, deadline=target.price_close_at) == "updated"
    original = source.advance_periodic_filings(
        target, deadline=target.price_close_at, max_filings=0
    )
    before = original.checkpoint
    assert before.checkpoint.scanned_through == sep29
    assert before.checkpoint.last_daily_index.url == sec_daily_index_url(sep29)
    catalogs[prev] += ("master.20260930.idx",)
    catalogs[current] = ("master.20261125.idx",)
    start = len(starts)
    result = source.advance_periodic_filings(target, deadline=target.price_close_at, max_filings=0)
    assert starts[start:] == [prev.directory_url, sec_daily_index_url(sep30)]
    assert result.checkpoint == before
    assert result.plan.scanned_through == sep29
    assert result.discovery_status == "index_not_verified"


def test_an_already_expired_source_window_starts_no_store_or_sec_io(target, monkeypatch):
    store = _Store()
    source, starts, clock = _source(store, target, include_capture_log=True)
    clock[0] = target.price_close_at

    def unexpected(*args, **kwargs):
        pytest.fail("the SEC stage must not start a checkpoint read after its deadline")

    monkeypatch.setattr(store, "get_checked_object", unexpected)
    assert source.capture_identity(target, deadline=clock[0]) == "unavailable"
    result = source.advance_periodic_filings(target, deadline=clock[0], max_filings=1)
    assert result.checkpoint is None
    assert result.outcomes == {}
    assert starts == []


@pytest.mark.parametrize("stage", ["identity", "filings"])
def test_close_before_checkpoint_does_not_start_new_r2_io_or_change_cursor(
    target, monkeypatch, stage
):
    store = _Store()
    source, starts, clock = _source(store, target, include_capture_log=True)
    deadline = target.price_close_at
    if stage == "filings":
        assert source.capture_identity(target, deadline=deadline) == "updated"
    before = read_sec_intake_current(store)
    writes = store.put_keys.count(SEC_INTAKE_CURRENT_KEY)
    original_write = us_sec_source.write_sec_intake_current
    original_head = store.head

    def current(*args, **kwargs):
        clock[0] = deadline
        return original_write(*args, **kwargs)

    def head(key):
        assert clock[0] < deadline
        return original_head(key)

    def put_file(key, *args, **kwargs):
        assert clock[0] < deadline
        return original_put(key, *args, **kwargs)

    original_put = store.put_file
    monkeypatch.setattr(us_sec_source, "write_sec_intake_current", current)
    with monkeypatch.context() as active:
        active.setattr(store, "head", head)
        active.setattr(store, "put_file", put_file)
        if stage == "identity":
            assert source.capture_identity(target, deadline=deadline) == "unavailable"
        else:
            result = source.advance_periodic_filings(target, deadline=deadline, max_filings=0)
            assert result.checkpoint == before
            assert not result.plan.requested
            assert result.outcomes == {}

    assert store.put_keys.count(SEC_INTAKE_CURRENT_KEY) == writes
    assert read_sec_intake_current(store) == before
    assert starts


def test_an_explicit_r2_stop_during_capture_is_not_a_budget_expiry(target, monkeypatch):
    store = _Store()
    source, starts = _source(store, target)

    def reject(*args, **kwargs):
        raise R2OperationStopped("explicit storage rejection")

    monkeypatch.setattr(store, "head", reject)
    with pytest.raises(R2OperationStopped):
        source.capture_identity(target, deadline=target.price_close_at)
    assert len(starts) == 1  # The ticker directory arrived; no issuer was attempted.
    assert store.put_keys == []


def test_optional_source_uses_the_existing_single_attempt_boto_paths(target, monkeypatch):
    memory = _Store()
    adapter = Boto3R2Store.__new__(Boto3R2Store)
    observed = []

    def expect_single(operation, delegate):
        def execute(*args, single_attempt=False, **kwargs):
            assert single_attempt is True
            observed.append(operation)
            return delegate(*args, **kwargs)

        return execute

    for method in ("get_checked_object", "get_verified_object", "head", "put_file"):
        monkeypatch.setattr(adapter, method, expect_single(method, getattr(memory, method)))
    source, starts = _source(adapter, target)
    assert source.capture_identity(target, deadline=target.price_close_at) == "updated"
    assert source.capture_identity(target, deadline=target.price_close_at) == "unchanged"
    assert len(starts) == 2
    assert set(observed) == {"get_checked_object", "get_verified_object", "head", "put_file"}


@pytest.mark.parametrize(("mic", "generic"), [("XASE", "NYSE"), ("BATS", "CBOE")])
def test_family_directory_hint_uses_existing_identity_and_daily_catalog(monkeypatch, mic, generic):
    target = USSecDailyTarget(
        sec_fixture._master(listings=((mic, "FAMX", "hint"),)), sec_fixture._CLOSE
    )
    monkeypatch.setattr(
        sec_fixture, "_ALPHABET", [[int(sec_fixture._CIK), "Fixture", "FAMX", generic]]
    )
    store = _Store()
    source, starts = _source(store, target)
    assert source.capture_identity(target, deadline=target.price_close_at) == "updated"
    assert len(starts) == 2  # One directory and one issuer submission, not a new source.
    first, _ = _days(target)
    result = source.advance_periodic_filings(target, deadline=target.price_close_at, max_filings=0)
    assert starts[2:] == [SecIndexQuarter.for_day(first).directory_url, sec_daily_index_url(first)]
    assert result.plan.requested == ()
    assert result.checkpoint.checkpoint.pending == ((sec_fixture._CIK, _ACCESSION),)
    assert result.outcomes == {}
