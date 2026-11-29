"""The existing SEC source settles a bounded queue from immutable original responses."""

from datetime import date, timedelta
from hashlib import sha256
from urllib.parse import urlsplit

import pytest
from httpx2 import ByteStream, MockTransport, Response
from tests.engine.data_collection.providers.test_sec_edgar_native import _Store
from tests.engine.machine_analysis.observations.financials import test_sec_filing_cover as cover
from tests.engine.machine_analysis.observations.financials import test_us_sec_inputs as sec
from tests.jobs.integration.test_us_daily_handoff import _whole
from tests.jobs.integration.test_us_sec_source import target as target

from baibai_engine.data_collection.providers.sec_daily_directory import SecIndexQuarter
from baibai_engine.data_collection.providers.sec_daily_index import sec_daily_index_url
from baibai_engine.data_collection.providers.sec_edgar import (
    SEC_TICKER_EXCHANGE_URL,
    SecEdgarQuery,
    read_sec_periodic_submission,
)
from baibai_engine.data_collection.providers.sec_edgar_native import (
    SEC_INTAKE_CURRENT_KEY,
    read_sec_intake_current,
    read_sec_original,
)
from baibai_engine.data_collection.providers.sec_filing_archive import SecFilingDocumentQuery
from baibai_jobs.integration.us_sec_source import (
    USSecDailySource,
    USSecSourceConfig,
    read_saved_sec_json,
)

_CIK = sec._CIK
_FILING_DAY = date(2026, 11, 25)
_ACC_A = f"{_CIK}-26-000011"
_ACC_B = f"{_CIK}-26-000012"
_ACCEPTED = "2026-11-25T16:00:00Z"
_ACCEPTED_2 = "2026-11-25T17:00:00Z"
_SUBMISSIONS = SecEdgarQuery("submissions", _CIK).url
_FACTS = SecEdgarQuery("companyfacts", _CIK).url
_QUARTER = SecIndexQuarter.for_day(_FILING_DAY)


def _text(request, body, *, media="text/html"):
    return Response(
        200,
        request=request,
        stream=ByteStream(body),
        headers={"Content-Type": media, "Content-Length": str(len(body))},
    )


class _ExpectedArchive:
    def __init__(self, store, target, *, rows=None):
        self.rows = rows or {
            _ACC_A: ("10-Q", _ACCEPTED, "2026-09-30", "quarter.htm"),
            _ACC_B: ("10-K", _ACCEPTED_2, "2025-12-31", "annual.htm"),
        }
        self.ready_facts = True
        self.bad_end = None
        self.fail_cover = None
        self.bad_cover = None
        self.store = store
        self.clock = target.price_close_at - timedelta(minutes=20)
        self.starts = []
        self.times = []
        self.source = USSecDailySource(
            store,
            USSecSourceConfig(contact_email="team@baibai.test"),
            MockTransport(self.request),
            clock=lambda: self.clock,
            wait=self.wait,
            monotonic_clock=lambda: self.clock.timestamp(),
        )

    def wait(self, seconds):
        self.clock += timedelta(seconds=seconds)

    def request(self, request):
        url = str(request.url)
        self.starts.append(url)
        self.times.append(self.clock)
        assert request.method == "GET"
        assert request.headers["user-agent"] == "Baibai Loop team@baibai.test"
        assert "authorization" not in request.headers
        if url == SEC_TICKER_EXCHANGE_URL:
            return _whole(
                request,
                {
                    "fields": ["cik", "name", "ticker", "exchange"],
                    "data": sec._ALPHABET,
                },
            )
        if url == _QUARTER.directory_url:
            return _whole(
                request,
                {
                    "directory": {"name": _QUARTER.path, "item": [{"name": "master.20261125.idx"}]},
                },
            )
        if url == sec_daily_index_url(_FILING_DAY):
            rows = [
                f"1652044|Issuer|{form}|{_FILING_DAY}|edgar/data/1652044/{accession}.txt\n"
                for accession, (form, _, _, _) in self.rows.items()
            ]
            raw = (
                "Description: Master Index\nLast Data Received: November 25, 2026\n"
                "CIK|Company Name|Form Type|Date Filed|Filename\n--------------\n" + "".join(rows)
            ).encode()
            return _text(request, raw, media="text/plain")
        if url == _SUBMISSIONS:
            rows = self.rows if self.starts.count(_SUBMISSIONS) > 1 else {}
            columns = list(rows.values())
            return _whole(
                request,
                {
                    "cik": int(_CIK),
                    "tickers": ["GOOG", "GOOGL"],
                    "exchanges": ["Nasdaq"],
                    "filings": {
                        "files": [],
                        "recent": {
                            "accessionNumber": list(rows),
                            "form": [row[0] for row in columns],
                            "acceptanceDateTime": [row[1] for row in columns],
                            "reportDate": [row[2] for row in columns],
                            "primaryDocument": [row[3] for row in columns],
                        },
                    },
                },
            )
        if url == _FACTS:
            items = [
                {
                    "accn": accession,
                    "end": end if self.ready_facts else "2020-12-31",
                    "form": form,
                    "val": 80,
                }
                for accession, (form, _, end, _) in self.rows.items()
            ]
            return _whole(
                request,
                {
                    "cik": int(_CIK),
                    "facts": {
                        "us-gaap": {
                            "StockholdersEquity": {"units": {"USD": items}},
                        }
                    },
                },
            )
        for accession, (_, _, end, primary) in self.rows.items():
            index = SecFilingDocumentQuery(_CIK, accession).url
            if url == index:
                return _text(request, self.index(accession, end))
            expected = index.rsplit("/", 1)[0] + "/" + primary
            if url == expected:
                if accession == self.fail_cover:
                    return _whole(request, {}, status=404)
                if accession == self.bad_cover:
                    return _text(request, b"<html><body>Generic Landing Page</body></html>")
                return _text(request, self.primary_cover())
        pytest.fail("unexpected SEC request outside the native index and submission coordinates")

    def index(self, accession, end):
        if self.bad_end == accession:
            end = "2020-12-31"
        return (
            f"<html><head><title>EDGAR Filing Documents for {accession}</title></head>"
            '<body><div class="formGrouping"><div class="infoHead">Period of Report</div>'
            f'<div class="info">{end}</div></div>'
            f'<a href="{accession}.txt">Complete submission text file</a></body></html>'
        ).encode()

    @staticmethod
    def primary_cover():
        return cover._capture(
            cover._row("Common Stock", symbol="GOOG", venue="Nasdaq"),
            contexts=cover._context(cik=_CIK),
        ).body


def _native(store, target, **kwargs):
    server = _ExpectedArchive(store, target, **kwargs)
    assert server.source.capture_identity(target, deadline=target.price_close_at) == "updated"
    return server


def test_two_accessions_share_issuer_json_and_publish_one_checkpoint(target):
    store = _Store()
    wire = _native(store, target)
    start = len(wire.starts)
    writes = store.put_keys.count(SEC_INTAKE_CURRENT_KEY)
    result = wire.source.advance_periodic_filings(
        target,
        deadline=target.price_close_at,
        max_filings=2,
    )
    assert result.outcomes == {(_CIK, _ACC_A): "ready", (_CIK, _ACC_B): "ready"}
    checkpoint = read_sec_intake_current(store)
    assert checkpoint == result.checkpoint
    assert checkpoint.checkpoint.pending == ()
    assert checkpoint.checkpoint.scanned_through == _FILING_DAY
    assert store.put_keys.count(SEC_INTAKE_CURRENT_KEY) == writes + 1
    assert wire.starts[start:].count(_SUBMISSIONS) == 1
    assert wire.starts[start:].count(_FACTS) == 1
    assert all(
        later - earlier >= timedelta(seconds=0.25)
        for earlier, later in zip(wire.times[start:], wire.times[start + 1 :], strict=False)
    )
    issuer = checkpoint.checkpoint.issuers[_CIK]
    for accession, (_, _, end, primary) in wire.rows.items():
        saved = issuer.filings[accession]
        assert saved.acquisition == "ready"
        assert saved.cover.url == SecFilingDocumentQuery(_CIK, accession, primary).url
        for ref, body in [
            (saved.index, wire.index(accession, end)),
            (saved.cover, wire.primary_cover()),
        ]:
            assert ref.receipt_id.startswith("sec-document:")
            assert ref.body_sha256 == sha256(body).hexdigest()
            assert read_sec_original(store, body_sha256=ref.body_sha256, size=ref.size) == body
    before = checkpoint
    result = wire.source.advance_periodic_filings(
        target,
        deadline=target.price_close_at,
        max_filings=2,
    )
    assert result.checkpoint == before
    assert result.outcomes == {}
    assert wire.starts[start:].count(_FACTS) == 1


def test_companyfacts_publication_gap_preserves_pending_and_reuses_verified_archive(target):
    store = _Store()
    wire = _native(store, target)
    wire.ready_facts = False
    result = wire.source.advance_periodic_filings(
        target,
        deadline=target.price_close_at,
        max_filings=1,
    )
    assert result.outcomes == {(_CIK, _ACC_A): "companyfacts_unavailable"}
    saved = result.checkpoint.checkpoint
    assert (_CIK, _ACC_A) in saved.pending
    assert saved.issuers[_CIK].filings[_ACC_A].acquisition is None
    old_index = saved.issuers[_CIK].filings[_ACC_A].index
    old_cover = saved.issuers[_CIK].filings[_ACC_A].cover
    wire.ready_facts = True
    result = wire.source.advance_periodic_filings(
        target,
        deadline=target.price_close_at,
        max_filings=2,
    )
    assert result.outcomes[(_CIK, _ACC_A)] == "ready"
    assert result.checkpoint.checkpoint.issuers[_CIK].filings[_ACC_A].index == old_index
    assert result.checkpoint.checkpoint.issuers[_CIK].filings[_ACC_A].cover == old_cover
    assert wire.starts.count(old_index.url) == wire.starts.count(old_cover.url) == 1
    assert result.checkpoint.checkpoint.pending == ()


def test_native_annual_amendment_originals_do_not_claim_fiscal_inputs(target):
    store = _Store()
    wire = _native(
        store,
        target,
        rows={
            _ACC_A: ("10-K/A", _ACCEPTED, "2025-12-31", "amend.htm"),
        },
    )
    result = wire.source.advance_periodic_filings(
        target,
        deadline=target.price_close_at,
        max_filings=1,
    )
    assert result.outcomes == {(_CIK, _ACC_A): "amendment_originals"}
    saved = result.checkpoint.checkpoint
    assert saved.pending == ()
    assert saved.issuers[_CIK].filings[_ACC_A].acquisition == "amendment_originals"
    assert saved.issuers[_CIK].companyfacts is None
    assert _FACTS not in wire.starts
    raw = read_saved_sec_json(
        store, saved.issuers[_CIK].submissions, SecEdgarQuery("submissions", _CIK)
    )
    assert read_sec_periodic_submission(raw, _ACC_A, cutoff=wire.clock) is None


@pytest.mark.parametrize("change", ["wrong_report_end", "wrong_cover", "unavailable_cover"])
def test_non_original_or_unavailable_archive_never_completes_an_accession(target, change):
    store = _Store()
    wire = _native(store, target)
    if change == "wrong_report_end":
        wire.bad_end = _ACC_A
    elif change == "wrong_cover":
        wire.bad_cover = _ACC_A
    else:
        wire.fail_cover = _ACC_A
    result = wire.source.advance_periodic_filings(
        target,
        deadline=target.price_close_at,
        max_filings=1,
    )
    stage = "index_unavailable" if change == "wrong_report_end" else "cover_unavailable"
    assert result.outcomes == {(_CIK, _ACC_A): stage}
    assert (_CIK, _ACC_A) in result.checkpoint.checkpoint.pending
    refs = result.checkpoint.checkpoint.issuers[_CIK].filings[_ACC_A]
    assert refs.acquisition is None
    assert refs.cover is None
    assert (refs.index is None) == (change == "wrong_report_end")
    assert _FACTS not in wire.starts


def test_wrong_native_primary_filename_does_not_start_an_archive_request(target):
    store = _Store()
    wire = _native(
        store,
        target,
        rows={
            _ACC_A: ("10-Q", _ACCEPTED, "2026-09-30", "../other.htm"),
        },
    )
    result = wire.source.advance_periodic_filings(
        target,
        deadline=target.price_close_at,
        max_filings=1,
    )
    assert result.outcomes == {(_CIK, _ACC_A): "accession_unverified"}
    assert (_CIK, _ACC_A) in result.checkpoint.checkpoint.pending
    assert not any("/Archives/edgar/data/" in urlsplit(url).path for url in wire.starts)
