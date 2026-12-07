"""A bounded old-pointer retry must record captured originals, not acquire them every day."""

from datetime import timedelta

from httpx2 import MockTransport
from tests.engine.data_collection.providers.test_sec_edgar_native import _Store
from tests.engine.machine_analysis.observations.financials import test_us_sec_inputs as fixture
from tests.jobs.integration.test_us_daily_handoff import _whole

from baibai_engine.data_collection.providers.sec_edgar import SEC_TICKER_EXCHANGE_URL
from baibai_engine.data_collection.providers.sec_edgar_native import (
    SEC_INTAKE_CURRENT_KEY,
    read_sec_intake_current,
)
from baibai_jobs.integration.us_sec_daily import USSecDailyTarget
from baibai_jobs.integration.us_sec_source import USSecDailySource, USSecSourceConfig


def test_a_short_cold_capture_window_seals_partial_identity_and_keeps_progress_next_day():
    count = 279
    symbols = {idx: f"S{idx:04d}" for idx in range(1, count + 1)}
    listings = {
        idx: ("XNAS", symbol, f"us:alpaca:fixture-{idx}") for idx, symbol in symbols.items()
    }
    # On Monday the new CIKs sort before Friday's retained originals.
    listing = fixture._master(listings=tuple(row for idx, row in listings.items() if idx >= 151))
    clock = [fixture._CLOSE - timedelta(minutes=8)]
    all_calls = []

    class Store(_Store):
        def head(self, key):
            clock[0] += timedelta(seconds=0.35)
            return super().head(key)

        def put_file(self, key, *args, **kwargs):
            clock[0] += timedelta(seconds=0.13)
            return super().put_file(key, *args, **kwargs)

    store = Store()

    def wait(seconds):
        clock[0] += timedelta(seconds=seconds)

    def provider(request):
        url = str(request.url)
        all_calls.append(url)
        wait(0.17)
        if url == SEC_TICKER_EXCHANGE_URL:
            return _whole(
                request,
                {
                    "fields": ["cik", "name", "ticker", "exchange"],
                    "data": [
                        [idx, f"Issuer {idx}", symbol, "Nasdaq"] for idx, symbol in symbols.items()
                    ],
                },
            )
        idx = int(url.rsplit("/CIK", 1)[-1].split(".")[0])
        return _whole(
            request,
            {
                "cik": idx,
                "tickers": [symbols[idx]],
                "exchanges": ["Nasdaq"],
                "filings": {
                    "files": [],
                    "recent": {"accessionNumber": [], "form": [], "acceptanceDateTime": []},
                },
            },
        )

    def run(daily_listing, deadline, close):
        source = USSecDailySource(
            store,
            USSecSourceConfig(contact_email="team@baibai.test"),
            MockTransport(provider),
            clock=lambda: clock[0],
            wait=wait,
            monotonic_clock=lambda: clock[0].timestamp(),
        )
        before_count = len(all_calls)
        status = source.capture_identity(USSecDailyTarget(daily_listing, close), deadline=deadline)
        saved = read_sec_intake_current(store)
        calls = len(all_calls) - before_count
        return status, saved, calls

    first = run(listing, clock[0] + timedelta(seconds=90), fixture._CLOSE)
    offset = timedelta(days=3)
    later = fixture._CLOSE + offset
    clock[0] = later - timedelta(minutes=8)
    monday = fixture._master(
        listings=tuple(row for idx, row in listings.items() if idx != 151),
        session=listing.slice.session + offset,
        received=clock[0] - timedelta(minutes=1),
    )
    second = run(monday, clock[0] + timedelta(seconds=90), later)
    assert first[0] == "partial"
    assert first[1] is not None
    assert second[0] == "partial"
    assert second[1] is not None
    prior_refs = first[1].checkpoint.identity.submissions
    reused_refs = second[1].checkpoint.identity.submissions
    assert 1 < len(prior_refs) < len(reused_refs) < count
    removed = "0000000151"
    assert removed in prior_refs
    assert removed not in reused_refs
    assert all(reused_refs.get(cik) == ref for cik, ref in prior_refs.items() if cik != removed)
    assert second[2] + len(prior_refs) < count
    assert second[1].checkpoint.identity.listing_session == monday.slice.session
    assert second[1].checkpoint.identity != first[1].checkpoint.identity
    third = run(monday, clock[0] + timedelta(seconds=90), later)
    assert third[1].checkpoint.identity.submissions.keys() > reused_refs.keys()
    assert all_calls.count(SEC_TICKER_EXCHANGE_URL) == 2
    submissions = [url for url in all_calls if url != SEC_TICKER_EXCHANGE_URL]
    assert len(submissions) == len(set(submissions))
    assert store.put_keys.count(SEC_INTAKE_CURRENT_KEY) == 3
