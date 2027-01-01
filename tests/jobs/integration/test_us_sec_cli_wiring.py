"""Keep opt-in SEC acquisition in the US entry point and its own bounded window."""

from __future__ import annotations

import json
import re
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from types import SimpleNamespace

import pytest
from botocore.exceptions import ReadTimeoutError
from compression import zstd
from httpx2 import MockTransport, Request
from tests.engine.data_collection.providers.test_sec_edgar_native import _Store
from tests.engine.machine_analysis.observations.financials import test_us_sec_inputs as sec_fixture
from tests.helpers.alpaca_assets import asset as _asset
from tests.jobs.integration import test_us_sec_filing_acquisition as filing_fixture
from tests.jobs.integration.test_listing_master_current import read_current_listing_master
from tests.jobs.integration.test_us_daily_handoff import _whole
from tests.jobs.integration.test_us_daily_prices import _payload
from tests.jobs.integration.test_us_market_daily import (
    _FRI,
    _FRI_ORIGIN,
    _MON,
    _MON_ORIGIN,
    _SHORT_CLOSE,
    _WED,
    _native_split_fixture,
)
from tests.jobs.integration.test_us_market_daily import run as run
from tests.jobs.integration.test_us_sec_daily_wiring import _with_finance_reference
from tests.jobs.integration.test_us_sec_filing_acquisition import (
    _ACC_A,
    _ACCEPTED,
    _CIK,
    _FACTS,
    _FY,
    _PRIOR_YEAR,
    _native,
)
from tests.jobs.integration.test_us_sec_source import target as target

from baibai_engine.data_collection.providers.alpaca_sip_native import (
    PREFIX,
    read_alpaca_sip_day,
)
from baibai_engine.data_collection.providers.sec_daily_index import sec_daily_index_url
from baibai_engine.data_collection.providers.sec_edgar import SEC_TICKER_EXCHANGE_URL
from baibai_engine.data_collection.providers.sec_edgar_native import (
    SEC_INTAKE_CURRENT_KEY,
    SEC_ORIGINAL_OBJECT_PREFIX,
    read_sec_intake_current,
)
from baibai_engine.primitives.json import canonical_json
from baibai_engine.storage.objects.r2 import R2Error, R2OperationStopped
from baibai_jobs.integration import us_market_daily
from baibai_jobs.integration.us_research_request import request_key
from baibai_jobs.integration.us_sec_daily import USSecDailyTarget, USSecIdentityTarget
from baibai_jobs.integration.us_sec_financial_read import read_fixed_us_sec_financial
from baibai_jobs.integration.us_sec_prepared import (
    CURRENT_PREPARED_US_FINANCIAL_KEY,
    PreparedUSFinancialPin,
    prepare_us_financial,
    read_prepared_us_pair,
    save_prepared_us_financial,
)
from baibai_jobs.integration.us_sec_source import USSecDailySource, read_retained_sec_filing
from baibai_jobs.integration.us_split_current import (
    SPLIT_CURRENT_KEY,
    read_current_us_technical,
)
from baibai_jobs.integration.us_split_wire import decode_wire

_CONTACT = "system@baibai-loop.dev"


def _use_native_sec_source(monkeypatch):
    def source(store, config, transport, *, clock):
        assert isinstance(transport, MockTransport)
        # The CLI fixture fixes or explicitly advances the evidence clock.
        # Advance only the pacer's own clock here instead of waiting on wall time.
        # The source/budget tests separately advance both clocks to verify real delays.
        elapsed = 0.0

        def wait(seconds):
            nonlocal elapsed
            assert seconds >= 0
            elapsed += seconds

        return USSecDailySource(
            store, config, transport, clock=clock, wait=wait, monotonic_clock=lambda: elapsed
        )

    monkeypatch.setattr(us_market_daily, "USSecDailySource", source)


@pytest.fixture
def configured(monkeypatch):
    calls = []

    class Source:
        def __init__(self, store, config, transport, *, clock):
            assert config.contact_email == _CONTACT
            self.store = store

        def capture_identity(self, target, *, deadline):
            assert target.listing == read_current_listing_master(self.store)["US"]
            calls.append(("identity", target, deadline))
            return "partial"

        def advance_periodic_filings(self, target, *, deadline, max_filings, exact_listing=False):
            assert not exact_listing
            current = read_current_listing_master(self.store)["US"]
            saved = read_alpaca_sip_day(self.store, session=_FRI)
            assert current.slice.session == _MON
            assert saved is not None
            assert target.listing.slice.session == _MON
            assert target.price_session == saved.day.session == _FRI
            assert target.price_close_at == saved.day.closed_at == _SHORT_CLOSE
            assert target.listing == current
            assert max_filings == us_market_daily._SEC_FILINGS_LIMIT > 0
            calls.append(("filings", target, deadline))

            identity = SimpleNamespace(
                directory=SimpleNamespace(received_at=target.listing.received_at), submissions={}
            )
            return SimpleNamespace(
                checkpoint=SimpleNamespace(checkpoint=SimpleNamespace(identity=identity)),
                outcomes={("fixture-private-issuer", "fixture-private-accession"): "ready"},
                discovery_status=None,
            )

    monkeypatch.setattr(us_market_daily, "USSecDailySource", Source)
    return calls, Source


def test_sec_cli_uses_current_targets_without_changing_the_prior_sip_close(
    run, configured, monkeypatch
):
    ticks = iter((1_000_000, 7_000_000))
    monkeypatch.setattr(us_market_daily, "monotonic_ns", lambda: next(ticks))
    calls, _ = configured
    code, report, alpaca, _ = run(quoted=("AAPL",))
    assert code == 0
    assert alpaca == ["/v2/calendar", "/v2/assets", "/v2/stocks/bars"]
    (filing_step, filings, filings_by), (identity_step, identity, identity_by) = calls
    assert (filing_step, identity_step) == ("filings", "identity")
    assert identity.listing.slice.session == _MON
    assert filings.listing.slice.session == _MON
    assert filings.price_session == _FRI
    assert filings_by == _MON_ORIGIN + timedelta(minutes=10)
    assert report["filing_budget_ms"] == 600_000
    assert report["elapsed_ms"] == {"filing_acquisition": 6}
    assert identity_by == _MON_ORIGIN + timedelta(minutes=8)
    assert report["sec_identity"] == "partial"
    assert report["sec_filings"] == {
        "status": "checked",
        "attempted": 1,
        "ready": 1,
    }
    assert all(x not in json.dumps(report) for x in (_CONTACT, "fixture-private"))


@pytest.mark.parametrize(
    ("assets_status", "add_issuer", "expected"),
    [(503, True, (1,)), (200, False, (1,)), (200, True, (1, 2))],
)
def test_monday_sec_queries_only_the_latest_received_roster(
    run, monkeypatch, assets_status, add_issuer, expected
):
    _use_native_sec_source(monkeypatch)
    symbols = {1: "FIRST", 2: "SECOND"}
    requests = []

    def provider(request, _store):
        url = str(request.url)
        requests.append(url)
        if url == SEC_TICKER_EXCHANGE_URL:
            rows = [[i, symbol, symbol, "Nasdaq"] for i, symbol in symbols.items()]
            return _whole(request, {"fields": ["cik", "name", "ticker", "exchange"], "data": rows})
        cik = int(url.rsplit("/CIK", 1)[1].split(".")[0])
        receipt = sec_fixture._submissions(symbols[cik], cik=f"{cik:010d}")
        return _whole(request, json.loads(receipt.body))

    assets = [_asset(i, symbol) for i, symbol in symbols.items()]
    code, report, _, store = run(
        received_at=None,
        outgoing_at=_FRI_ORIGIN,
        outgoing_assets=assets[:1],
        assets=assets if add_issuer else assets[:1],
        assets_status=assets_status,
        sec_reply=provider,
        bars_reply=lambda req, syms: _whole(req, _payload(tuple(syms))),
    )
    assert code == 0
    assert report["sec_identity"] == "updated"
    assert report["listing_master"]["status"] == ("failed" if assets_status == 503 else "updated")
    assert requests == [
        SEC_TICKER_EXCHANGE_URL,
        *(f"https://data.sec.gov/submissions/CIK{i:010d}.json" for i in expected),
    ]
    listing = read_current_listing_master(store)["US"]
    saved = read_sec_intake_current(store).checkpoint
    close = read_alpaca_sip_day(store, session=_FRI).day.closed_at
    assert close == _SHORT_CLOSE
    assert listing.received_at == (_FRI_ORIGIN if assets_status == 503 else _MON_ORIGIN)
    assert saved.identity.listing_session == listing.slice.session
    assert tuple(saved.identity.submissions) == tuple(f"{i:010d}" for i in expected)
    assert all(r.received_at == _MON_ORIGIN for r in saved.identity.refs())
    target = USSecDailyTarget(listing, close)
    assert target.current_identity(saved, cutoff=close) is None
    assert target.current_identity(saved, cutoff=_MON_ORIGIN) == saved.identity


@pytest.mark.parametrize(
    "stamp",
    [
        pytest.param(_FRI_ORIGIN, id="before-roster-receipt"),
        pytest.param(datetime(2026, 12, 1, 4, 59, 50, tzinfo=UTC), id="monday-before-ny-midnight"),
    ],
)
def test_sec_capture_respects_roster_receipt_and_current_ny_deadline(target, stamp):
    store = filing_fixture._Store()
    wire = filing_fixture._ExpectedArchive(store, target)
    wire.clock = stamp
    assert target.listing.slice.session == _FRI
    assert (
        wire.source.capture_identity(target, deadline=wire.clock + timedelta(minutes=10))
        == "unavailable"
    )
    assert not wire.starts
    assert read_sec_intake_current(store) is None


def test_sec_cli_accounts_for_filing_outcomes_without_identifiers(run, configured, monkeypatch):
    _, original_source = configured

    class Source(original_source):
        def advance_periodic_filings(self, *args, **kwargs):
            advanced = super().advance_periodic_filings(*args, **kwargs)
            missing_row = ("fixture-private-issuer", "fixture-private-unindexed")
            unverified = ("fixture-private-issuer", "fixture-private-unverified")
            advanced.outcomes.update(
                {
                    missing_row: "companyfacts_unavailable",
                    unverified: "companyfacts_unavailable",
                    ("fixture-private-issuer", "amendment"): "amendment_originals",
                    ("fixture-private-issuer", "quarter-one"): "preceding_10k_unavailable",
                    ("fixture-private-issuer", "quarter-two"): "preceding_10k_unavailable",
                    ("fixture-private-issuer", "submissions"): "submissions_unavailable",
                    ("fixture-private-issuer", "accession"): "accession_unverified",
                    ("fixture-private-issuer", "index"): "index_unavailable",
                    ("fixture-private-issuer", "cover"): "cover_unavailable",
                    ("fixture-private-issuer", "retained"): "retained_original_not_verified",
                }
            )
            advanced.companyfacts_no_matching_row = frozenset({missing_row})
            return advanced

    monkeypatch.setattr(us_market_daily, "USSecDailySource", Source)
    code, report, _, _ = run(quoted=("AAPL",))
    assert code == 0
    assert report["sec_filings"] == {
        "status": "checked",
        "attempted": 11,
        "ready": 1,
        "submissions_unavailable": 1,
        "accession_unverified": 1,
        "index_unavailable": 1,
        "amendment_originals": 1,
        "preceding_10k_unavailable": 2,
        "cover_unavailable": 1,
        "retained_original_not_verified": 1,
        "companyfacts": {"no_matching_row": 1, "not_verified": 1},
    }
    assert "fixture-private" not in json.dumps(report)


@pytest.mark.parametrize(
    ("catalog_status", "index_status", "expected"),
    [
        (200, None, None),  # Valid empty catalog, not a failed attempt.
        (403, None, "provider_paused"),
        (404, None, "directory_http_not_found"),
        (503, None, "directory_http_server_error"),
        (401, None, "directory_http_other"),
        (206, None, "directory_transfer_error"),
        ("short_body", None, "directory_transfer_error"),
        ("wrong_scope_503", None, "directory_transfer_error"),
        ("invalid_payload", None, "invalid_directory"),
        ("transport", None, "directory_transport_error"),
        (200, 429, "provider_paused"),
        (200, 503, "index_not_verified"),
    ],
)
def test_sec_filing_report_distinguishes_unverified_discovery_from_empty_catalog(
    monkeypatch, target, catalog_status, index_status, expected
):
    quarter = filing_fixture._QUARTER
    day = filing_fixture._FILING_DAY
    store = filing_fixture._Store()
    default = filing_fixture._ExpectedArchive.request

    def request(wire, outgoing):
        url = str(outgoing.url)
        if url == quarter.directory_url and index_status is None:
            if catalog_status == "transport":
                raise OSError("fixture-private")
            if catalog_status == "invalid_payload":
                return _whole(outgoing, {})
            catalog = {"directory": {"name": quarter.path, "item": []}}
            if catalog_status == "short_body":
                return _whole(outgoing, catalog, fields={"Content-Length": "9000"})
            if catalog_status == "wrong_scope_503":
                other = Request("GET", quarter.directory_url + "/fixture-private")
                return _whole(outgoing, catalog, status=503, reported_request=other)
            return _whole(outgoing, catalog, status=catalog_status)
        if url == sec_daily_index_url(day):
            assert index_status is not None
            return _whole(outgoing, {}, status=index_status)
        return default(wire, outgoing)

    monkeypatch.setattr(filing_fixture._ExpectedArchive, "request", request)
    monkeypatch.setattr(
        "baibai_jobs.integration.us_sec_source.sec_index_quarters",
        lambda **_: (quarter,),
    )
    wire = _native(store, target)
    report = us_market_daily._advance_sec_filings(
        wire.source, target=target, deadline=target.price_close_at, clock=lambda: wire.clock
    )
    expected_report = {"status": "checked", "attempted": 0, "ready": 0}
    if expected is not None:
        expected_report["discovery_status"] = expected
    assert report == expected_report
    assert read_sec_intake_current(store).checkpoint.scanned_through is None
    private = (_CIK, str(day), quarter.directory_url, "fixture-private")
    assert all(x not in json.dumps(report) for x in private)


def test_sec_cli_shares_the_remaining_three_minutes_between_filings_and_next_identity(
    run, configured
):
    calls, _ = configured
    code, report, _, _ = run(
        origin=_MON_ORIGIN - timedelta(minutes=77), event="workflow_dispatch", quoted=("AAPL",)
    )
    assert code == 0
    assert report["sec_identity"] == "partial"
    assert [(name, deadline) for name, _, deadline in calls] == [
        ("filings", _MON_ORIGIN + timedelta(seconds=90)),
        ("identity", _MON_ORIGIN + timedelta(minutes=3)),
    ]


def test_filing_acquisition_does_not_invent_a_price_when_sip_denies_it(run, configured):
    calls, _ = configured
    code, report, _, _ = run(received_at=None, bars_status=403)
    assert code == 1
    assert report["sip_prices"]["status"] == "prices_unavailable"
    assert report["sec_filings"] == {"status": "raw_unavailable"}
    assert "filing_budget_ms" not in report
    assert "elapsed_ms" not in report
    assert [name for name, *_ in calls] == ["identity"]


def test_missing_raw_close_leaves_remaining_time_for_new_identity(run, configured):
    calls, _ = configured
    code, report, _, _ = run(
        received_at=None,
        bars_status=403,
        origin=_MON_ORIGIN - timedelta(minutes=77),
        event="workflow_dispatch",
    )
    assert code == 1  # Prior SIP day is still explicitly unavailable.
    assert report["sec_identity"] == "partial"
    assert report["sec_filings"] == {"status": "raw_unavailable"}
    [(name, target, deadline)] = calls
    assert name == "identity"
    assert target.listing.slice.session == _MON
    assert deadline == _MON_ORIGIN + timedelta(minutes=3)


@pytest.mark.parametrize(
    ("failed_at", "status"),
    [(1, 401), (1, 403), (1, 429), (2, 403), (1, None), (1, 404), (2, 503)],
)
def test_sec_phases_do_not_repeat_a_storage_rejection(run, monkeypatch, failed_at, status):
    _use_native_sec_source(monkeypatch)
    reads = 0

    def reject_checkpoint(store):
        read = store.get_checked_object

        def get(key, **kwargs):
            nonlocal reads
            if key == SEC_INTAKE_CURRENT_KEY:
                reads += 1
                if reads >= failed_at:
                    error = R2Error("fixture storage failure", http_status=status)
                    if status is None:
                        raise error from ReadTimeoutError(endpoint_url="https://r2.test")
                    raise error
            return read(key, **kwargs)

        monkeypatch.setattr(store, "get_checked_object", get)

    code, report, _, _ = run(
        quoted=("AAPL",),
        seed_sec=reject_checkpoint,
        split_reply=_native_split_fixture([], expect_master=_MON),
    )
    assert code == 0  # The independent, complete market-price handoff succeeded.
    assert report["sip_prices"]["status"] == "saved"
    assert report["split_technical"] == "updated"
    rejected = status in {401, 403, 429}
    assert reads == (failed_at if rejected else 3)
    assert report["sec_filings"]["status"] == (
        "unavailable:R2Error" if failed_at == 1 else "current_sec_identity_unavailable"
    )
    assert report["sec_prepared"] == (
        "not_attempted:r2_rejected" if rejected and failed_at == 1 else "unavailable:R2Error"
    )
    assert report["sec_identity"] == (
        "not_attempted:r2_rejected" if rejected else "unavailable:R2Error"
    )


def test_explicit_sec_stop_prevents_further_intake(run, configured, monkeypatch):
    _, source = configured

    def reject(*_args, **_kwargs):
        raise R2OperationStopped("fixture-private")

    def no_further_provider_requests(*_args, **_kwargs):
        pytest.fail("cannot continue after R2 rejection stop")

    monkeypatch.setattr(source, "advance_periodic_filings", reject)
    monkeypatch.setattr(source, "capture_identity", no_further_provider_requests)
    code, report, _, _ = run()
    assert code == 1
    assert report["sip_prices"]["status"] == "saved"
    assert report["listing_master"]["status"] == "updated"
    assert report["sec_identity"] == "unavailable:R2OperationStopped"
    assert report["sec_filings"] == {"status": "unavailable:R2OperationStopped"}
    assert report["sec_prepared"] == "unavailable:R2OperationStopped"


def test_sec_cli_always_uses_the_project_contact(run, configured, monkeypatch):
    monkeypatch.setenv("SEC_CONTACT_EMAIL", "not-the-project-contact@example.test")
    code, report, _, _ = run()
    assert code == 0
    assert [name for name, *_ in configured[0]] == ["filings", "identity"]
    assert _CONTACT not in json.dumps(report)


def _companyfacts():
    report_periods = [
        (_ACC_A, "10-Q", "2026-07-01", "2026-09-30", 30),
        (_ACC_A, "10-Q", "2025-07-01", "2025-09-30", 20),
        (_ACC_A, "10-Q", "2026-01-01", "2026-09-30", 90),
        (_ACC_A, "10-Q", "2025-01-01", "2025-09-30", 70),
        (_FY, "10-K", "2025-01-01", "2025-12-31", 120),
        (_FY, "10-K", "2024-01-01", "2024-12-31", 110),
    ]
    return {
        "cik": int(_CIK),
        "facts": {
            "us-gaap": {
                "OperatingIncomeLoss": {
                    "units": {
                        "USD": [
                            {"accn": a, "form": f, "start": s, "end": e, "val": v}
                            for a, f, s, e, v in report_periods
                        ]
                    }
                },
                "StockholdersEquity": {
                    "units": {
                        "USD": [{"accn": _ACC_A, "form": "10-Q", "end": "2026-09-30", "val": 80}]
                    }
                },
            }
        },
    }


def _seed_received_sec_archive(store):
    listing = read_current_listing_master(store)["US"]
    assert listing.slice.session == _WED
    # Use already received SEC originals for the same issuer on the current targets.
    previous = USSecDailyTarget(listing, datetime(2026, 11, 25, 23, tzinfo=UTC))
    wire = _native(
        store,
        previous,
        rows={_ACC_A: ("10-Q", _ACCEPTED, "2026-09-30", "quarter.htm"), _FY: _PRIOR_YEAR},
        indexed=(_ACC_A,),
        preclose_recent=True,
        contact_email=_CONTACT,
    )
    wire.facts_override = _companyfacts()
    return wire


@pytest.mark.parametrize("status", [401, 403, 429])
def test_original_put_server_error_does_not_hide_rejected_readback(run, monkeypatch, status):
    _use_native_sec_source(monkeypatch)
    archive, original_ops, later_checkpoint_reads = [], [], []

    def seed(store):
        wire = _seed_received_sec_archive(store)
        archive.append(wire)
        index_key = (
            SEC_ORIGINAL_OBJECT_PREFIX + sha256(wire.index(_ACC_A, "2026-09-30")).hexdigest()
        )
        put, get_verified, get_checked = (
            store.put_file,
            store.get_verified_object,
            store.get_checked_object,
        )

        def unavailable_put(key, path, **kwargs):
            if key == index_key:
                original_ops.append("put")
                raise R2Error("fixture original PUT failure", http_status=503)
            return put(key, path, **kwargs)

        def rejected_readback(key, **kwargs):
            if key == index_key:
                original_ops.append("get")
                raise R2Error("fixture original readback rejection", http_status=status)
            return get_verified(key, **kwargs)

        def count_later_checkpoint(key, **kwargs):
            if key == SEC_INTAKE_CURRENT_KEY and "get" in original_ops:
                later_checkpoint_reads.append(key)
            return get_checked(key, **kwargs)

        monkeypatch.setattr(store, "put_file", unavailable_put)
        monkeypatch.setattr(store, "get_verified_object", rejected_readback)
        monkeypatch.setattr(store, "get_checked_object", count_later_checkpoint)

    code, report, _, store = run(
        assets=[_asset(1, "GOOG"), _asset(2, "ETF", "ARCA", tradable=False)],
        bars_reply=lambda request, _: _whole(request, _payload(("GOOG",))),
        identity_seen=_FRI_ORIGIN - timedelta(days=60),
        split_reply=_native_split_fixture([], expect_master=_MON, active_symbol="GOOG"),
        seed_sec=seed,
        sec_reply=lambda request, _store: archive[0].request(request),
    )
    assert code == 0  # Independent, real-shaped price result is still usable.
    assert report["sip_prices"]["status"] == "saved"
    assert report["split_technical"] == "updated"
    assert original_ops == ["put", "get"]
    assert report["sec_filings"] == {"status": "unavailable:R2Error"}
    assert report["sec_prepared"] == report["sec_identity"] == "not_attempted:r2_rejected"
    assert not later_checkpoint_reads
    assert CURRENT_PREPARED_US_FINANCIAL_KEY not in store.put_keys


@pytest.mark.parametrize("status", [401, 403, 429, 503])
def test_prepared_ack_readback_controls_remaining_identity_traffic(run, monkeypatch, status):
    _use_native_sec_source(monkeypatch)
    archive, operations, identity_reads = [], [], []

    def seed(store):
        archive.append(_seed_received_sec_archive(store))
        put, get = store.put_file, store.get_checked_object

        def lose_ack(key, path, **kwargs):
            if key == CURRENT_PREPARED_US_FINANCIAL_KEY:
                operations.append("put")
                raise R2Error("unconfirmed prepared PUT") from ReadTimeoutError(
                    endpoint_url="https://r2.test"
                )
            return put(key, path, **kwargs)

        def read(key, **kwargs):
            if key == CURRENT_PREPARED_US_FINANCIAL_KEY and operations:
                operations.append("get")
                raise R2Error("prepared readback failed", http_status=status)
            if key == SEC_INTAKE_CURRENT_KEY and "get" in operations:
                identity_reads.append(key)
            return get(key, **kwargs)

        monkeypatch.setattr(store, "put_file", lose_ack)
        monkeypatch.setattr(store, "get_checked_object", read)

    code, report, _, _ = run(
        assets=[_asset(1, "GOOG"), _asset(2, "ETF", "ARCA", tradable=False)],
        bars_reply=lambda request, _: _whole(request, _payload(("GOOG",))),
        identity_seen=_FRI_ORIGIN - timedelta(days=60),
        split_reply=_native_split_fixture([], expect_master=_MON, active_symbol="GOOG"),
        seed_sec=seed,
        sec_reply=lambda request, _store: archive[0].request(request),
    )
    assert code == 0
    assert report["sip_prices"]["status"] == "saved"
    assert report["split_technical"] == "updated"
    assert report["sec_prepared"] == "unavailable:R2Error"
    assert operations == ["put", "get"]
    assert report["sec_identity"] == ("updated" if status == 503 else "not_attempted:r2_rejected")
    assert bool(identity_reads) == (status == 503)


@pytest.mark.parametrize(
    ("injected", "expected_status", "expected_code", "last_timed_phase"),
    [
        (None, "updated", 0, None),
        ("busy_filings", "updated", 0, None),
        ("busy_first_manual", "updated", 0, None),
        ("optional_read_error", "unavailable:OSError", 0, None),
        ("explicit_stop", "unavailable:R2OperationStopped", 1, "prepare_save"),
        ("stop_with_log_oserror", "unavailable:R2OperationStopped", 1, None),
        ("stop_with_log_valueerror", "unavailable:R2OperationStopped", 1, None),
        ("deadline", "budget_exhausted", 0, "prepare_save"),
        ("expired_before_pin", "budget_exhausted", 0, "split_pin"),
        ("split_pin_deadline", "budget_exhausted", 0, "split_pin"),
        ("original_replay_deadline", "budget_exhausted", 0, "original_replay"),
        ("raw_close_changed", "split_mismatch", 0, None),
    ],
)
def test_existing_cli_prepares_one_private_packet_after_native_split_and_sec_filings(
    run, monkeypatch, caplog, injected, expected_status, expected_code, last_timed_phase
):
    # No hand-authored preparation or L2 fixture: current targets, native
    # split, EDGAR archives, CompanyFacts and packet all travel their owners.
    monkeypatch.delenv("SEC_CONTACT_EMAIL", raising=False)
    _use_native_sec_source(monkeypatch)
    clock = [_MON_ORIGIN]
    archive = []
    busy = injected in {"busy_filings", "busy_first_manual"}
    log_attempts = []
    log_error = {"stop_with_log_oserror": OSError, "stop_with_log_valueerror": ValueError}.get(
        injected
    )
    if log_error is not None:
        warn = us_market_daily._LOG.warning

        def broken_log(message, *args, **kwargs):
            if message.startswith("US SEC preparation "):
                log_attempts.append(message)
                raise log_error("diagnostic sink closed")
            warn(message, *args, **kwargs)

        monkeypatch.setattr(us_market_daily._LOG, "warning", broken_log)

    if injected == "expired_before_pin":

        def no_split_read(*_args, **_kwargs):
            pytest.fail("the split-pin wrapper must not start a read after the deadline")

        monkeypatch.setattr(us_market_daily, "read_current_us_split_wire", no_split_read)

    delayed_read = {
        "split_pin_deadline": "read_current_us_split_wire",
        "original_replay_deadline": "read_fixed_us_sec_financial",
    }.get(injected)
    if delayed_read is not None:
        read_original = getattr(us_market_daily, delayed_read)

        def finish_late(*args, **kwargs):
            result = read_original(*args, **kwargs)
            clock[0] += timedelta(minutes=25)
            return result

        monkeypatch.setattr(us_market_daily, delayed_read, finish_late)

    if busy:
        real_replay = us_market_daily.read_fixed_us_sec_financial

        def check_first_window(*args, **kwargs):
            deadline = _MON_ORIGIN + timedelta(minutes=20)
            assert kwargs["parallel_window"] == deadline - kwargs["cutoff"]
            return real_replay(*args, **kwargs)

        monkeypatch.setattr(us_market_daily, "read_fixed_us_sec_financial", check_first_window)

    if busy or injected == "expired_before_pin":
        advance = USSecDailySource.advance_periodic_filings

        def slow_filings(self, target, *, deadline, max_filings, exact_listing=False):
            assert not exact_listing
            result = advance(
                self,
                target,
                deadline=deadline,
                max_filings=max_filings,
                exact_listing=exact_listing,
            )
            assert deadline == _MON_ORIGIN + timedelta(minutes=5)
            clock[0] = (
                deadline - timedelta(seconds=1) if busy else _MON_ORIGIN + timedelta(minutes=20)
            )
            return result

        monkeypatch.setattr(USSecDailySource, "advance_periodic_filings", slow_filings)

    def seed(store):
        archive.append(_seed_received_sec_archive(store))
        get = store.get_checked_object

        def read(key, **kwargs):
            if key == CURRENT_PREPARED_US_FINANCIAL_KEY:
                if busy:
                    # A real packet still needs time for its checked read + conditional write.
                    clock[0] += timedelta(seconds=2)
                if injected == "optional_read_error":
                    raise OSError("opaque transient failure")
                if injected == "explicit_stop" or log_error is not None:
                    raise R2OperationStopped("opaque explicit stop")
                if injected == "deadline":
                    clock[0] += timedelta(minutes=25)
            return get(key, **kwargs)

        monkeypatch.setattr(store, "get_checked_object", read)

    def sec_reply(request, store):
        assert request.headers["User-Agent"] == f"Baibai Loop {_CONTACT}"
        assert SPLIT_CURRENT_KEY in store.values
        if injected == "raw_close_changed" and str(request.url) == _FACTS:
            split = decode_wire(store.values[SPLIT_CURRENT_KEY].body)
            wrong = split.model_copy(update={"raw_closed_at": _SHORT_CLOSE + timedelta(minutes=1)})
            store.store_object(SPLIT_CURRENT_KEY, zstd.compress(wrong.model_dump_json().encode()))
        return archive[0].request(request)

    code, report, _, store = run(
        event="workflow_dispatch" if injected == "busy_first_manual" else "schedule",
        assets=[_asset(1, "GOOG"), _asset(2, "ETF", "ARCA", tradable=False)],
        bars_reply=lambda request, _: _whole(request, _payload(("GOOG",))),
        identity_seen=_FRI_ORIGIN - timedelta(days=60),
        split_reply=_native_split_fixture([], expect_master=_MON, active_symbol="GOOG"),
        seed_sec=seed,
        sec_reply=sec_reply,
        clock_ref=clock,
    )
    assert code == expected_code
    assert report["sip_prices"]["status"] == "saved"
    assert report["split_technical"] == "updated"
    filing_status = "budget_exhausted" if injected == "expired_before_pin" else "checked"
    assert report["sec_filings"] == {"status": filing_status, "attempted": 1, "ready": 1}
    assert report["sec_prepared"] == expected_status
    assert len(log_attempts) == int(log_error is not None)
    if expected_code == 1:
        assert report["sec_identity"] == "unavailable:R2OperationStopped"
    diagnostics = [msg for msg in caplog.messages if msg.startswith("US SEC preparation ")]
    if last_timed_phase is not None:
        (msg,) = diagnostics
        replay = "not_run" if last_timed_phase == "split_pin" else r"\d+"
        save = r"\d+" if last_timed_phase == "prepare_save" else "not_run"
        assert re.fullmatch(
            rf"US SEC preparation outcome={expected_status} last_timed_phase={last_timed_phase}"
            rf" budget_ms=1200000 split_pin_ms=\d+ filing_acquisition_ms=\d+ original_replay_ms={replay}"
            rf" prepare_save_ms={save}",
            msg,
        )
    else:
        assert diagnostics == []
    if expected_status != "updated":
        assert CURRENT_PREPARED_US_FINANCIAL_KEY not in store.values
        if injected == "optional_read_error":
            # Reuse verified prices without another bar request or saved-input write.
            injected = None
            retry = _MON_ORIGIN + timedelta(minutes=16)
            before = store.put_keys.copy()
            code, report, calls, _ = run(
                retry, received_at=None, event="workflow_dispatch", sec_reply=sec_reply
            )
            assert code == 0
            assert calls == ["/v2/calendar"]
            assert report["sip_prices"]["status"] == "already_saved"
            # No historical listing lookup is needed.
            assert "split_retry_pin" not in report
            assert report["split_technical"] == "covered"
            assert report["sec_prepared"] == "updated"
            assert store.put_keys == [*before, CURRENT_PREPARED_US_FINANCIAL_KEY]
            recovered = read_current_us_technical(store, cutoff=retry, use_prepared_financial=True)
            assert recovered is not None
            assert recovered.technical.price_session == _FRI
            assert recovered.financial.sec.cutoff == retry
        return

    assert store.put_keys.count(CURRENT_PREPARED_US_FINANCIAL_KEY) == 1
    assert store.put_keys.index(SPLIT_CURRENT_KEY) < store.put_keys.index(
        CURRENT_PREPARED_US_FINANCIAL_KEY
    )
    ready = read_current_us_technical(
        store, cutoff=clock[0] + timedelta(seconds=1), use_prepared_financial=True
    )
    assert ready is not None
    assert ready.technical.listing_session == _MON
    assert ready.technical.price_session == _FRI
    assert ready.financial is not None
    assert ready.financial.sec.price_session == _FRI
    if busy:
        assert _MON_ORIGIN < ready.financial.sec.cutoff < clock[0]
        assert clock[0] <= _MON_ORIGIN + timedelta(minutes=15)
    else:
        assert ready.financial.sec.cutoff == _MON_ORIGIN
    assert ready.financial.sec.by_issuer[_CIK].periodic_period_end == date(2026, 9, 30)
    (fund,) = ready.financial.operands_by_instrument.values()
    assert fund.equity.amount_usd == 80
    assert fund.annual.amount_usd == 140


@pytest.mark.parametrize(
    ("mode", "event", "saved_periods", "filing_window", "expected"),
    [
        ("scheduled", "schedule", True, 300, "updated"),
        ("manual", "workflow_dispatch", True, 120, "updated"),
        ("new_filings", "workflow_dispatch", False, 120, "updated"),
        ("long_replay", "schedule", True, 300, "updated"),
        ("short_window", "workflow_dispatch", True, 45, "updated"),
        ("short_window_late", "workflow_dispatch", True, 45, "budget_exhausted"),
        ("late_replay", "workflow_dispatch", True, 120, "budget_exhausted"),
        ("explicit_stop", "workflow_dispatch", True, 120, "unavailable:R2OperationStopped"),
    ],
)
def test_sec_cli_allows_slow_saved_original_replay_within_the_job_cutoff(
    run, monkeypatch, mode, event, saved_periods, filing_window, expected
):
    archive = []
    clock = [_MON_ORIGIN]
    short_window = mode in {"short_window", "short_window_late"}

    def seed(store):
        archive.append(_seed_received_sec_archive(store))
        get = store.get_checked_object

        def no_first_packet(key, **kwargs):
            if key == CURRENT_PREPARED_US_FINANCIAL_KEY and clock[0] == _MON_ORIGIN:
                raise OSError("fixture: optional packet save interrupted last run")
            return get(key, **kwargs)

        monkeypatch.setattr(store, "get_checked_object", no_first_packet)

    def provider(request, _store):
        return archive[0].request(request)

    options = {} if saved_periods else {"capture_sec_identity": lambda *_, **__: "checked"}
    _use_native_sec_source(monkeypatch)
    code, first, _, store = run(
        assets=[_asset(1, "GOOG"), _asset(2, "ETF", "ARCA", tradable=False)],
        bars_reply=lambda request, _: _whole(request, _payload(("GOOG",))),
        identity_seen=_FRI_ORIGIN - timedelta(days=60),
        split_reply=_native_split_fixture([], expect_master=_MON, active_symbol="GOOG"),
        seed_sec=seed,
        sec_reply=provider,
        clock_ref=clock,
        **options,
    )
    assert code == 0
    assert first["sip_prices"]["status"] == "saved"
    assert first["split_technical"] == "updated"
    assert CURRENT_PREPARED_US_FINANCIAL_KEY not in store.values
    assert bool(read_sec_intake_current(store).checkpoint.issuers) == saved_periods

    retry = _MON_ORIGIN + timedelta(minutes=16)
    clock[0] = retry
    attempts = []
    provider_count = len(archive[0].starts)
    real_acquire = USSecDailySource.advance_periodic_filings
    real_replay = us_market_daily.read_fixed_us_sec_financial

    def simulate_filings(self, target, *, deadline, max_filings, exact_listing=False):
        assert not exact_listing
        attempts.append(("filings", deadline))
        result = real_acquire(
            self, target, deadline=deadline, max_filings=max_filings, exact_listing=exact_listing
        )
        if mode in {"scheduled", "manual", "late_replay"}:
            # Model the observed acquisition demand, still fenced by the caller's deadline.
            clock[0] = min(retry + timedelta(milliseconds=256_317), deadline)
        return result

    def simulate_replay(*args, **kwargs):
        attempts.append(("replay", kwargs["cutoff"]))
        expected_deadline = retry + timedelta(seconds=90 if short_window else 1200)
        assert kwargs["parallel_window"] == expected_deadline - kwargs["cutoff"]
        result = real_replay(*args, **kwargs)
        if mode in {"scheduled", "manual", "late_replay"}:
            # The observed elapsed time was clipped, not a measurement of a full replay.
            delay_ms = 1_200_000 if mode == "late_replay" else 343_727
            clock[0] += timedelta(milliseconds=delay_ms)
        elif mode == "long_replay":
            clock[0] = retry + timedelta(minutes=16)
        elif mode == "short_window_late":
            clock[0] = expected_deadline
        return result

    if mode == "explicit_stop":
        get = store.get_verified_object

        def stop_original(key, **kwargs):
            if attempts and attempts[-1][0] == "replay":
                raise R2OperationStopped("fixture: explicit stop while reopening an exact original")
            return get(key, **kwargs)

        monkeypatch.setattr(store, "get_verified_object", stop_original)

    identity = []

    def capture_identity(_store, _capture, *, session, deadline, clock):
        identity.append((clock(), deadline))
        return "partial"

    monkeypatch.setattr(us_market_daily, "_capture_sec_identity", capture_identity)
    monkeypatch.setattr(USSecDailySource, "advance_periodic_filings", simulate_filings)
    monkeypatch.setattr(us_market_daily, "read_fixed_us_sec_financial", simulate_replay)
    code, report, alpaca, _ = run(
        retry,
        origin=retry - timedelta(minutes=77) if short_window else retry,
        event=event,
        received_at=None,
        sec_reply=provider,
        clock_ref=clock,
    )
    assert code == int(mode == "explicit_stop")
    assert alpaca == ["/v2/calendar"]
    assert report["sip_prices"]["status"] == "already_saved"
    assert "scope_status" not in report["sip_prices"]
    assert report["split_technical"] == "covered"
    assert report["sec_prepared"] == expected
    assert [phase for phase, _ in attempts] == ["filings", "replay"]
    assert attempts[0][1] == retry + timedelta(seconds=filing_window)
    assert report["filing_budget_ms"] == filing_window * 1000
    assert report["elapsed_ms"]["filing_acquisition"] >= 0
    if mode == "new_filings":
        assert report["sec_filings"] == {"status": "checked", "attempted": 1, "ready": 1}
        assert _FACTS in archive[0].starts[provider_count:]
    if mode == "explicit_stop":
        assert report["sec_identity"] == "unavailable:R2OperationStopped"
        assert not identity
    elif short_window:
        assert identity == [(clock[0], retry + timedelta(minutes=3))]
    elif mode == "long_replay":
        assert identity == [(retry + timedelta(minutes=16), retry + timedelta(minutes=21))]
    elif mode == "manual":
        assert identity == [(clock[0], retry + timedelta(minutes=15))]
    if expected != "updated":
        assert CURRENT_PREPARED_US_FINANCIAL_KEY not in store.values
        return

    ready = read_current_us_technical(
        store, cutoff=clock[0] + timedelta(seconds=1), use_prepared_financial=True
    )
    assert ready is not None
    assert ready.technical.price_session == _FRI
    assert ready.technical.listing_session == _MON
    assert ready.financial is not None
    assert ready.financial.sec.cutoff == attempts[1][1]
    (fund,) = ready.financial.operands_by_instrument.values()
    assert fund.equity.amount_usd == 80
    assert fund.annual.amount_usd == 140
    assert store.put_keys.count(CURRENT_PREPARED_US_FINANCIAL_KEY) == 1


@pytest.mark.parametrize(
    ("venue", "expected", "missing"),
    [
        ("XNAS", "ready", None),
        ("XNYS", "listing_unavailable", None),
        ("XNAS", "already_saved", "already"),
        ("XNAS", "amendment_originals", "amendment"),
        ("XNAS", "listing_unavailable", "identity"),
        ("XNAS", "companyfacts_unavailable", "facts_row"),
        ("XNAS", "preceding_10k_unavailable", "prior_index"),
    ],
)
def test_manual_private_latest_request_is_only_a_named_sec_source(
    run, monkeypatch, venue, expected, missing
):
    def forbidden(*args, **kwargs):
        pytest.fail("named SEC research must not acquire or prepare US market inputs")

    for name in (
        "alpaca_paper_credentials_from_env",
        "run_us_market_daily",
        "_prepare_sec_financial",
    ):
        monkeypatch.setattr(us_market_daily, name, forbidden)
    _use_native_sec_source(monkeypatch)
    body = canonical_json(
        {
            "nonce": "12345678-abcd-4123-8abc-1234567890ab",
            "ticker": "GOOG",
            "venue": venue,
            "expected_date": _FRI.isoformat(),
        }
    ).encode()
    digest = sha256(body).hexdigest()
    monkeypatch.setenv("SEC_RESEARCH_REQUEST", digest)
    archive = []
    before = {}

    def seed(store):
        if missing != "identity":
            wire = _seed_received_sec_archive(store)
            if missing == "facts_row":
                wire.facts_override = {"cik": int(_CIK), "facts": {}}
            elif missing == "prior_index":
                wire.bad_end = _FY
            elif missing in {"already", "amendment"}:
                listing = read_current_listing_master(store)["US"]
                result = wire.source.advance_periodic_filings(
                    USSecIdentityTarget(listing),
                    deadline=datetime(2026, 11, 25, 23, tzinfo=UTC),
                    max_filings=1,
                    research_listing=("XNAS", "GOOG"),
                )
                assert result.research_latest == "ready"
                if missing == "amendment":
                    amendment = f"{_CIK}-26-000099"
                    wire.rows[amendment] = (
                        "10-K/A",
                        "2026-03-03T20:00:00Z",
                        "2025-12-31",
                        "amend.htm",
                    )
            archive.append(wire)
        store.store_object(request_key(digest), body)
        if missing == "already":
            # Prior market/prepared objects are not even opened by this named read.
            for key in (
                PREFIX + _FRI.isoformat() + ".json",
                SPLIT_CURRENT_KEY,
                CURRENT_PREPARED_US_FINANCIAL_KEY,
            ):
                store.store_object(key, b"old unrelated market bytes")
        before["checkpoint"] = read_sec_intake_current(store)
        before["requests"] = list(archive[0].starts) if archive else []
        before["fixed"] = {
            key: value.body
            for key, value in store.values.items()
            if key != SEC_INTAKE_CURRENT_KEY and not key.startswith(SEC_ORIGINAL_OBJECT_PREFIX)
        }
        before["writes"] = len(store.put_keys)
        get = store.get_verified_object

        def read(key, *, sha256, max_bytes, single_attempt=False):
            if key == request_key(digest):
                assert single_attempt
            return get(key, sha256=sha256, max_bytes=max_bytes)

        monkeypatch.setattr(store, "get_verified_object", read)

    code, report, calls, store = run(
        event="workflow_dispatch",
        assets=[_asset(1, "GOOG"), _asset(2, "ETF", "ARCA", tradable=False)],
        seed_sec=seed,
        sec_reply=lambda req, _: archive[0].request(req),
    )
    assert code == int(expected not in {"ready", "already_saved", "amendment_originals"})
    assert calls == []
    assert set(report) == {"sec_filings"}
    assert not any(
        key.startswith(PREFIX) or key in {SPLIT_CURRENT_KEY, CURRENT_PREPARED_US_FINANCIAL_KEY}
        for key in store.get_keys
    )
    assert report["sec_filings"]["research_latest"] == expected
    assert report["sec_filings"]["ready"] == int(expected == "ready")
    assert not any(value in json.dumps(report) for value in ("GOOG", _CIK, _ACC_A, digest))
    assert {
        key: value.body
        for key, value in store.values.items()
        if key != SEC_INTAKE_CURRENT_KEY and not key.startswith(SEC_ORIGINAL_OBJECT_PREFIX)
    } == before["fixed"]
    writes = store.put_keys[before["writes"] :]
    assert all(
        key == SEC_INTAKE_CURRENT_KEY or key.startswith(SEC_ORIGINAL_OBJECT_PREFIX)
        for key in writes
    )
    checkpoint = read_sec_intake_current(store)
    if expected in {"listing_unavailable", "already_saved"}:
        assert checkpoint == before["checkpoint"]
        assert not writes
        if archive:
            assert archive[0].starts[len(before["requests"]) :] == (
                [filing_fixture._SUBMISSIONS] if expected == "already_saved" else []
            )
    else:
        assert checkpoint.checkpoint.identity == before["checkpoint"].checkpoint.identity
        assert (
            checkpoint.checkpoint.scanned_through == before["checkpoint"].checkpoint.scanned_through
        )
        assert (
            checkpoint.checkpoint.last_daily_index
            == before["checkpoint"].checkpoint.last_daily_index
        )
        assert {
            cik: value for cik, value in checkpoint.checkpoint.issuers.items() if cik != _CIK
        } == {
            cik: value
            for cik, value in before["checkpoint"].checkpoint.issuers.items()
            if cik != _CIK
        }
        assert writes.count(SEC_INTAKE_CURRENT_KEY) == 1
    if missing in {"facts_row", "prior_index"} or expected in {"ready", "already_saved"}:
        assert ((_CIK, _ACC_A) in checkpoint.checkpoint.pending) == (
            missing in {"facts_row", "prior_index"}
        )
        primary, _ = read_retained_sec_filing(
            store,
            cik=_CIK,
            accession=_ACC_A,
            period_end=date(2026, 9, 30),
            cutoff=_MON_ORIGIN + timedelta(seconds=1),
        )
        assert primary.query.accession == _ACC_A
        assert primary.body == archive[0].primary_cover()


def test_named_original_reaches_l2_without_waiting_for_roster_submissions(target):
    store = _Store()
    cold = True

    class Archive(filing_fixture._ExpectedArchive):
        def request(self, request):
            if cold and str(request.url) == filing_fixture._SUBMISSIONS:
                return _whole(request, {}, status=503)
            return super().request(request)

    wire = Archive(
        store,
        target,
        preclose_recent=True,
        rows={_ACC_A: ("10-Q", _ACCEPTED, "2026-09-30", "quarter.htm"), _FY: _PRIOR_YEAR},
    )
    wire.facts_override = _companyfacts()
    assert wire.source.capture_identity(target, deadline=target.price_close_at) == "partial"
    assert _CIK not in read_sec_intake_current(store).checkpoint.identity.submissions
    cold = False
    named = USSecIdentityTarget(target.listing)
    result = wire.source.advance_periodic_filings(
        named, deadline=target.price_close_at, max_filings=1, research_listing=("XNAS", "GOOG")
    )
    assert result.research_latest == "ready"
    requests = list(wire.starts)
    financial = read_fixed_us_sec_financial(store, target, cutoff=target.price_close_at)
    assert financial is not None
    assert financial.sec.by_issuer[_CIK].periodic_accession == _ACC_A
    assert financial.sec.by_instrument["us:alpaca:class-c"].reported_ticker.issuer_cik == _CIK
    assert set(financial.operands_by_instrument) == {"us:alpaca:class-c"}
    assert wire.starts == requests


def test_named_request_does_not_resume_on_the_next_new_york_day(run, monkeypatch):
    monkeypatch.setenv("SEC_RESEARCH_REQUEST", "a" * 64)
    code, report, calls, _ = run(
        _MON_ORIGIN + timedelta(days=1),
        origin=_MON_ORIGIN,
        event="workflow_dispatch",
    )
    assert code == 1
    assert report == {"status": "failed", "reason": "run_origin_expired"}
    assert not calls


def test_scheduled_invocation_cannot_accept_a_named_request(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("invalid mode must not open a provider or store")

    monkeypatch.setattr(us_market_daily, "Boto3R2Store", forbidden)
    monkeypatch.setattr(us_market_daily, "alpaca_paper_credentials_from_env", forbidden)
    monkeypatch.setenv("SEC_RESEARCH_REQUEST", "a" * 64)
    with pytest.raises(SystemExit) as error:
        us_market_daily.main(["--event", "schedule", "--run-created-at", _MON_ORIGIN.isoformat()])
    assert error.value.code == 2


@pytest.mark.parametrize(
    ("case", "expected"),
    [
        ("complete", "updated"),
        ("same_clock", "conflict"),
        ("partial", "partial"),
        ("raw_changed", "split_mismatch"),
        ("future_split", "split_mismatch"),
        ("budget", "budget_exhausted"),
    ],
)
def test_manual_saved_prepare_replays_only_exact_retained_inputs(
    run, monkeypatch, capsys, case, expected
):
    # The ordinary default first acquires the real-shaped native originals and split.
    _use_native_sec_source(monkeypatch)
    archive = []
    code, report, _, store = run(
        assets=[_asset(1, "GOOG"), _asset(2, "ETF", "ARCA", tradable=False)],
        bars_reply=lambda req, _: _whole(req, _payload(("GOOG",))),
        identity_seen=_FRI_ORIGIN - timedelta(days=60),
        split_reply=_native_split_fixture([], expect_master=_MON, active_symbol="GOOG"),
        seed_sec=lambda stored: archive.append(_seed_received_sec_archive(stored)),
        sec_reply=lambda req, _: archive[0].request(req),
    )
    assert code == 0
    assert report["sec_prepared"] == "updated"
    prior_clock = _MON_ORIGIN
    prepared_key = CURRENT_PREPARED_US_FINANCIAL_KEY
    split_body = store.values[SPLIT_CURRENT_KEY].body
    pin = PreparedUSFinancialPin.from_split(
        decode_wire(split_body), sha256=sha256(split_body).hexdigest(), body=split_body
    )
    complete = read_fixed_us_sec_financial(store, pin.target, cutoff=prior_clock)
    assert complete is not None
    assert ":incomplete:" not in complete.reference
    # Set up a previous recipe on exactly the same saved input, not a new SEC receipt.
    prior_reference = re.sub(
        r":recipe:native-fiscal-v\d+$", ":recipe:native-fiscal-v33", complete.reference
    )
    assert prior_reference != complete.reference
    old = _with_finance_reference(complete, prior_reference)
    del store.values[prepared_key]
    assert (
        save_prepared_us_financial(
            store,
            prepare_us_financial(pin, old, prepared_at=prior_clock),
            before_write=lambda: True,
        )
        == "updated"
    )
    prior_body = store.values[prepared_key].body
    raw_key = PREFIX + _FRI.isoformat() + ".json"

    if case == "partial":
        missing = read_sec_intake_current(store).checkpoint.issuers[_CIK].filings[_ACC_A].cover
        del store.values[SEC_ORIGINAL_OBJECT_PREFIX + missing.body_sha256]
    elif case == "raw_changed":
        # Same session/scope/observation but not the previously admitted original bytes.
        store.store_object(raw_key, b" " + store.values[raw_key].body)
    elif case == "future_split":
        later = decode_wire(split_body).model_copy(
            update={"cutoff": prior_clock + timedelta(minutes=1)}
        )
        store.store_object(SPLIT_CURRENT_KEY, zstd.compress(later.model_dump_json().encode()))

    now = prior_clock if case == "same_clock" else prior_clock + timedelta(seconds=20)
    created = now - timedelta(minutes=81) if case == "budget" else now

    def forbidden(*args, **kwargs):
        pytest.fail("saved-only preparation must not construct any provider or acquisition")

    for name in (
        "alpaca_paper_credentials_from_env",
        "HTTPTransport",
        "USSecDailySource",
        "read_research_request",
        "run_us_market_daily",
    ):
        monkeypatch.setattr(us_market_daily, name, forbidden)
    monkeypatch.delenv("SEC_RESEARCH_REQUEST", raising=False)
    monkeypatch.setattr(us_market_daily, "_now", lambda: now)
    fixed = {key: item.body for key, item in store.values.items() if key != prepared_key}
    store.put_keys.clear()
    store.get_keys.clear()
    store.head_keys.clear()
    args = [
        "--scope",
        "prepare-saved",
        "--event",
        "workflow_dispatch",
        "--run-created-at",
        created.isoformat(),
    ]
    assert us_market_daily.main(args) == int(case != "complete")
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["scope"] == "prepare-saved"
    assert receipt["sec_prepared"] == expected
    assert {key: item.body for key, item in store.values.items() if key != prepared_key} == fixed
    assert not store.delete_keys
    if case == "complete":
        assert store.put_keys == [prepared_key]
        assert store.get_keys.count(SPLIT_CURRENT_KEY) == store.get_keys.count(raw_key) == 1
        _, digest, replayed = read_prepared_us_pair(store, cutoff=now)
        assert digest == pin.split_sha256
        assert replayed.reference == complete.reference
        assert replayed.sec.cutoff == now
        assert replayed.sec.price_session == complete.sec.price_session
        assert replayed.sec.by_issuer == complete.sec.by_issuer
        assert replayed.operands_by_instrument == complete.operands_by_instrument
        assert read_prepared_us_pair(store, cutoff=prior_clock) is None
        new_body = store.values[prepared_key].body
        store.put_keys.clear()
        store.get_keys.clear()
        assert us_market_daily.main(args) == 0
        assert json.loads(capsys.readouterr().out)["sec_prepared"] == "unchanged"
        assert not store.put_keys
        assert store.values[prepared_key].body == new_body

        # The same reference does not prove the original is still readable.
        cover = read_sec_intake_current(store).checkpoint.issuers[_CIK].filings[_ACC_A].cover
        cover_key = SEC_ORIGINAL_OBJECT_PREFIX + cover.body_sha256
        assert cover_key in store.get_keys
        del store.values[cover_key]
        store.get_keys.clear()
        assert us_market_daily.main(args) == 1
        assert json.loads(capsys.readouterr().out)["sec_prepared"] == "partial"
        assert cover_key in store.get_keys
        assert not store.put_keys
        assert store.values[prepared_key].body == new_body
    else:
        assert not store.put_keys
        assert store.values[prepared_key].body == prior_body
        if case == "budget":
            assert not store.get_keys
            assert not store.head_keys
        elif case in {"raw_changed", "future_split"}:
            assert SEC_INTAKE_CURRENT_KEY not in store.get_keys
            if case == "future_split":
                assert raw_key not in store.get_keys


@pytest.mark.parametrize("scope", ["prepare-saved", "acquire-sec-saved"])
@pytest.mark.parametrize(
    ("event", "named_request"), [("schedule", ""), ("workflow_dispatch", "named")]
)
def test_saved_scope_requires_manual_without_named_request(
    monkeypatch, event, named_request, scope
):
    def forbidden(*args, **kwargs):
        pytest.fail("invalid mode must not open a provider or store")

    monkeypatch.setattr(us_market_daily, "Boto3R2Store", forbidden)
    monkeypatch.setattr(us_market_daily, "alpaca_paper_credentials_from_env", forbidden)
    monkeypatch.setenv("SEC_RESEARCH_REQUEST", named_request)
    with pytest.raises(SystemExit) as error:
        us_market_daily.main(
            [
                "--scope",
                scope,
                "--event",
                event,
                "--run-created-at",
                _MON_ORIGIN.isoformat(),
            ]
        )
    assert error.value.code == 2


@pytest.mark.parametrize("case", ["matched", "missing", "budget", "denied"])
def test_manual_saved_sec_scope_advances_only_the_exact_saved_identity(run, monkeypatch, case):
    def forbidden(*args, **kwargs):
        pytest.fail("saved SEC intake must not acquire market inputs or prepare finance")

    for name in (
        "alpaca_paper_credentials_from_env",
        "run_us_market_daily",
        "run_us_saved_financial",
        "_prepare_sec_financial",
    ):
        monkeypatch.setattr(us_market_daily, name, forbidden)
    monkeypatch.delenv("SEC_RESEARCH_REQUEST", raising=False)
    _use_native_sec_source(monkeypatch)
    archive = []
    before = {}

    def seed(store):
        if case != "missing":
            wire = _seed_received_sec_archive(store)
            if case == "denied":
                wire.fail_cover = _ACC_A
                wire.fail_cover_status = 403
            archive.append(wire)
        # Existing unrelated inputs are deliberately unreadable. The saved SEC
        # route must not reopen, replace or prepare any of them.
        for key in (
            PREFIX + _FRI.isoformat() + ".json",
            SPLIT_CURRENT_KEY,
            CURRENT_PREPARED_US_FINANCIAL_KEY,
        ):
            store.store_object(key, b"unrelated market bytes")
        before["checkpoint"] = read_sec_intake_current(store)
        before["requests"] = list(archive[0].starts) if archive else []
        before["fixed"] = {
            key: value.body
            for key, value in store.values.items()
            if key != SEC_INTAKE_CURRENT_KEY and not key.startswith(SEC_ORIGINAL_OBJECT_PREFIX)
        }
        store.put_keys.clear()
        store.get_keys.clear()
        store.head_keys.clear()

    code, report, calls, store = run(
        event="workflow_dispatch",
        scope="acquire-sec-saved",
        origin=_MON_ORIGIN - timedelta(minutes=81) if case == "budget" else None,
        assets=[_asset(1, "GOOG"), _asset(2, "ETF", "ARCA", tradable=False)],
        seed_sec=seed,
        sec_reply=lambda req, _: archive[0].request(req) if archive else forbidden(req),
    )
    assert calls == []
    assert report["scope"] == "acquire-sec-saved"
    assert not any(
        key.startswith(PREFIX) or key in {SPLIT_CURRENT_KEY, CURRENT_PREPARED_US_FINANCIAL_KEY}
        for key in (*store.get_keys, *store.head_keys)
    )
    assert {
        key: value.body
        for key, value in store.values.items()
        if key != SEC_INTAKE_CURRENT_KEY and not key.startswith(SEC_ORIGINAL_OBJECT_PREFIX)
    } == before["fixed"]
    assert not store.delete_keys
    assert all(
        key == SEC_INTAKE_CURRENT_KEY or key.startswith(SEC_ORIGINAL_OBJECT_PREFIX)
        for key in store.put_keys
    )
    filings = report["sec_filings"]
    if case in {"matched", "denied"}:
        assert code == 0
        assert report["listing_session"] == _WED.isoformat()
        assert report["filing_budget_ms"] == 120_000
        assert set(report["elapsed_ms"]) == {"filing_acquisition"}
        assert filings["status"] == "checked"
        assert filings["attempted"] == 1
        assert filings["ready"] == int(case == "matched")
        after = read_sec_intake_current(store)
        assert after.checkpoint.identity == before["checkpoint"].checkpoint.identity
        if case == "denied":
            assert filings["cover_unavailable"] == 1
            assert (_CIK, _ACC_A) in after.checkpoint.pending
        else:
            assert after.checkpoint.issuers[_CIK].filings[_ACC_A].acquisition == "ready"
        requests = archive[0].starts[len(before["requests"]) :]
        assert SEC_TICKER_EXCHANGE_URL not in requests
        assert store.put_keys.count(SEC_INTAKE_CURRENT_KEY) == 1
    else:
        assert code == 1
        assert filings["status"] == (
            "budget_exhausted" if case == "budget" else "current_sec_identity_unavailable"
        )
        assert not store.put_keys
        assert read_sec_intake_current(store) == before["checkpoint"]
        if archive:
            assert archive[0].starts == before["requests"]
    assert not any(value in json.dumps(report) for value in ("GOOG", _CIK, _ACC_A))
