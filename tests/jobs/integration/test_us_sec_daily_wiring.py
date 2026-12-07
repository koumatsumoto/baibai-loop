"""Replay the ordinary US daily and saved split with both evidence clocks."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from json import dumps, loads

import pytest
from tests.engine.machine_analysis.observations.financials import test_us_sec_inputs as sec_fixture
from tests.jobs.integration.test_listing_master_current import _Store
from tests.jobs.integration.test_us_market_daily import (
    _FRI,
    _FRI_ORIGIN,
    _MON,
    _MON_ORIGIN,
    _native_split_fixture,
)
from tests.jobs.integration.test_us_market_daily import run as run
from tests.jobs.integration.test_us_split_starter import capture as capture

from baibai_engine.data_collection.providers.alpaca_sip_native import read_alpaca_sip_day
from baibai_engine.investment_judgment.workflow.us_selection_context import (
    read_us_discovery_context,
)
from baibai_engine.machine_analysis.observations.financials.us_sec_inputs import (
    bind_us_sec_inputs,
    match_sec_directory,
)
from baibai_engine.machine_analysis.observations.stocks.listing_master_file import (
    decode_current_listing_master,
)
from baibai_engine.machine_analysis.screening import selection_store
from baibai_engine.machine_analysis.screening.policies.us_financial_discovery import (
    USQuarterEndEquity,
)
from baibai_engine.machine_analysis.screening.selection_query import read_publication
from baibai_engine.machine_analysis.screening.us_financial_projection import (
    USFinancialOperands,
    USFinancialPublicationInput,
)
from baibai_engine.storage.objects.r2 import R2OperationStopped
from baibai_jobs.integration import us_split_current
from baibai_jobs.integration.listing_master_current import read_current_listing_master
from baibai_jobs.integration.us_technical_publication import seed_us_publication


def test_existing_daily_captures_current_identity_after_prior_raw_census_and_split(run):
    errors = []
    observed = []
    seen = []

    def answer_split(request, store):
        seen.append(store)
        return _native_split_fixture(errors, expect_master=_MON)(request, store)

    def capture_now(target, *, deadline):
        store = seen[-1]
        assert us_split_current.SPLIT_CURRENT_KEY in store.values
        assert read_alpaca_sip_day(store, session=_FRI) is not None
        assert target.listing == read_current_listing_master(store)["US"]
        assert target.listing.slice.session == _MON
        assert _MON_ORIGIN < deadline < datetime(2026, 12, 1, 5, tzinfo=UTC)
        observed.append(target.listing_sha256)
        return "updated"

    code, report, requests, _ = run(
        quoted=("AAPL",),
        identity_seen=_FRI_ORIGIN - timedelta(days=60),
        split_reply=answer_split,
        capture_sec_identity=capture_now,
    )
    assert code == 0
    assert report["split_technical"] == "updated"
    assert report["sec_identity"] == "updated"
    assert len(observed) == 1
    assert requests == ["/v2/calendar", "/v2/assets", "/v2/stocks/bars"]


@pytest.mark.parametrize(
    ("stamp", "close_after_assets", "expected"),
    [
        (_FRI_ORIGIN + timedelta(days=1), None, "market_closed"),
        (_MON_ORIGIN, datetime(2026, 11, 30, 21, tzinfo=UTC), "capture_window_closed"),
    ],
)
def test_market_closed_or_late_census_cannot_start_a_new_identity_capture(
    run, stamp, close_after_assets, expected
):
    def no_capture(*_, **__):
        pytest.fail("cannot capture against a closed current identity window")

    _, report, _, _ = run(
        stamp, close_after_assets=close_after_assets, capture_sec_identity=no_capture
    )
    assert report["sec_identity"] == expected


def test_optional_sec_source_failure_leaves_sip_and_census_success_intact(run):
    def unavailable(*_, **__):
        raise OSError("avoid relaying credentials or provider body")

    code, report, _, _ = run(capture_sec_identity=unavailable)
    assert code == 0
    assert report["sip_prices"]["status"] == "saved"
    assert report["listing_master"]["status"] == "updated"
    assert report["sec_identity"] == "unavailable:OSError"


def test_explicit_sec_stop_fails_us_job_without_erasing_finished_stages(run):
    def stop(*_, **__):
        raise R2OperationStopped("explicit configured stop")

    code, report, _, _ = run(capture_sec_identity=stop)
    assert code == 1
    assert report["sip_prices"]["status"] == "saved"
    assert report["listing_master"]["status"] == "updated"
    assert report["sec_identity"] == "unavailable:R2OperationStopped"


def _saved_finance(target, cutoff, *, symbol="BRK.B", venue="NYSE", available_at=None):
    # SEC identity and CompanyFacts are independently received by evaluation.
    available_at = available_at or cutoff
    identity = max(target.price_close_at - timedelta(minutes=2), target.listing.received_at)
    cik = sec_fixture._CIK
    filing = sec_fixture._filing(received=available_at)
    raw_facts = loads(filing.capture.body)
    gaap = raw_facts["facts"]["us-gaap"]
    sales = gaap["Revenues"]["units"]["USD"]
    gaap["OperatingIncomeLoss"] = {
        "units": {
            "USD": [{**point, "val": value} for point, value in zip(sales, (30, 10), strict=True)]
        }
    }
    raw = dumps(raw_facts).encode()
    filing = replace(
        filing, capture=replace(filing.capture, body=raw, body_sha256=sha256(raw).hexdigest())
    )
    sec = bind_us_sec_inputs(
        match_sec_directory(
            target.listing,
            sec_fixture._directory([[int(cik), "Fixture Inc.", symbol, venue]], at=identity),
            cutoff=cutoff,
        ),
        price_session=target.price_session,
        price_close_at=target.price_close_at,
        submissions=[(cik, sec_fixture._submissions(symbol, venue=venue, at=identity))],
        filings={cik: filing},
    )
    reference = f"fixture:fixed-receipt-set-{available_at <= cutoff}"
    operands = {
        instrument_id: USFinancialOperands(
            issuer_cik=cik,
            reference=reference,
            available_at=available_at,
            common_stock=True,
            operating_margin_applicable=True,
            equity=USQuarterEndEquity(
                cik, filing.filing.accession, filing.report_end, Decimal(500)
            ),
        )
        for instrument_id in sec.by_instrument
    }
    return USFinancialPublicationInput(reference, sec, operands)


def _with_finance_reference(finance: USFinancialPublicationInput, reference: str):
    # Change the complete fixed source identity, not just the prepared packet label.
    return replace(
        finance,
        reference=reference,
        operands_by_instrument={
            instrument: replace(operand, reference=reference)
            for instrument, operand in finance.operands_by_instrument.items()
        },
    )


def test_same_split_can_add_later_financial_receipts_and_then_remain_unchanged(
    capture,
    tmp_path,
    monkeypatch,
):
    _, raw, source, *_ = capture
    source_listing_session = decode_current_listing_master(source.listing_bytes)["US"].slice.session
    store = _Store()
    assert us_split_current.save_current_us_split(store, source, raw_day=raw) == "updated"
    prior = us_split_current.read_current_us_technical(store, cutoff=source.cutoff_at)
    assert prior is not None
    cutoff = source.cutoff_at + timedelta(seconds=10)
    captured_at = cutoff - timedelta(seconds=1)
    published_at = cutoff + timedelta(seconds=1)

    class PublicationClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return published_at.astimezone(tz)

    monkeypatch.setattr(selection_store, "datetime", PublicationClock)

    def read_sec(target, *, cutoff, previous_reference):
        assert target.listing.slice.session == source_listing_session
        assert target.price_session == _FRI
        assert target.price_close_at == raw.day.closed_at
        if previous_reference is not None:
            assert previous_reference == "fixture:fixed-receipt-set-True"
            return None
        return _saved_finance(target, cutoff, available_at=captured_at)

    def seed(path, ready, previous=None):
        return seed_us_publication(
            path,
            previous=previous,
            ready=ready,
            source_key=us_split_current.SPLIT_CURRENT_KEY,
            cutoff=cutoff,
        )

    prior_db = tmp_path / "prior.sqlite"
    assert seed(prior_db, prior) == "published"
    no_new = us_split_current.read_current_us_technical(
        store, cutoff=source.cutoff_at, previous_sha256=prior.sha256, read_financial=read_sec
    )
    assert no_new is not None
    assert not no_new.financial.sec.by_issuer[sec_fixture._CIK].periodic_accession
    new = us_split_current.read_current_us_technical(
        store,
        cutoff=cutoff,
        previous_sha256=prior.sha256,
        read_financial=read_sec,
    )
    assert new is not None
    assert new.technical == prior.technical
    assert new.financial.sec.cutoff == cutoff
    updated = tmp_path / "updated.sqlite"
    assert seed(updated, new, previous=prior_db) == "published"
    saved = read_publication(path=updated, market="US")
    assert saved.generation.evaluation_time == cutoff
    assert saved.generation.inputs["split"].descriptor["cutoff_at"] == source.cutoff_at.isoformat()
    assert saved.generation.inputs["financial"].descriptor["cutoff_at"] == cutoff.isoformat()
    result = read_us_discovery_context(
        path=updated,
        as_of=_FRI,
        known_at=published_at,
        generation_id=None,
        selection_id=None,
        page=0,
        question="operating_recovery",
    )
    (member,) = result["candidates"]
    assert member["symbol"] == "BRK.B"
    assert member["technical_model"] is None

    def not_again(*_, **__):
        pytest.fail("same sealed sources must not trigger another whole-universe replay")

    monkeypatch.setattr(us_split_current, "replay_us_split_starter", not_again)
    assert (
        us_split_current.read_current_us_technical(
            store,
            cutoff=cutoff + timedelta(seconds=1),
            previous_sha256=prior.sha256,
            previous_financial_reference=new.financial.reference,
            read_financial=read_sec,
        )
        is None
    )


@pytest.mark.parametrize("field", ["price_close_at", "cutoff"])
def test_split_intake_cannot_change_observed_close_or_evaluation_clock(capture, field):
    _, raw, source, *_ = capture
    store = _Store()
    assert us_split_current.save_current_us_split(store, source, raw_day=raw) == "updated"

    def wrong(target, *, cutoff, previous_reference):
        candidate = _saved_finance(target, cutoff)
        changed = getattr(candidate.sec, field) + timedelta(seconds=1)
        return replace(candidate, sec=replace(candidate.sec, **{field: changed}))

    checked = us_split_current.read_current_us_technical(
        store, cutoff=source.cutoff_at, read_financial=wrong
    )
    assert checked is not None
    assert checked.financial is None
    assert checked.technical.candidate_targets()


def test_optional_read_must_honor_the_existing_explicit_r2_stop(capture):
    _, raw, source, *_ = capture
    store = _Store()
    assert us_split_current.save_current_us_split(store, source, raw_day=raw) == "updated"

    def stop(target, *, cutoff, previous_reference):
        raise R2OperationStopped("explicit R2 stop")

    with pytest.raises(R2OperationStopped):
        us_split_current.read_current_us_technical(
            store, cutoff=source.cutoff_at, read_financial=stop
        )
