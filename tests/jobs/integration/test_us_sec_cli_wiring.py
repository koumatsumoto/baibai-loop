"""Keep opt-in SEC acquisition in the US entry point and its own bounded window."""

from __future__ import annotations

import json
from datetime import timedelta
from types import SimpleNamespace

import pytest
from tests.jobs.integration.test_us_market_daily import _FRI, _MON, _MON_ORIGIN, _SHORT_CLOSE
from tests.jobs.integration.test_us_market_daily import run as run

from baibai_engine.data_collection.providers.alpaca_sip_native import read_alpaca_sip_day
from baibai_engine.storage.objects.r2 import R2OperationStopped
from baibai_jobs.integration import us_market_daily
from baibai_jobs.integration.listing_master_current import read_current_listing_master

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
    if contact == "fixture-private-invalid":
        assert report["sec_configuration"] == "invalid_contact"
        assert contact not in json.dumps(report)
    else:
        assert "sec_configuration" not in report
