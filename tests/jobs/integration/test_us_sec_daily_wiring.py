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
from baibai_jobs.integration.us_sec_prepared import (
    PreparedUSFinancialPin,
    prepare_us_financial,
    save_prepared_us_financial,
)
from baibai_jobs.integration.us_split_wire import decode_wire
from baibai_jobs.integration.us_technical_publication import (
    previous_financial_reference,
    seed_us_publication,
)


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


@pytest.fixture
def prepared(capture):
    _, raw, source, _, _ = capture
    store = _Store()
    assert us_split_current.save_current_us_split(store, source, raw_day=raw) == "updated"
    split = store.values[us_split_current.SPLIT_CURRENT_KEY].body
    pin = PreparedUSFinancialPin.from_split(
        decode_wire(split), sha256=sha256(split).hexdigest(), body=split
    )
    evaluated = source.cutoff_at + timedelta(seconds=20)
    clock = evaluated + timedelta(seconds=7)
    finance = _saved_finance(pin.target, evaluated, available_at=evaluated - timedelta(seconds=4))
    return store, pin, finance, clock


def test_late_finance_reopens_the_same_split_once_for_research(prepared, tmp_path, monkeypatch):
    store, pin, finance, stamp = prepared
    key = us_split_current.SPLIT_CURRENT_KEY
    pair = prepare_us_financial(pin, finance, prepared_at=stamp)
    assert save_prepared_us_financial(store, pair, before_write=lambda: True) == "updated"

    # The evidence was evaluated by this freeze, but its packet was not ready yet.
    prior = us_split_current.read_current_us_technical(
        store, cutoff=finance.sec.cutoff, use_prepared_financial=True
    )
    assert prior is not None
    assert prior.financial is None
    before = tmp_path / "before.sqlite"
    assert (
        seed_us_publication(
            before, previous=None, ready=prior, source_key=key, cutoff=finance.sec.cutoff
        )
        == "published"
    )

    ready = us_split_current.read_current_us_technical(
        store, cutoff=stamp, previous_sha256=prior.sha256, use_prepared_financial=True
    )
    assert ready is not None
    assert ready.technical == prior.technical
    assert ready.financial == finance
    after = tmp_path / "after.sqlite"
    assert (
        seed_us_publication(after, previous=before, ready=ready, source_key=key, cutoff=stamp)
        == "published"
    )
    saved = read_publication(path=after, market="US")
    assert saved is not None
    assert saved.generation.evaluation_time == finance.sec.cutoff
    assert saved.generation.inputs["split"].descriptor["cutoff_at"] == pin.split_cutoff.isoformat()
    assert (
        saved.generation.inputs["financial"].descriptor["cutoff_at"]
        == finance.sec.cutoff.isoformat()
    )
    result = read_us_discovery_context(
        path=after,
        as_of=pin.target.price_session,
        known_at=saved.published_at,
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
            cutoff=stamp + timedelta(seconds=1),
            previous_sha256=ready.sha256,
            previous_financial_reference=previous_financial_reference(after),
            use_prepared_financial=True,
        )
        is None
    )
