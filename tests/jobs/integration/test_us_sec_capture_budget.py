"""A bounded old-pointer retry must record captured originals, not acquire them every day."""

from datetime import timedelta

import pytest
from botocore.exceptions import ReadTimeoutError
from httpx2 import MockTransport
from tests.engine.data_collection.providers.test_sec_edgar_native import _Store
from tests.engine.machine_analysis.observations.financials import test_us_sec_inputs as fixture
from tests.jobs.integration.test_us_daily_handoff import _whole

from baibai_engine.data_collection.providers.sec_edgar import SEC_TICKER_EXCHANGE_URL
from baibai_engine.data_collection.providers.sec_edgar_native import (
    SEC_INTAKE_CURRENT_KEY,
    SEC_ORIGINAL_OBJECT_PREFIX,
    read_sec_intake_current,
)
from baibai_engine.storage.objects.r2 import LakeCASConflict, R2Error, R2OperationStopped
from baibai_jobs.integration.us_sec_daily import USSecDailyTarget
from baibai_jobs.integration.us_sec_source import USSecDailySource, USSecSourceConfig


def _capture_runs(symbols, store, clock):
    all_calls = []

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

    return run, all_calls


def test_a_short_cold_capture_window_seals_partial_identity_and_keeps_progress_next_day():
    count = 279
    symbols = {idx: f"S{idx:04d}" for idx in range(1, count + 1)}
    listings = {
        idx: ("XNAS", symbol, f"us:alpaca:fixture-{idx}") for idx, symbol in symbols.items()
    }
    # On Monday the new CIKs sort before Friday's retained originals.
    listing = fixture._master(listings=tuple(row for idx, row in listings.items() if idx >= 151))
    clock = [fixture._CLOSE - timedelta(minutes=8)]

    class Store(_Store):
        def head(self, key):
            clock[0] += timedelta(seconds=0.35)
            return super().head(key)

        def put_file(self, key, *args, **kwargs):
            clock[0] += timedelta(seconds=0.13)
            return super().put_file(key, *args, **kwargs)

    store = Store()

    run, all_calls = _capture_runs(symbols, store, clock)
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


@pytest.mark.parametrize(
    ("failure", "first_failed"),
    [
        ("lost", 7),
        ("lost", 1),
        ("forbidden", 7),
        ("quota", 7),
        ("unknown", 7),
        ("readback_401", 7),
        ("readback_403", 7),
        ("readback_429", 7),
        ("committed", 7),
        ("deadline", 7),
        ("checkpoint", 7),
        ("race", 7),
    ],
)
def test_identity_source_resumes_after_confirmed_issuer_prefix_only(failure, first_failed):
    symbols = {i: f"S{i:04d}" for i in range(1, 13)}
    listing = fixture._master(
        listings=tuple(("XNAS", symbol, f"us:alpaca:fixture-{i}") for i, symbol in symbols.items())
    )
    clock = [fixture._CLOSE - timedelta(minutes=8)]
    deadline = fixture._CLOSE
    writes = []

    class Store(_Store):
        def get_verified_object(self, key, **kwargs):
            if failure.startswith("readback_") and key == writes[-1]:
                raise R2Error("readback rejected", http_status=int(failure.split("_")[1]))
            return super().get_verified_object(key, **kwargs)

        def put_file(self, key, path, **kwargs):
            writes.append(key)
            if key.startswith(SEC_ORIGINAL_OBJECT_PREFIX) and calls[-1].endswith(
                f"/CIK{first_failed:010d}.json"
            ):
                if failure == "forbidden":
                    raise R2Error("denied", http_status=403)
                if failure == "quota":
                    raise R2OperationStopped("stopped", http_status=429)
                if failure == "unknown":
                    raise R2Error("no identified transport failure")
                if failure == "deadline":
                    clock[0] = deadline
                if failure == "committed":
                    super().put_file(key, path, **kwargs)
                raise R2Error("unconfirmed") from ReadTimeoutError(
                    endpoint_url="https://test.invalid"
                )
            if key == SEC_INTAKE_CURRENT_KEY:
                if failure == "checkpoint":
                    raise R2Error("cannot seal", http_status=503)
                if failure == "race":
                    raise LakeCASConflict("checkpoint changed")
            return super().put_file(key, path, **kwargs)

    store = Store()
    run, calls = _capture_runs(symbols, store, clock)
    if failure == "committed":  # The same stored bytes prove the lost acknowledgement.
        status, checkpoint, attempted = run(listing, deadline, fixture._CLOSE)
        assert (status, attempted) == ("updated", 13)
        assert len(checkpoint.checkpoint.identity.submissions) == len(symbols)
        assert len(writes) == len(set(writes))
        return
    if failure == "deadline":
        status, checkpoint, _ = run(listing, deadline, fixture._CLOSE)
        assert (status, checkpoint) == ("unavailable", None)
        assert SEC_INTAKE_CURRENT_KEY not in writes
        return
    if failure != "lost" or first_failed == 1:
        error = {"quota": R2OperationStopped, "race": LakeCASConflict}.get(failure, R2Error)
        with pytest.raises(error) as raised:
            run(listing, deadline, fixture._CLOSE)
        if failure.startswith("readback_"):
            assert raised.value.http_status == int(failure.split("_")[1])
            assert len(calls) == first_failed + 1  # Do not start another provider request.
        assert read_sec_intake_current(store) is None
        assert writes.count(SEC_INTAKE_CURRENT_KEY) == int(failure in {"checkpoint", "race"})
        return

    status, checkpoint, attempted = run(listing, deadline, fixture._CLOSE)
    assert (status, attempted) == ("partial", 8)  # Directory plus issuers 1 through 7.
    assert list(checkpoint.checkpoint.identity.submissions) == [f"{i:010d}" for i in range(1, 7)]
    assert writes.count(SEC_INTAKE_CURRENT_KEY) == 1
    with pytest.raises(R2Error):  # A repeat failure with no new progress is not another partial.
        run(listing, deadline, fixture._CLOSE)
    assert read_sec_intake_current(store) == checkpoint
    assert writes.count(SEC_INTAKE_CURRENT_KEY) == 1

    first_failed = 0
    status, checkpoint, attempted = run(listing, deadline, fixture._CLOSE)
    assert (status, attempted) == ("updated", 6)
    assert list(checkpoint.checkpoint.identity.submissions) == [f"{i:010d}" for i in symbols]
    assert [url.rsplit("/", 1)[1] for url in calls[-6:]] == [
        f"CIK{i:010d}.json" for i in range(7, 13)
    ]
