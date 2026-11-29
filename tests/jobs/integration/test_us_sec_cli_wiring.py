"""Keep opt-in SEC acquisition in the US entry point and its own bounded window."""

from __future__ import annotations

import json
from datetime import date, timedelta
from types import SimpleNamespace

import pytest
from compression import zstd
from tests.jobs.integration.test_alpaca_research_scope import _asset
from tests.jobs.integration.test_us_daily_handoff import _whole
from tests.jobs.integration.test_us_daily_prices import _payload
from tests.jobs.integration.test_us_market_daily import (
    _FRI,
    _FRI_ORIGIN,
    _MON,
    _MON_ORIGIN,
    _SHORT_CLOSE,
    _native_split_fixture,
)
from tests.jobs.integration.test_us_market_daily import run as run
from tests.jobs.integration.test_us_sec_filing_acquisition import (
    _ACC_A,
    _ACCEPTED,
    _CIK,
    _FACTS,
    _FY,
    _PRIOR_YEAR,
    _native,
)

from baibai_engine.data_collection.providers.alpaca_sip_native import read_alpaca_sip_day
from baibai_engine.storage.objects.r2 import R2OperationStopped
from baibai_jobs.integration import us_market_daily
from baibai_jobs.integration.listing_master_current import read_current_listing_master
from baibai_jobs.integration.us_sec_daily import USSecDailyTarget
from baibai_jobs.integration.us_sec_prepared import CURRENT_PREPARED_US_FINANCIAL_KEY
from baibai_jobs.integration.us_split_current import (
    SPLIT_CURRENT_KEY,
    read_current_us_technical,
)
from baibai_jobs.integration.us_split_wire import decode_wire

_CONTACT = "sec-agent@example.test"


@pytest.fixture
def configured(monkeypatch):
    calls = []
    monkeypatch.setenv("SEC_CONTACT_EMAIL", _CONTACT)

    class Source:
        def __init__(self, store, config, transport, *, clock):
            assert config.contact_email == _CONTACT
            self.store = store

        def capture_identity(self, target, *, deadline):
            assert target.listing == read_current_listing_master(self.store)["US"]
            calls.append(("identity", target, deadline))
            return "partial"

        def advance_periodic_filings(self, target, *, deadline, max_filings):
            current = read_current_listing_master(self.store)["US"]
            saved = read_alpaca_sip_day(self.store, session=_FRI)
            assert current.slice.session == _MON
            assert saved is not None
            assert target.listing.slice.session == saved.day.session == _FRI
            assert target.price_close_at == saved.day.closed_at == _SHORT_CLOSE
            assert target.listing != current
            assert max_filings == us_market_daily._SEC_FILINGS_LIMIT > 0
            calls.append(("filings", target, deadline))

            def preclose_identity(*, listing_session, listing_sha256, price_close_at):
                assert listing_session == _FRI
                assert listing_sha256 == target.listing_sha256
                assert price_close_at == _SHORT_CLOSE
                return object()

            return SimpleNamespace(
                checkpoint=SimpleNamespace(
                    checkpoint=SimpleNamespace(preclose_identity=preclose_identity)
                ),
                outcomes={("fixture-private-issuer", "fixture-private-accession"): "ready"},
            )

    monkeypatch.setattr(us_market_daily, "USSecDailySource", Source)
    return calls, Source


def test_sec_cli_gives_current_identity_and_prior_sip_filings_separate_budgets(run, configured):
    calls, _ = configured
    code, report, alpaca, _ = run(quoted=("AAPL",))
    assert code == 0
    assert alpaca == ["/v2/calendar", "/v2/stocks/bars", "/v2/assets"]
    (identity_step, identity, identity_by), (filing_step, filings, filings_by) = calls
    assert (identity_step, filing_step) == ("identity", "filings")
    assert identity.listing.slice.session == _MON
    assert filings.listing.slice.session == _FRI
    assert _MON_ORIGIN < identity_by < filings_by <= _MON_ORIGIN + timedelta(minutes=15)
    assert filings_by - identity_by >= timedelta(minutes=5)
    assert report["sec_identity"] == "partial"
    assert report["sec_filings"] == {
        "status": "checked",
        "attempted": 1,
        "ready": 1,
    }
    assert all(x not in json.dumps(report) for x in (_CONTACT, "fixture-private"))


def test_sec_cli_reserves_the_remaining_three_minutes_for_filings(run, configured):
    calls, _ = configured
    code, report, _, _ = run(
        origin=_MON_ORIGIN - timedelta(minutes=77), event="workflow_dispatch", quoted=("AAPL",)
    )
    assert code == 0
    assert report["sec_identity"] == "capture_window_closed"
    assert len(calls) == 1
    name, _, deadline = calls[0]
    assert name == "filings"
    assert deadline == _MON_ORIGIN + timedelta(minutes=3)


def test_filing_acquisition_does_not_substitute_today_for_missing_prior_pin(run, configured):
    calls, _ = configured
    code, report, _, _ = run(received_at=None)
    assert code == 1
    assert report["sip_prices"]["status"] == "preclose_master_unavailable"
    assert report["sec_filings"] == {"status": "raw_unavailable"}
    assert [name for name, *_ in calls] == ["identity"]


def test_missing_prior_pin_leaves_remaining_time_for_new_identity(run, configured):
    calls, _ = configured
    code, report, _, _ = run(
        received_at=None, origin=_MON_ORIGIN - timedelta(minutes=77), event="workflow_dispatch"
    )
    assert code == 1  # Prior SIP day is still explicitly unavailable.
    assert report["sec_identity"] == "partial"
    assert report["sec_filings"] == {"status": "raw_unavailable"}
    [(name, target, deadline)] = calls
    assert name == "identity"
    assert target.listing.slice.session == _MON
    assert deadline == _MON_ORIGIN + timedelta(minutes=3)


def test_explicit_sec_stop_prevents_further_intake(run, configured, monkeypatch):
    _, source = configured

    def reject(*_args, **_kwargs):
        raise R2OperationStopped("fixture-private")

    def no_further_provider_requests(*_args, **_kwargs):
        pytest.fail("cannot continue after R2 rejection stop")

    monkeypatch.setattr(source, "capture_identity", reject)
    monkeypatch.setattr(source, "advance_periodic_filings", no_further_provider_requests)
    code, report, _, _ = run()
    assert code == 1
    assert report["sip_prices"]["status"] == "saved"
    assert report["listing_master"]["status"] == "updated"
    assert report["sec_identity"] == "unavailable:R2OperationStopped"
    assert report["sec_filings"] == {"status": "unavailable:R2OperationStopped"}
    assert report["sec_prepared"] == "unavailable:R2OperationStopped"


@pytest.mark.parametrize("contact", [None, "  ", "fixture-private-invalid"])
def test_sec_contact_blank_or_invalid_never_creates_a_source(run, contact, monkeypatch):
    if contact is None:
        monkeypatch.delenv("SEC_CONTACT_EMAIL", raising=False)
    else:
        monkeypatch.setenv("SEC_CONTACT_EMAIL", contact)

    def no_source(*_args, **_kwargs):
        pytest.fail("no provider source is permitted without an intentional valid contact")

    monkeypatch.setattr(us_market_daily, "USSecDailySource", no_source)
    code, report, _, _ = run()
    assert code == 0
    assert report["sip_prices"]["status"] == "saved"
    assert "sec_identity" not in report
    assert "sec_filings" not in report
    assert "sec_prepared" not in report
    if contact == "fixture-private-invalid":
        assert report["sec_configuration"] == "invalid_contact"
        assert contact not in json.dumps(report)
    else:
        assert report["sec_configuration"] == "not_configured"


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


@pytest.mark.parametrize(
    ("injected", "expected_status", "expected_code"),
    [
        (None, "updated", 0),
        ("optional_read_error", "unavailable:OSError", 0),
        ("explicit_stop", "unavailable:R2OperationStopped", 1),
        ("deadline", "budget_exhausted", 0),
        ("raw_scope_changed", "split_mismatch", 0),
    ],
)
def test_existing_cli_prepares_one_private_packet_after_native_split_and_sec_filings(
    run, monkeypatch, injected, expected_status, expected_code
):
    # No hand-authored preparation or L2 fixture: the earlier roster, native
    # split, EDGAR archives, CompanyFacts and packet all travel their owners.
    monkeypatch.setenv("SEC_CONTACT_EMAIL", "team@baibai.test")
    clock = [_MON_ORIGIN]
    archive = []

    def seed(store):
        friday = read_current_listing_master(store)["US"]
        previous = USSecDailyTarget(friday, _SHORT_CLOSE)
        wire = _native(
            store,
            previous,
            rows={
                _ACC_A: ("10-Q", _ACCEPTED, "2026-09-30", "quarter.htm"),
                _FY: _PRIOR_YEAR,
            },
            indexed=(_ACC_A,),
            preclose_recent=True,
        )
        wire.facts_override = _companyfacts()
        archive.append(wire)
        get = store.get_checked_object

        def read(key, **kwargs):
            if key == CURRENT_PREPARED_US_FINANCIAL_KEY:
                if injected == "optional_read_error":
                    raise OSError("opaque transient failure")
                if injected == "explicit_stop":
                    raise R2OperationStopped("opaque explicit stop")
                if injected == "deadline":
                    clock[0] += timedelta(minutes=15)
            return get(key, **kwargs)

        monkeypatch.setattr(store, "get_checked_object", read)

    def sec_reply(request, store):
        assert SPLIT_CURRENT_KEY in store.values
        assert CURRENT_PREPARED_US_FINANCIAL_KEY not in store.values
        if injected == "raw_scope_changed" and str(request.url) == _FACTS:
            split = decode_wire(store.values[SPLIT_CURRENT_KEY].body)
            wrong = split.model_copy(update={"raw_scope_sha256": "f" * 64})
            store.store_object(SPLIT_CURRENT_KEY, zstd.compress(wrong.model_dump_json().encode()))
        return archive[0].request(request)

    code, report, _, store = run(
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
    assert report["sec_filings"] == {"status": "checked", "attempted": 1, "ready": 1}
    assert report["sec_prepared"] == expected_status
    if injected is not None:
        assert CURRENT_PREPARED_US_FINANCIAL_KEY not in store.values
        if injected == "optional_read_error":
            # Do not require today's aliases to impersonate the last closed roster.
            # Nothing rereads or rewrites SIP: reopen its exact existing split pin.
            injected = None
            retry = _MON_ORIGIN + timedelta(minutes=16)
            before = store.put_keys.copy()
            code, report, calls, _ = run(
                retry, received_at=None, event="workflow_dispatch", sec_reply=sec_reply
            )
            assert code == 0
            assert calls == ["/v2/calendar"]
            assert report["sip_prices"]["status"] == "already_saved"
            assert report["split_technical"] == "preclose_master_unavailable"
            assert report["sec_prepared"] == "updated"
            assert store.put_keys == [*before, CURRENT_PREPARED_US_FINANCIAL_KEY]
            recovered = read_current_us_technical(store, cutoff=retry, use_prepared_financial=True)
            assert recovered is not None
            assert recovered.technical.price_session == _FRI
            assert recovered.financial.sec.cutoff == retry
        return

    assert store.put_keys.count(CURRENT_PREPARED_US_FINANCIAL_KEY) == 1
    assert store.put_keys[-1] == CURRENT_PREPARED_US_FINANCIAL_KEY
    ready = read_current_us_technical(
        store, cutoff=_MON_ORIGIN + timedelta(seconds=1), use_prepared_financial=True
    )
    assert ready is not None
    assert ready.technical.listing_session == ready.technical.price_session == _FRI
    assert ready.financial is not None
    assert ready.financial.sec.cutoff == _MON_ORIGIN
    assert ready.financial.sec.by_issuer[_CIK].periodic_period_end == date(2026, 9, 30)
    (fund,) = ready.financial.operands_by_instrument.values()
    assert fund.equity.amount_usd == 80
    assert fund.annual.amount_usd == 140
