"""The existing SEC source settles a bounded queue from immutable original responses."""

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from json import loads
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest
from botocore.exceptions import ReadTimeoutError
from httpx2 import ByteStream, MockTransport, Response
from tests.engine.data_collection.providers import test_sec_year_end_release as release_fixture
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
    read_sec_financial_filings,
    read_sec_periodic_submission_metadata,
)
from baibai_engine.data_collection.providers.sec_edgar_native import (
    SEC_INTAKE_CURRENT_KEY,
    SEC_ORIGINAL_OBJECT_PREFIX,
    read_sec_intake_current,
    read_sec_original,
    write_sec_intake_current,
)
from baibai_engine.data_collection.providers.sec_filing_archive import SecFilingDocumentQuery
from baibai_engine.storage.objects.r2 import LakeCASConflict, R2Error
from baibai_jobs.integration import us_market_daily, us_sec_source
from baibai_jobs.integration.us_sec_daily import USSecDailyTarget, USSecIdentityTarget
from baibai_jobs.integration.us_sec_financial_read import read_fixed_us_sec_financial
from baibai_jobs.integration.us_sec_source import (
    USSecDailySource,
    USSecSourceConfig,
    read_retained_sec_year_end_release,
    read_saved_sec_json,
)

_CIK = sec._CIK
_FILING_DAY = date(2026, 11, 25)
_ACC_A = f"{_CIK}-26-000011"
_ACC_B = f"{_CIK}-26-000012"
_FY = f"{_CIK}-26-000005"
_OLDER_FY = f"{_CIK}-25-000003"
_PRIOR_YEAR = ("10-K", "2026-02-03T20:00:00Z", "2025-12-31", "year.htm")
_OLDER_YEAR = ("10-K", "2025-02-04T20:00:00Z", "2024-12-31", "older.htm")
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
    def __init__(
        self,
        store,
        target,
        *,
        rows=None,
        indexed=None,
        preclose_recent=False,
        contact_email="team@baibai.test",
    ):
        self.rows = rows or {
            _ACC_A: ("10-Q", _ACCEPTED, "2026-09-30", "quarter.htm"),
            _ACC_B: ("10-K", _ACCEPTED_2, "2025-12-31", "annual.htm"),
        }
        self.indexed = self.rows if indexed is None else indexed
        self.preclose_recent = preclose_recent
        self.contact_email = contact_email
        self.ready_facts = True
        self.companyfacts_status = 200
        self.facts_override = None
        self.bad_end = None
        self.fail_cover = None
        self.fail_cover_status = 404
        self.bad_cover = None
        self.store = store
        self.clock = target.price_close_at - timedelta(minutes=20)
        self.starts = []
        self.times = []
        self.source = USSecDailySource(
            store,
            USSecSourceConfig(contact_email=contact_email),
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
        assert request.headers["user-agent"] == f"Baibai Loop {self.contact_email}"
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
                if accession in self.indexed
            ]
            raw = (
                "Description: Master Index\nLast Data Received: November 25, 2026\n"
                "CIK|Company Name|Form Type|Date Filed|Filename\n--------------\n" + "".join(rows)
            ).encode()
            return _text(request, raw, media="text/plain")
        if url == _SUBMISSIONS:
            rows = self.rows if self.preclose_recent or self.starts.count(_SUBMISSIONS) > 1 else {}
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
            if self.companyfacts_status != 200:
                return _whole(request, {}, status=self.companyfacts_status)
            if self.facts_override is not None:
                return _whole(request, self.facts_override)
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
                    return _whole(request, {}, status=self.fail_cover_status)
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


@pytest.mark.parametrize("first_status", [200, 503], ids=["publication-gap", "provider-error"])
def test_companyfacts_gap_or_error_preserves_pending_and_reuses_verified_archive(
    target, first_status
):
    store = _Store()
    wire = _native(store, target)
    wire.ready_facts = False
    wire.companyfacts_status = first_status
    result = wire.source.advance_periodic_filings(
        target,
        deadline=target.price_close_at,
        max_filings=1,
    )
    assert result.outcomes == {(_CIK, _ACC_A): "companyfacts_unavailable"}
    assert result.companyfacts_no_matching_row == (
        {(_CIK, _ACC_A)} if first_status == 200 else set()
    )
    saved = result.checkpoint.checkpoint
    assert (_CIK, _ACC_A) in saved.pending
    assert saved.issuers[_CIK].filings[_ACC_A].acquisition is None
    assert (saved.issuers[_CIK].companyfacts is None) == (first_status == 503)
    old_index = saved.issuers[_CIK].filings[_ACC_A].index
    old_cover = saved.issuers[_CIK].filings[_ACC_A].cover
    wire.ready_facts = True
    wire.companyfacts_status = 200
    result = wire.source.advance_periodic_filings(
        target,
        deadline=target.price_close_at,
        max_filings=2,
    )
    assert result.outcomes[(_CIK, _ACC_A)] == "ready"
    assert not result.companyfacts_no_matching_row
    assert result.checkpoint.checkpoint.issuers[_CIK].filings[_ACC_A].index == old_index
    assert result.checkpoint.checkpoint.issuers[_CIK].filings[_ACC_A].cover == old_cover
    assert wire.starts.count(old_index.url) == wire.starts.count(old_cover.url) == 1
    assert result.checkpoint.checkpoint.pending == ()
    received = result.checkpoint.checkpoint.issuers[_CIK].companyfacts
    assert received is not None
    original = read_saved_sec_json(store, received, SecEdgarQuery("companyfacts", _CIK))
    values = loads(original.body)["facts"]["us-gaap"]["StockholdersEquity"]["units"]["USD"]
    assert any(row["accn"] == _ACC_A and row["end"] == "2026-09-30" for row in values)


@pytest.mark.parametrize(
    ("status", "payload"),
    [(503, None), (200, {"cik": int(_CIK), "facts": []}), (200, {"cik": 42, "facts": {}})],
    ids=["provider-error", "invalid-envelope", "wrong-issuer"],
)
def test_failed_refresh_does_not_diagnose_a_new_gap_from_a_cached_original(target, status, payload):
    wire = _native(_Store(), target, rows={_ACC_A: _PRIOR_YEAR})
    wire.ready_facts = False
    first = wire.source.advance_periodic_filings(
        target, deadline=target.price_close_at, max_filings=1
    )
    assert first.companyfacts_no_matching_row == {(_CIK, _ACC_A)}
    prior = first.checkpoint.checkpoint.issuers[_CIK].companyfacts
    assert prior is not None
    wire.companyfacts_status = status
    wire.facts_override = payload
    retry = wire.source.advance_periodic_filings(
        target, deadline=target.price_close_at, max_filings=1
    )
    assert wire.starts.count(_FACTS) == 2
    assert retry.outcomes == {(_CIK, _ACC_A): "companyfacts_unavailable"}
    assert not retry.companyfacts_no_matching_row
    assert retry.checkpoint.checkpoint.issuers[_CIK].companyfacts == prior
    assert retry.checkpoint.checkpoint.pending == ((_CIK, _ACC_A),)


@pytest.mark.parametrize("storage_unavailable", [False, True], ids=["missing-original", "r2-error"])
def test_retained_original_read_failure_is_isolated_without_swallowing_r2_error(
    target, monkeypatch, storage_unavailable
):
    broken_cik = sec._OTHER
    broken_accession = f"{broken_cik}-26-000007"
    broken_url = SecEdgarQuery("submissions", broken_cik).url
    roster = sec._master(listings=(*sec._STANDARD_LISTINGS, ("XNAS", "OTHER", "us:alpaca:other")))
    target = USSecDailyTarget(roster, target.price_close_at)
    store = _Store()
    request_default = _ExpectedArchive.request

    def request(wire, outgoing):
        url = str(outgoing.url)
        if url == SEC_TICKER_EXCHANGE_URL:
            return _whole(
                outgoing,
                {
                    "fields": ["cik", "name", "ticker", "exchange"],
                    "data": [*sec._ALPHABET, [int(broken_cik), "Other", "OTHER", "Nasdaq"]],
                },
            )
        if url == broken_url:
            return _whole(
                outgoing,
                {
                    "cik": int(broken_cik),
                    "tickers": ["OTHER"],
                    "exchanges": ["Nasdaq"],
                    "filings": {
                        "files": [],
                        "recent": {
                            "accessionNumber": [],
                            "form": [],
                            "acceptanceDateTime": [],
                        },
                    },
                },
            )
        response = request_default(wire, outgoing)
        if url == sec_daily_index_url(_FILING_DAY):
            row = (
                f"{int(broken_cik)}|Other|10-K|{_FILING_DAY}|"
                f"edgar/data/{int(broken_cik)}/{broken_accession}.txt\n"
            )
            return _text(outgoing, response.read() + row.encode(), media="text/plain")
        return response

    monkeypatch.setattr(_ExpectedArchive, "request", request)
    wire = _native(store, target, rows={_ACC_A: _PRIOR_YEAR}, preclose_recent=True)
    initial = read_sec_intake_current(store)
    prior = initial.checkpoint.identity.submissions[broken_cik]
    key = SEC_ORIGINAL_OBJECT_PREFIX + prior.body_sha256
    saved = store.get_verified_object

    def read(object_key, **kwargs):
        if object_key == key:
            if storage_unavailable:
                raise R2Error("fixture opaque S3 timeout")
            return None
        return saved(object_key, **kwargs)

    monkeypatch.setattr(store, "get_verified_object", read)

    def invoke():
        return us_market_daily._advance_sec_filings(
            wire.source, target=target, deadline=target.price_close_at, clock=lambda: wire.clock
        )

    if storage_unavailable:
        with pytest.raises(R2Error, match="opaque S3 timeout"):
            invoke()
        assert read_sec_intake_current(store) == initial
        return

    report = invoke()
    assert report == {
        "status": "checked",
        "attempted": 2,
        "ready": 1,
        "retained_original_not_verified": 1,
    }
    after = read_sec_intake_current(store).checkpoint
    assert after.pending == ((broken_cik, broken_accession),)
    assert after.identity.submissions[broken_cik] == prior
    assert after.issuers[_CIK].filings[_ACC_A].acquisition == "ready"


def test_companyfacts_read_failure_preserves_amendment_acquired_in_same_issuer(target, monkeypatch):
    store = _Store()
    wire = _native(
        store,
        target,
        rows={
            _ACC_A: _PRIOR_YEAR,
            _ACC_B: ("10-K/A", _ACCEPTED, "2025-12-31", "amend.htm"),
        },
    )
    wire.ready_facts = False
    first = wire.source.advance_periodic_filings(
        target, deadline=target.price_close_at, max_filings=1
    )
    assert first.outcomes == {(_CIK, _ACC_A): "companyfacts_unavailable"}
    original = first.checkpoint.checkpoint.issuers[_CIK].companyfacts
    assert original is not None
    key = SEC_ORIGINAL_OBJECT_PREFIX + original.body_sha256
    saved = store.get_verified_object

    def read(object_key, **kwargs):
        return None if object_key == key else saved(object_key, **kwargs)

    monkeypatch.setattr(store, "get_verified_object", read)
    advance = wire.source.advance_periodic_filings(
        target, deadline=target.price_close_at, max_filings=2
    )
    assert advance.outcomes == {
        (_CIK, _ACC_B): "amendment_originals",
        (_CIK, _ACC_A): "retained_original_not_verified",
    }
    checkpoint = advance.checkpoint.checkpoint
    assert checkpoint.pending == ((_CIK, _ACC_A),)
    issuer = checkpoint.issuers[_CIK]
    assert issuer.companyfacts == original
    assert issuer.filings[_ACC_B].acquisition == "amendment_originals"
    assert issuer.filings[_ACC_B].cover is not None
    assert issuer.filings[_ACC_A] == first.checkpoint.checkpoint.issuers[_CIK].filings[_ACC_A]


@pytest.mark.parametrize("lost", ["cover", "index"])
def test_quarterly_bridge_requires_verified_annual_index_not_cover(target, monkeypatch, lost):
    request_default = _ExpectedArchive.request
    annual_cover_url = SecFilingDocumentQuery(_CIK, _ACC_A, _PRIOR_YEAR[3]).url

    def request(wire, outgoing):
        response = request_default(wire, outgoing)
        if str(outgoing.url) != annual_cover_url:
            return response
        # The suspect retained object belongs only to the annual filing.
        return _text(outgoing, response.read().replace(b"</body>", b"<p>Annual filing</p></body>"))

    monkeypatch.setattr(_ExpectedArchive, "request", request)
    store = _Store()
    wire = _native(
        store,
        target,
        rows={
            _ACC_A: _PRIOR_YEAR,
            _ACC_B: ("10-Q", _ACCEPTED, "2026-09-30", "quarter.htm"),
        },
    )
    wire.ready_facts = False
    first = wire.source.advance_periodic_filings(
        target, deadline=target.price_close_at, max_filings=1
    )
    assert first.outcomes == {(_CIK, _ACC_A): "companyfacts_unavailable"}
    annual = first.checkpoint.checkpoint.issuers[_CIK].filings[_ACC_A]
    assert annual.index is not None
    assert annual.cover is not None
    affected = annual.cover if lost == "cover" else annual.index
    key = SEC_ORIGINAL_OBJECT_PREFIX + affected.body_sha256
    saved = store.get_verified_object

    def read(object_key, **kwargs):
        return None if object_key == key else saved(object_key, **kwargs)

    monkeypatch.setattr(store, "get_verified_object", read)
    wire.ready_facts = True
    retry = wire.source.advance_periodic_filings(
        target, deadline=target.price_close_at, max_filings=2
    )
    assert retry.outcomes == {
        (_CIK, _ACC_A): "retained_original_not_verified",
        (_CIK, _ACC_B): "ready" if lost == "cover" else "preceding_10k_unavailable",
    }
    checkpoint = retry.checkpoint.checkpoint
    assert checkpoint.issuers[_CIK].filings[_ACC_A] == annual
    if lost == "index":
        assert set(checkpoint.pending) == {(_CIK, _ACC_A), (_CIK, _ACC_B)}
        return

    assert checkpoint.pending == ((_CIK, _ACC_A),)
    # A repeated ordinary retry does not rescan a completed quarter or hide the missing cover.
    report = us_market_daily._advance_sec_filings(
        wire.source, target=target, deadline=target.price_close_at, clock=lambda: wire.clock
    )
    assert report == {
        "status": "checked",
        "attempted": 1,
        "ready": 0,
        "retained_original_not_verified": 1,
    }
    assert read_sec_intake_current(store).checkpoint == checkpoint
    assert wire.starts.count(annual.index.url) == wire.starts.count(annual.cover.url) == 1


def _known_and_cold(target, monkeypatch, *, cold_has_filing, known_rows=None):
    # Two real roster members, but only Alphabet has a filing in the daily index.
    roster = sec._master(listings=(*sec._STANDARD_LISTINGS, ("XNAS", "OTHER", "us:alpaca:other")))
    target = USSecDailyTarget(roster, target.price_close_at)
    cold = sec._submissions("OTHER", cik=sec._OTHER)
    cold_accession = f"{sec._OTHER}-26-000035"
    payload = loads(cold.body)
    if cold_has_filing:
        payload["filings"]["recent"] = {
            "accessionNumber": [cold_accession],
            "form": ["10-K"],
            "acceptanceDateTime": [_PRIOR_YEAR[1]],
            "reportDate": [_PRIOR_YEAR[2]],
            "primaryDocument": [_PRIOR_YEAR[3]],
        }
    request = _ExpectedArchive.request

    def respond(archive, req):
        if str(req.url) == SEC_TICKER_EXCHANGE_URL:
            return _whole(
                req,
                {
                    "fields": ["cik", "name", "ticker", "exchange"],
                    "data": [*sec._ALPHABET, [int(sec._OTHER), "Other", "OTHER", "Nasdaq"]],
                },
            )
        if str(req.url) == cold.request.url:
            return _whole(req, payload)
        return request(archive, req)

    monkeypatch.setattr(_ExpectedArchive, "request", respond)
    store = _Store()
    wire = _native(store, target, rows=known_rows or {_ACC_A: _PRIOR_YEAR}, preclose_recent=True)
    proof = read_sec_intake_current(store).checkpoint.identity
    cold_key = SEC_ORIGINAL_OBJECT_PREFIX + proof.submissions[sec._OTHER].body_sha256
    return store, wire, target, cold_key, (sec._OTHER, cold_accession)


@pytest.mark.parametrize("cold_has_filing", [False, True], ids=["no-filing", "found-but-no-window"])
def test_known_filing_finishes_before_a_slow_optional_issuer_read(
    target, monkeypatch, cold_has_filing
):
    store, wire, target, cold_key, cold = _known_and_cold(
        target, monkeypatch, cold_has_filing=cold_has_filing
    )
    deadline = wire.clock + timedelta(minutes=2)
    get = store.get_verified_object

    def slow_optional(key, **kwargs):
        if key == cold_key:
            # Leave time for the checkpoint, but not another SEC retrieval.
            wire.clock = deadline - timedelta(seconds=19)
        return get(key, **kwargs)

    monkeypatch.setattr(store, "get_verified_object", slow_optional)
    result = wire.source.advance_periodic_filings(target, deadline=deadline, max_filings=2)
    assert result.outcomes == {(_CIK, _ACC_A): "ready"}
    pending = (cold,) if cold_has_filing else ()
    assert result.plan.requested == ((_CIK, _ACC_A), *pending)
    assert result.checkpoint.checkpoint.pending == pending
    assert result.checkpoint.checkpoint.issuers[_CIK].filings[_ACC_A].acquisition == "ready"
    assert result.checkpoint.checkpoint.issuers[sec._OTHER].filings == {}


@pytest.mark.parametrize("exact_listing", [False, True])
def test_full_daily_queue_leaves_one_cold_inspection_and_deferred_filing_in_order(
    target, monkeypatch, exact_listing
):
    store, wire, target, cold_key, _ = _known_and_cold(
        target,
        monkeypatch,
        cold_has_filing=False,
        known_rows={_ACC_A: _PRIOR_YEAR, _ACC_B: _OLDER_YEAR},
    )
    before = store.get_keys.count(cold_key)
    first = wire.source.advance_periodic_filings(
        target,
        deadline=wire.clock + timedelta(minutes=2),
        max_filings=2,
        exact_listing=exact_listing,
    )
    assert first.outcomes == {(_CIK, _ACC_A): "ready"}
    assert first.plan.requested == ((_CIK, _ACC_A),)
    assert first.plan.deferred == first.checkpoint.checkpoint.pending == ((_CIK, _ACC_B),)
    assert first.checkpoint.checkpoint.issuers[sec._OTHER].filings == {}
    assert store.get_keys.count(cold_key) == before + 1
    assert SecFilingDocumentQuery(_CIK, _ACC_B).url not in wire.starts

    # A cold inspection with no filing is still a completed inspection. The
    # next pass resumes the existing deferred filing without reading it again.
    resumed = wire.source.advance_periodic_filings(
        target,
        deadline=wire.clock + timedelta(minutes=2),
        max_filings=2,
        exact_listing=exact_listing,
    )
    assert resumed.outcomes == {(_CIK, _ACC_B): "ready"}
    assert resumed.checkpoint.checkpoint.pending == ()
    assert store.get_keys.count(cold_key) == before + 1


@pytest.mark.parametrize("exact_listing", [False, True])
@pytest.mark.parametrize("case", ["new", "same", "changed-empty", "partial", "queued"])
def test_returning_issuer_reopens_only_new_submissions_after_empty_inspection(
    monkeypatch, exact_listing, case
):
    # Native roster+catalog+stored receipts, not a manually supplied cold plan.
    # The same issuer's first filing arrives while it is outside scope.
    old_day = date(2026, 11, 24)
    absent_day = date(2026, 11, 27)
    return_day = date(2026, 11, 30)
    initial_index = date(2026, 11, 23)
    old_accession = f"{sec._OTHER}-26-000034"
    accession = f"{sec._OTHER}-26-000035"
    key = (sec._OTHER, accession)
    listing = ("XNAS", "OTHER", "us:alpaca:other")
    submissions_url = SecEdgarQuery("submissions", sec._OTHER).url
    facts_url = SecEdgarQuery("companyfacts", sec._OTHER).url
    index_url = SecFilingDocumentQuery(*key).url
    primary_url = SecFilingDocumentQuery(*key, "year.htm").url
    old_index_url = SecFilingDocumentQuery(sec._OTHER, old_accession).url
    old_cover_url = SecFilingDocumentQuery(sec._OTHER, old_accession, "older.htm").url
    store = _Store()
    archives_ready = False
    now = datetime.combine(old_day, datetime.min.time(), UTC) + timedelta(hours=17)
    sent = []
    index_fixture = SimpleNamespace(bad_end=None)
    old_index_body = _ExpectedArchive.index(index_fixture, old_accession, "2025-12-31")
    new_index_body = _ExpectedArchive.index(index_fixture, accession, "2026-09-30")
    new_cover_body = cover._capture(
        cover._row("Common Stock", symbol="OTHER", venue="Nasdaq"),
        contexts=cover._context(cik=sec._OTHER),
    ).body

    def roster(day, included):
        nonlocal now
        now = datetime.combine(day, datetime.min.time(), UTC) + timedelta(hours=17)
        listings = (*sec._STANDARD_LISTINGS, listing) if included else sec._STANDARD_LISTINGS
        return USSecIdentityTarget(
            sec._master(
                session=day,
                seen=now - timedelta(minutes=2),
                received=now - timedelta(minutes=1),
                listings=listings,
            )
        )

    def wait(seconds):
        nonlocal now
        now += timedelta(seconds=seconds)

    def respond(request):
        url = str(request.url)
        sent.append(url)
        if url == SEC_TICKER_EXCHANGE_URL:
            return _whole(
                request,
                {
                    "fields": ["cik", "name", "ticker", "exchange"],
                    "data": [*sec._ALPHABET, [int(sec._OTHER), "Other", "OTHER", "Nasdaq"]],
                },
            )
        if url == _SUBMISSIONS:
            return _whole(request, loads(sec._submissions("GOOG", "GOOGL").body))
        if url == submissions_url:
            payload = loads(sec._submissions("OTHER", cik=sec._OTHER).body)
            rows = []
            if case == "partial":
                rows.append(
                    (old_accession, "10-K", "2026-02-03T20:00:00Z", "2025-12-31", "older.htm")
                )
            if now.date() >= return_day and case != "same":
                # A newly observed body can still lack any eligible periodic filing.
                form = "8-K" if case == "changed-empty" else "10-K"
                rows.append((accession, form, _ACCEPTED, "2026-09-30", "year.htm"))
            if rows:
                payload["filings"]["recent"] = {
                    name: [row[i] for row in rows]
                    for i, name in enumerate(
                        (
                            "accessionNumber",
                            "form",
                            "acceptanceDateTime",
                            "reportDate",
                            "primaryDocument",
                        )
                    )
                }
            return _whole(request, payload)
        if url == _QUARTER.directory_url:
            days = [initial_index] if now.date() == old_day else [initial_index, _FILING_DAY]
            return _whole(
                request,
                {
                    "directory": {
                        "name": _QUARTER.path,
                        "item": [{"name": f"master.{day:%Y%m%d}.idx"} for day in days],
                    }
                },
            )
        if url in (sec_daily_index_url(initial_index), sec_daily_index_url(_FILING_DAY)):
            day = initial_index if url == sec_daily_index_url(initial_index) else _FILING_DAY
            row = (
                ""
                if day == initial_index
                else (
                    f"{int(sec._OTHER)}|Other|10-K|{day}|edgar/data/{int(sec._OTHER)}/{accession}.txt\n"
                )
            )
            body = (
                f"Description: Master Index\nLast Data Received: {day:%B %d, %Y}\n"
                "CIK|Company Name|Form Type|Date Filed|Filename\n--------------\n" + row
            ).encode()
            return _text(request, body, media="text/plain")
        if url == old_index_url and case == "partial":
            return _text(request, old_index_body)
        if url == old_cover_url and case == "partial":
            return _whole(request, {}, status=404)
        if url == index_url:
            return (
                _text(request, new_index_body)
                if archives_ready
                else _whole(request, {}, status=404)
            )
        if url == primary_url and archives_ready:
            return _text(request, new_cover_body)
        if url == facts_url and archives_ready:
            return _whole(
                request,
                {
                    "cik": int(sec._OTHER),
                    "facts": {
                        "us-gaap": {
                            "StockholdersEquity": {
                                "units": {
                                    "USD": [
                                        {
                                            "accn": accession,
                                            "end": "2026-09-30",
                                            "form": "10-K",
                                            "val": 80,
                                        }
                                    ]
                                }
                            }
                        }
                    },
                },
            )
        pytest.fail(f"unexpected returning-issuer SEC request: {url}")

    source = USSecDailySource(
        store,
        USSecSourceConfig(contact_email="team@baibai.test"),
        MockTransport(respond),
        clock=lambda: now,
        wait=wait,
        monotonic_clock=lambda: now.timestamp(),
    )

    def capture(target):
        assert source.capture_identity(target, deadline=now + timedelta(minutes=2)) == "updated"
        return read_sec_intake_current(store)

    def advance(target, maximum=2):
        return source.advance_periodic_filings(
            target,
            deadline=now + timedelta(minutes=2),
            max_filings=maximum,
            exact_listing=exact_listing,
        )

    initial = roster(old_day, True)
    first_identity = capture(initial)
    marker_ref = first_identity.checkpoint.identity.submissions[sec._OTHER]
    first = advance(initial)
    marker = first.checkpoint.checkpoint.issuers[sec._OTHER]
    assert marker.submissions == marker_ref
    assert marker.companyfacts is None
    assert first.plan.scanned_through == initial_index
    if case == "partial":
        assert marker.filings[old_accession].index.body_sha256 == sha256(old_index_body).hexdigest()
        assert first.checkpoint.checkpoint.pending == ((sec._OTHER, old_accession),)
    else:
        assert marker.filings == {}
        assert not first.checkpoint.checkpoint.pending
    absent = roster(absent_day, False)
    absent_identity = capture(absent)
    assert sec._OTHER not in absent_identity.checkpoint.identity.submissions
    missed = advance(absent)
    assert missed.plan.scanned_through == _FILING_DAY
    assert missed.checkpoint.checkpoint.pending == ()
    assert missed.plan.requested == ()
    assert missed.checkpoint.checkpoint.issuers[sec._OTHER] == marker
    assert sent.count(sec_daily_index_url(_FILING_DAY)) == 1
    returned = roster(return_day, True)
    returned_identity = capture(returned)
    new_ref = returned_identity.checkpoint.identity.submissions[sec._OTHER]
    assert new_ref.received_at > marker_ref.received_at
    assert (new_ref.body_sha256 == marker_ref.body_sha256) is (case == "same")
    assert sent.count(submissions_url) == 2
    new_key = SEC_ORIGINAL_OBJECT_PREFIX + new_ref.body_sha256
    reads = store.get_keys.count(new_key)
    limited = advance(returned, maximum=0)
    assert limited.checkpoint.checkpoint.issuers[sec._OTHER] == marker
    assert limited.plan.requested == ()
    assert store.get_keys.count(new_key) == reads
    if case in {"same", "partial"}:
        skipped = advance(returned)
        assert skipped.plan.requested == ()
        assert not skipped.outcomes
        assert skipped.checkpoint.checkpoint.issuers[sec._OTHER] == marker
        assert store.get_keys.count(new_key) == reads
        return
    if case == "changed-empty":
        inspected = advance(returned)
        assert inspected.plan.requested == ()
        assert not inspected.outcomes
        assert inspected.checkpoint.checkpoint.issuers[sec._OTHER] == marker.model_copy(
            update={"submissions": new_ref}
        )
        assert store.get_keys.count(new_key) == reads + 1
        repeated = advance(returned)
        assert repeated.checkpoint == inspected.checkpoint
        assert store.get_keys.count(new_key) == reads + 1
        assert sent.count(index_url) == 0
        return
    if case == "queued":
        # Already pending at return: the regular queue remains sole owner.
        write_sec_intake_current(
            store,
            limited.checkpoint.checkpoint.model_copy(update={"pending": (key,)}),
            previous=limited.checkpoint,
        )
    else:
        # Failure reopening this exact new body must not overwrite the old marker.
        original_read = store.get_verified_object

        def missing_body(object_key, **kwargs):
            return None if object_key == new_key else original_read(object_key, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(store, "get_verified_object", missing_body)
            lost = advance(returned)
            assert lost.checkpoint.checkpoint.issuers[sec._OTHER] == marker
            assert lost.plan.requested == ()
            assert not lost.outcomes
    reads = store.get_keys.count(new_key)
    pending = advance(returned)
    assert pending.plan.requested == (key,)
    assert pending.outcomes == {key: "index_unavailable"}
    assert pending.checkpoint.checkpoint.pending == (key,)
    assert pending.checkpoint.checkpoint.issuers[sec._OTHER].submissions == new_ref
    assert store.get_keys.count(new_key) == reads + 1
    assert sent.count(index_url) == 1
    assert sent.count(submissions_url) == 2
    archives_ready = True
    ready = advance(returned)
    assert ready.plan.requested == (key,)
    assert ready.outcomes == {key: "ready"}
    assert ready.checkpoint.checkpoint.pending == ()
    acquired = ready.checkpoint.checkpoint.issuers[sec._OTHER].filings[accession]
    assert acquired.index.body_sha256 == sha256(new_index_body).hexdigest()
    assert acquired.cover.body_sha256 == sha256(new_cover_body).hexdigest()
    assert read_sec_original(store, body_sha256=acquired.index.body_sha256) == new_index_body
    assert read_sec_original(store, body_sha256=acquired.cover.body_sha256) == new_cover_body
    final = advance(returned)
    assert final.checkpoint == ready.checkpoint
    assert final.plan.requested == ()
    assert sent.count(index_url) == 2
    assert sent.count(submissions_url) == 2
    assert sent.count(facts_url) == sent.count(primary_url) == 1
    assert sent.count(sec_daily_index_url(_FILING_DAY)) == 1


@pytest.mark.parametrize("exact_listing", [False, True])
def test_cold_accession_found_at_deadline_stays_behind_untouched_existing_work(
    target, monkeypatch, exact_listing
):
    store, wire, target, cold_key, cold = _known_and_cold(
        target,
        monkeypatch,
        cold_has_filing=True,
        known_rows={_ACC_A: _PRIOR_YEAR, _ACC_B: _OLDER_YEAR},
    )
    deadline = wire.clock + timedelta(minutes=2)
    get = store.get_verified_object

    def slow_optional(key, **kwargs):
        if key == cold_key:
            wire.clock = deadline - timedelta(seconds=19)
        return get(key, **kwargs)

    monkeypatch.setattr(store, "get_verified_object", slow_optional)
    result = wire.source.advance_periodic_filings(
        target, deadline=deadline, max_filings=2, exact_listing=exact_listing
    )
    assert result.outcomes == {(_CIK, _ACC_A): "ready"}
    assert result.plan.requested == ((_CIK, _ACC_A), cold)
    assert result.plan.deferred == ((_CIK, _ACC_B),)
    assert result.checkpoint.checkpoint.pending == ((_CIK, _ACC_B), cold)
    assert result.checkpoint.checkpoint.issuers[sec._OTHER].filings == {}
    assert SecFilingDocumentQuery(_CIK, _ACC_B).url not in wire.starts


def test_round_robin_preserves_single_issuer_acquisition_for_multiple_accessions(
    target, monkeypatch
):
    store, wire, target, cold_key, _ = _known_and_cold(
        target,
        monkeypatch,
        cold_has_filing=False,
        known_rows={_ACC_A: _PRIOR_YEAR, _ACC_B: _OLDER_YEAR},
    )
    before = store.get_keys.count(cold_key)
    start = len(wire.starts)
    result = wire.source.advance_periodic_filings(
        target, deadline=wire.clock + timedelta(minutes=2), max_filings=3
    )
    assert result.outcomes == {(_CIK, _ACC_A): "ready", (_CIK, _ACC_B): "ready"}
    assert result.checkpoint.checkpoint.pending == ()
    assert wire.starts[start:].count(_FACTS) == 1
    assert store.get_keys.count(cold_key) == before + 1


@pytest.mark.parametrize("status", [403, 429])
@pytest.mark.parametrize("exact_listing", [False, True])
def test_known_filing_provider_stop_does_not_enroll_an_optional_issuer(
    target, monkeypatch, status, exact_listing
):
    store, wire, target, cold_key, _ = _known_and_cold(target, monkeypatch, cold_has_filing=True)
    before = store.get_keys.count(cold_key)
    wire.fail_cover = _ACC_A
    wire.fail_cover_status = status
    result = wire.source.advance_periodic_filings(
        target,
        deadline=wire.clock + timedelta(minutes=2),
        max_filings=2,
        exact_listing=exact_listing,
    )
    assert result.outcomes == {(_CIK, _ACC_A): "cover_unavailable"}
    assert result.plan.requested == result.checkpoint.checkpoint.pending == ((_CIK, _ACC_A),)
    assert store.get_keys.count(cold_key) == before
    assert sec._OTHER not in result.checkpoint.checkpoint.issuers


@pytest.mark.parametrize("status", [None, 401, 403, 429], ids=["lost-read", "401", "403", "429"])
def test_optional_store_outage_does_not_reacquire_confirmed_filing(target, monkeypatch, status):
    store, wire, target, cold_key, _ = _known_and_cold(target, monkeypatch, cold_has_filing=False)
    before = read_sec_intake_current(store)
    read = store.get_verified_object

    def fail_cold(key, **kw):
        if key == cold_key:
            if status is None:
                raise R2Error("lost cold read") from ReadTimeoutError(
                    endpoint_url="https://r2.test"
                )
            raise R2Error("explicit denial", http_status=status)
        return read(key, **kw)

    monkeypatch.setattr(store, "get_verified_object", fail_cold)
    puts = store.put_keys.count(SEC_INTAKE_CURRENT_KEY)
    with pytest.raises(R2Error) as failure:
        wire.source.advance_periodic_filings(target, deadline=target.price_close_at, max_filings=2)
    assert failure.value.http_status == status
    assert failure.value.transport_uncertain == (status is None)
    after = read_sec_intake_current(store)
    if status is not None:
        assert after == before
        assert store.put_keys.count(SEC_INTAKE_CURRENT_KEY) == puts
        return

    assert store.put_keys.count(SEC_INTAKE_CURRENT_KEY) == puts + 1
    assert (
        after.checkpoint.model_copy(update={"issuers": before.checkpoint.issuers})
        == before.checkpoint
    )
    assert set(after.checkpoint.issuers) == {_CIK}
    filing = after.checkpoint.issuers[_CIK].filings[_ACC_A]
    assert filing.acquisition == "ready"
    assert read_sec_original(store, body_sha256=filing.index.body_sha256) == wire.index(
        _ACC_A, _PRIOR_YEAR[2]
    )
    assert read_sec_original(store, body_sha256=filing.cover.body_sha256) == wire.primary_cover()
    monkeypatch.setattr(store, "get_verified_object", read)
    sent = len(wire.starts)
    resumed = wire.source.advance_periodic_filings(
        target, deadline=target.price_close_at, max_filings=2
    )
    assert resumed.checkpoint.checkpoint.scanned_through == _FILING_DAY
    assert resumed.checkpoint.checkpoint.issuers[_CIK].filings[_ACC_A] == filing
    assert wire.starts[sent:] == [_QUARTER.directory_url, sec_daily_index_url(_FILING_DAY)]


@pytest.mark.parametrize("seal_failure", ["cas", "denied", "unconfirmed"])
def test_filing_seal_keeps_retrieval_error_unless_r2_denies_access(
    target, monkeypatch, seal_failure
):
    store, wire, target, cold_key, _ = _known_and_cold(target, monkeypatch, cold_has_filing=False)
    previous = read_sec_intake_current(store)
    read, put = store.get_verified_object, store.put_file
    original = R2Error("issuer source transport")
    denied = R2Error("checkpoint read denied", http_status=403)
    writes = []

    def fail_second(key, **kw):
        if key == cold_key:
            raise original from ReadTimeoutError(endpoint_url="https://r2.test")
        return read(key, **kw)

    def lose_seal(key, path, **kw):
        if key != SEC_INTAKE_CURRENT_KEY:
            return put(key, path, **kw)
        writes.append(kw["if_match"])
        if seal_failure == "cas":
            raise LakeCASConflict("another writer advanced the checkpoint")
        if seal_failure == "denied":

            def deny_read(*args, **kwargs):
                raise denied

            monkeypatch.setattr(store, "get_checked_object", deny_read)
        raise R2Error("lost checkpoint acknowledgement") from ReadTimeoutError(
            endpoint_url="https://r2.test"
        )

    monkeypatch.setattr(store, "get_verified_object", fail_second)
    monkeypatch.setattr(store, "put_file", lose_seal)
    with pytest.raises(R2Error) as caught:
        wire.source.advance_periodic_filings(target, deadline=target.price_close_at, max_filings=2)
    assert caught.value is (denied if seal_failure == "denied" else original)
    assert writes == [previous.etag]


@pytest.mark.parametrize("error", [R2Error, LakeCASConflict])
def test_optional_bootstrap_preserves_r2_errors_and_checkpoint_conflicts(
    target, monkeypatch, error
):
    store = _Store()
    wire = _native(store, target, rows={_ACC_A: _PRIOR_YEAR}, preclose_recent=True, indexed=())
    initial = read_sec_intake_current(store)
    submission = initial.checkpoint.identity.submissions[_CIK]
    key = SEC_ORIGINAL_OBJECT_PREFIX + submission.body_sha256
    saved = store.get_verified_object

    def read(object_key, **kwargs):
        if object_key == key:
            raise error("fixture bootstrap storage error")
        return saved(object_key, **kwargs)

    monkeypatch.setattr(store, "get_verified_object", read)
    with pytest.raises(error, match="bootstrap storage error"):
        wire.source.advance_periodic_filings(target, deadline=target.price_close_at, max_filings=1)
    assert read_sec_intake_current(store) == initial


def test_slow_index_can_be_reused_on_next_run_without_crossing_the_checkpoint_deadline(
    target, monkeypatch
):
    store = _Store()
    wire = _native(store, target, rows={_ACC_A: _PRIOR_YEAR})
    deadline = target.price_close_at
    index = SecFilingDocumentQuery(_CIK, _ACC_A).url
    cover = SecFilingDocumentQuery(_CIK, _ACC_A, _PRIOR_YEAR[3]).url
    save = us_sec_source.write_sec_original
    capture = us_sec_source.capture_sec_filing_document

    def save_slowly(store, ref, body):
        save(store, ref, body)
        if ref.url == index:
            wire.clock = deadline - timedelta(seconds=30)

    def capture_slowly(query, **kwargs):
        raw = capture(query, **kwargs)
        if query.url == cover:
            wire.clock = deadline
        return raw

    with monkeypatch.context() as active:
        active.setattr(us_sec_source, "write_sec_original", save_slowly)
        active.setattr(us_sec_source, "capture_sec_filing_document", capture_slowly)
        first = wire.source.advance_periodic_filings(target, deadline=deadline, max_filings=1)
    assert first.outcomes == {(_CIK, _ACC_A): "cover_unavailable"}
    assert first.checkpoint.checkpoint.pending == ((_CIK, _ACC_A),)
    verified = first.checkpoint.checkpoint.issuers[_CIK].filings[_ACC_A]
    assert verified.index is not None
    assert verified.cover is None
    assert verified.index.received_at == wire.times[wire.starts.index(index)]
    assert wire.starts.count(index) == 1
    assert cover not in wire.starts
    assert _FACTS not in wire.starts

    second = wire.source.advance_periodic_filings(
        target, deadline=deadline + timedelta(minutes=5), max_filings=1
    )
    assert second.outcomes == {(_CIK, _ACC_A): "ready"}
    assert second.checkpoint.checkpoint.pending == ()
    assert second.checkpoint.checkpoint.issuers[_CIK].filings[_ACC_A].index == verified.index
    assert wire.starts.count(index) == 1
    assert wire.starts.count(cover) == 1
    assert wire.starts.count(_FACTS) == 1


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
    assert _ACC_A not in read_sec_financial_filings(raw, cutoff=wire.clock).periodic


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


def test_failed_submissions_refresh_keeps_known_filing_but_does_not_dispute_new_one(
    target, monkeypatch
):
    respond = _ExpectedArchive.request

    def reject_refresh(archive, request):
        if str(request.url) == _SUBMISSIONS and _SUBMISSIONS in archive.starts:
            archive.starts.append(_SUBMISSIONS)
            return _whole(request, {}, status=503)
        return respond(archive, request)

    with monkeypatch.context() as active:
        active.setattr(_ExpectedArchive, "request", reject_refresh)
        wire = _native(
            _Store(),
            target,
            preclose_recent=True,
            rows={_ACC_A: ("10-K", _ACCEPTED, "2025-12-31", "annual.htm")},
        )
    # The daily index announces B after the retained Submissions was received.
    wire.rows[_ACC_B] = ("10-Q", _ACCEPTED_2, "2026-09-30", "quarter.htm")
    result = wire.source.advance_periodic_filings(
        target, deadline=target.price_close_at, max_filings=2
    )
    assert wire.starts.count(_SUBMISSIONS) == 2
    assert result.outcomes == {(_CIK, _ACC_A): "ready", (_CIK, _ACC_B): "submissions_unavailable"}
    assert result.checkpoint.checkpoint.pending == ((_CIK, _ACC_B),)
    assert SecFilingDocumentQuery(_CIK, _ACC_B).url not in wire.starts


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


@pytest.mark.parametrize("amended", [False, True], ids=["original", "already-amended"])
@pytest.mark.parametrize("indexed", [False, True], ids=["cold-enrollment", "new-filing"])
@pytest.mark.parametrize("old_cover_denied", [False, True])
def test_one_unqueued_preceding_annual_can_open_financials_on_first_run(
    target, amended, indexed, old_cover_denied
):
    store = _Store()
    quarterly = sec._filing(published=None)
    rows = {
        _ACC_A: ("10-Q", _ACCEPTED, str(quarterly.report_end), "quarter.htm"),
        _FY: _PRIOR_YEAR,
        _OLDER_FY: _OLDER_YEAR,
    }
    if amended:
        rows[_ACC_B] = ("10-K/A", "2026-03-03T20:00:00Z", "2025-12-31", "amend.htm")
    wire = _native(
        store, target, rows=rows, indexed=(_ACC_A,) if indexed else (), preclose_recent=True
    )
    facts = loads(quarterly.capture.body)
    gaap = facts["facts"]["us-gaap"]
    for row in gaap["Revenues"]["units"]["USD"]:
        row["accn"] = _ACC_A
    gaap["StockholdersEquity"] = {
        "units": {"USD": [{"accn": _ACC_A, "form": "10-Q", "end": "2026-09-30", "val": 80}]}
    }
    gaap["OperatingIncomeLoss"] = {
        "units": {
            "USD": [
                {"accn": accession, "form": form, "start": start, "end": end, "val": value}
                for accession, form, start, end, value in (
                    (_ACC_A, "10-Q", "2026-07-01", "2026-09-30", 30),
                    (_ACC_A, "10-Q", "2025-07-01", "2025-09-30", 20),
                    (_ACC_A, "10-Q", "2026-01-01", "2026-09-30", 90),
                    (_ACC_A, "10-Q", "2025-01-01", "2025-09-30", 70),
                    (_FY, "10-K", "2025-01-01", "2025-12-31", 120),
                    (_FY, "10-K", "2024-01-01", "2024-12-31", 110),
                )
            ]
        }
    }
    wire.facts_override = facts
    proof = read_sec_intake_current(store).checkpoint.identity
    original_key = SEC_ORIGINAL_OBJECT_PREFIX + proof.submissions[_CIK].body_sha256
    read_count = store.get_keys.count(original_key)
    if old_cover_denied:
        wire.fail_cover = _FY
        wire.fail_cover_status = 403
    wire.clock = target.price_close_at + timedelta(minutes=10)
    result = wire.source.advance_periodic_filings(
        target, deadline=wire.clock + timedelta(minutes=20), max_filings=1
    )
    assert result.plan.requested == ((_CIK, _ACC_A),)
    assert result.outcomes == {(_CIK, _ACC_A): "ready"}
    assert store.get_keys.count(original_key) - read_count == 1
    state = result.checkpoint.checkpoint
    assert state.pending == (((_CIK, _ACC_B),) if amended else ())
    originals = state.issuers[_CIK].filings
    assert set(originals) == {_ACC_A, _FY}
    assert originals[_ACC_A].acquisition == "ready"
    assert originals[_FY].index is not None
    assert originals[_FY].cover is None
    assert originals[_FY].acquisition is None
    assert wire.starts.count(_SUBMISSIONS) == 1  # The already observed preclose original suffices.
    assert wire.starts.count(_FACTS) == 1
    assert len([url for url in wire.starts if "/Archives/edgar/data/" in url]) == 3
    assert SecFilingDocumentQuery(_CIK, _FY, _PRIOR_YEAR[3]).url not in wire.starts
    assert not any(_OLDER_FY in url or "older.htm" in url for url in wire.starts)

    # Reopen the real existing reader using only the producer's persisted originals.
    calls = wire.starts[:]
    replayed = read_fixed_us_sec_financial(store, target, cutoff=wire.clock)
    assert replayed is not None
    observations = replayed.sec.by_issuer[_CIK]
    assert observations.periodic_period_end == date(2026, 9, 30)
    (quarter_revenue,) = [
        row for row in observations.periodic if row.metric == "revenue" and row.basis == "quarter"
    ]
    assert quarter_revenue.current.amount == 120
    assert quarter_revenue.prior.amount == 100
    fund = replayed.operands_by_instrument["us:alpaca:class-c"]
    assert fund.equity.amount_usd == 80
    if amended:
        assert (
            fund.annual is None
        )  # Use only the prior fiscal dates, not unresolved amended amounts.
    else:
        assert fund.annual.amount_usd == 140
    assert wire.starts == calls
    assert (
        read_fixed_us_sec_financial(
            store,
            target,
            cutoff=originals[_FY].index.received_at - timedelta(microseconds=1),
        )
        is None
    )


@pytest.mark.parametrize("already_ready", [False, True])
def test_preceding_amendment_uses_normal_queue_without_refetching_quarter(target, already_ready):
    store = _Store()
    amendment = ("10-K/A", "2026-03-03T20:00:00Z", "2025-12-31", "amend.htm")
    old_amendment = f"{_CIK}-25-000099"
    rows = {
        _ACC_A: ("10-Q", _ACCEPTED, "2026-09-30", "quarter.htm"),
        _FY: _PRIOR_YEAR,
        _OLDER_FY: _OLDER_YEAR,
        old_amendment: ("10-K/A", "2025-03-03T20:00:00Z", "2024-12-31", "old_amend.htm"),
    }
    if not already_ready:
        rows[_ACC_B] = amendment
    wire = _native(store, target, rows=rows, indexed=(_ACC_A,), preclose_recent=True)
    first = wire.source.advance_periodic_filings(
        target, deadline=target.price_close_at, max_filings=1
    )
    before = first.checkpoint.checkpoint.issuers[_CIK]
    assert before.filings[_ACC_A].acquisition == "ready"
    assert first.checkpoint.checkpoint.pending == (() if already_ready else ((_CIK, _ACC_B),))
    unrelated = ((sec._OTHER, _FY),) if already_ready else ()
    if already_ready:
        wire.rows[_ACC_B] = amendment
        named = USSecIdentityTarget(target.listing)
        write_sec_intake_current(
            store,
            first.checkpoint.checkpoint.model_copy(update={"pending": unrelated}),
            previous=first.checkpoint,
        )
    start = len(wire.starts)
    wire.fail_cover = _ACC_B
    partial = wire.source.advance_periodic_filings(
        USSecIdentityTarget(target.listing) if already_ready else target,
        deadline=target.price_close_at,
        max_filings=1,
        research_listing=("XNAS", "GOOG") if already_ready else None,
    )
    assert partial.outcomes == {(_CIK, _ACC_B): "cover_unavailable"}
    assert partial.checkpoint.checkpoint.pending == (*unrelated, (_CIK, _ACC_B))
    assert partial.checkpoint.checkpoint.issuers[_CIK].filings[_ACC_A] == before.filings[_ACC_A]
    amendment_index = SecFilingDocumentQuery(_CIK, _ACC_B).url
    amendment_cover = SecFilingDocumentQuery(_CIK, _ACC_B, amendment[3]).url
    assert [url for url in wire.starts[start:] if "/Archives/edgar/data/" in url] == [
        amendment_index,
        amendment_cover,
    ]
    assert wire.starts[start:].count(_SUBMISSIONS) == int(already_ready)
    assert _FACTS not in wire.starts[start:]
    wire.fail_cover = None
    start = len(wire.starts)
    complete = wire.source.advance_periodic_filings(
        USSecIdentityTarget(target.listing) if already_ready else target,
        deadline=target.price_close_at,
        max_filings=1,
        research_listing=("XNAS", "GOOG") if already_ready else None,
    )
    assert complete.research_latest == ("amendment_originals" if already_ready else None)
    assert complete.outcomes == {(_CIK, _ACC_B): "amendment_originals"}
    assert complete.checkpoint.checkpoint.pending == unrelated
    issuer = complete.checkpoint.checkpoint.issuers[_CIK]
    assert issuer.filings[_ACC_A] == before.filings[_ACC_A]
    assert issuer.companyfacts == before.companyfacts
    assert issuer.filings[_ACC_B].acquisition == "amendment_originals"
    assert old_amendment not in issuer.filings
    assert [url for url in wire.starts[start:] if "/Archives/edgar/data/" in url] == [
        amendment_cover
    ]
    assert wire.starts[start:].count(_SUBMISSIONS) == int(already_ready)
    assert _FACTS not in wire.starts[start:]
    if already_ready:
        start = len(wire.starts)
        repeated = wire.source.advance_periodic_filings(
            named, deadline=target.price_close_at, max_filings=1, research_listing=("XNAS", "GOOG")
        )
        assert repeated.research_latest == "already_saved"
        assert repeated.checkpoint == complete.checkpoint
        assert wire.starts[start:] == [_SUBMISSIONS]


def test_retry_keeps_the_trigger_pending_without_refetching_proved_originals(target):
    store = _Store()
    wire = _native(
        store,
        target,
        rows={
            _ACC_A: ("10-Q", _ACCEPTED, "2026-09-30", "quarter.htm"),
            _FY: _PRIOR_YEAR,
        },
        indexed=(_ACC_A,),
    )
    wire.bad_end = _FY
    first = wire.source.advance_periodic_filings(
        target, deadline=target.price_close_at, max_filings=1
    )
    assert first.outcomes == {(_CIK, _ACC_A): "preceding_10k_unavailable"}
    assert first.checkpoint.checkpoint.pending == ((_CIK, _ACC_A),)
    orig = first.checkpoint.checkpoint.issuers[_CIK].filings
    assert orig[_ACC_A].acquisition is None
    assert orig[_ACC_A].cover is not None
    assert orig[_FY].index is None
    assert orig[_FY].cover is None

    wire.bad_end = None
    second = wire.source.advance_periodic_filings(
        target, deadline=target.price_close_at, max_filings=1
    )
    assert second.outcomes == {(_CIK, _ACC_A): "ready"}
    assert second.checkpoint.checkpoint.pending == ()
    assert wire.starts.count(orig[_ACC_A].index.url) == 1
    assert wire.starts.count(orig[_ACC_A].cover.url) == 1
    assert wire.starts.count(SecFilingDocumentQuery(_CIK, _FY).url) == 2
    assert wire.starts.count(_FACTS) == 1


@pytest.mark.parametrize(
    "blocked_year",
    [
        {_FY: ("10-K/A", "2026-02-03T20:00:00Z", "2025-12-31", "amend.htm")},
        {_FY: _PRIOR_YEAR, _ACC_B: ("10-K", "2026-03-03T20:00:00Z", "2025-12-31", "other.htm")},
        {_FY: ("10-K", _ACCEPTED_2, "2025-12-31", "submitted_too_late.htm")},
    ],
    ids=["amendment-only", "ambiguous-originals", "filed-after-quarter"],
)
def test_no_older_year_is_substituted_for_an_unusable_nearest_year(target, blocked_year):
    store = _Store()
    wire = _native(
        store,
        target,
        rows={
            _ACC_A: ("10-Q", _ACCEPTED, "2026-09-30", "quarter.htm"),
            _OLDER_FY: _OLDER_YEAR,
            **blocked_year,
        },
        indexed=(_ACC_A,),
    )
    result = wire.source.advance_periodic_filings(
        target, deadline=target.price_close_at, max_filings=1
    )
    assert result.outcomes == {(_CIK, _ACC_A): "ready"}  # This is raw acquisition only.
    assert set(result.checkpoint.checkpoint.issuers[_CIK].filings) == {_ACC_A}
    assert len([url for url in wire.starts if "/Archives/edgar/data/" in url]) == 2
    assert read_fixed_us_sec_financial(store, target, cutoff=target.price_close_at) is None


def test_two_pending_quarters_share_one_bridge_for_the_newest_reporting_period(target):
    store = _Store()
    wire = _native(
        store,
        target,
        rows={
            _ACC_A: ("10-Q", _ACCEPTED, "2026-09-30", "quarter.htm"),
            _ACC_B: ("10-Q/A", _ACCEPTED_2, "2025-09-30", "old-amendment.htm"),
            _FY: _PRIOR_YEAR,
            _OLDER_FY: _OLDER_YEAR,
        },
        indexed=(_ACC_A, _ACC_B),
    )
    advance = wire.source.advance_periodic_filings(
        target, deadline=target.price_close_at, max_filings=2
    )
    assert advance.plan.requested == ((_CIK, _ACC_A), (_CIK, _ACC_B))
    assert advance.outcomes == {(_CIK, _ACC_A): "ready", (_CIK, _ACC_B): "ready"}
    assert set(advance.checkpoint.checkpoint.issuers[_CIK].filings) == {_ACC_A, _ACC_B, _FY}
    assert len([url for url in wire.starts if "/Archives/edgar/data/" in url]) == 5
    assert wire.starts.count(_FACTS) == 1


@pytest.mark.parametrize("with_quarter", [False, True])
def test_a_requested_annual_remains_pending_without_its_own_cover(target, with_quarter):
    store = _Store()
    rows = {_FY: _PRIOR_YEAR}
    if with_quarter:
        rows[_ACC_A] = ("10-Q", _ACCEPTED, "2026-09-30", "quarter.htm")
    wire = _native(store, target, rows=rows, preclose_recent=True)
    wire.fail_cover = _FY
    advance = wire.source.advance_periodic_filings(
        target, deadline=target.price_close_at, max_filings=len(rows)
    )

    expected = {(_CIK, _FY): "cover_unavailable"}
    if with_quarter:
        expected[_CIK, _ACC_A] = "ready"
    assert advance.outcomes == expected
    state = read_sec_intake_current(store).checkpoint
    original = state.issuers[_CIK].filings[_FY]
    assert original.index is not None
    assert original.cover is None
    assert original.acquisition is None
    assert state.pending == ((_CIK, _FY),)
    assert SecFilingDocumentQuery(_CIK, _FY, _PRIOR_YEAR[3]).url in wire.starts
    assert wire.starts.count(_FACTS) == int(with_quarter)


def test_no_spare_slots_never_open_unqueued_historic_originals(target):
    store = _Store()
    wire = _native(
        store,
        target,
        rows={
            _ACC_A: ("10-Q", _ACCEPTED, "2026-09-30", "quarter.htm"),
            _FY: _PRIOR_YEAR,
        },
        indexed=(),
        preclose_recent=True,
    )
    result = wire.source.advance_periodic_filings(
        target, deadline=target.price_close_at, max_filings=0
    )
    assert result.checkpoint.checkpoint.scanned_through == _FILING_DAY
    assert result.checkpoint.checkpoint.issuers == {}
    assert result.outcomes == {}
    assert _FACTS not in wire.starts
    assert not any("/Archives/edgar/data/" in url for url in wire.starts)


def test_actual_filing_attempts_rotate_when_deadline_interrupts_a_full_plan(target):
    # With four issuers, a cap of two and time for one request, rotating the
    # whole planned pair would keep every second issuer from ever starting.
    issuers = [
        (f"{i:010}", symbol, f"{i:010}-26-000011")
        for i, symbol in enumerate(("ONE", "TWO", "THREE", "FOUR"), 100)
    ]
    target = USSecDailyTarget(
        sec._master(
            listings=tuple(("XNAS", symbol, f"us:alpaca:{symbol}") for _, symbol, _ in issuers)
        ),
        target.price_close_at,
    )
    submissions = {
        SecEdgarQuery("submissions", cik).url: (cik, symbol, accession)
        for cik, symbol, accession in issuers
    }
    indices = {
        SecFilingDocumentQuery(cik, accession).url: (cik, accession)
        for cik, _, accession in issuers
    }
    initial = tuple(indices.values())
    store = _Store()
    now = target.price_close_at + timedelta(minutes=5)
    deadline = now + timedelta(minutes=2)
    attempts = []

    def wait(seconds):
        nonlocal now
        now += timedelta(seconds=seconds)

    def respond(request):
        nonlocal now
        url = str(request.url)
        if url == SEC_TICKER_EXCHANGE_URL:
            return _whole(
                request,
                {
                    "fields": ["cik", "name", "ticker", "exchange"],
                    "data": [[int(cik), symbol, symbol, "Nasdaq"] for cik, symbol, _ in issuers],
                },
            )
        if url == _QUARTER.directory_url:
            return _whole(
                request,
                {
                    "directory": {"name": _QUARTER.path, "item": [{"name": "master.20261125.idx"}]},
                },
            )
        if url in submissions:
            cik, symbol, accession = submissions[url]
            return _whole(
                request,
                {
                    "cik": int(cik),
                    "tickers": [symbol],
                    "exchanges": ["Nasdaq"],
                    "filings": {
                        "files": [],
                        "recent": {
                            "accessionNumber": [accession],
                            "form": ["10-Q"],
                            "acceptanceDateTime": [_ACCEPTED],
                            "reportDate": ["2026-09-30"],
                            "primaryDocument": ["quarter.htm"],
                        },
                    },
                },
            )
        if url in indices:
            attempts.append(indices[url])
            # Keep time to commit the checkpoint, but not to start another filing.
            now = deadline - timedelta(seconds=19)
            return _whole(request, {}, status=404)
        pytest.fail("unexpected source request in the bounded retry fixture")

    source = USSecDailySource(
        store,
        USSecSourceConfig(contact_email="team@baibai.test"),
        MockTransport(respond),
        clock=lambda: now,
        wait=wait,
        monotonic_clock=lambda: now.timestamp(),
    )
    assert source.capture_identity(target, deadline=deadline) == "updated"
    before = read_sec_intake_current(store)
    assert before is not None
    write_sec_intake_current(
        store,
        before.checkpoint.model_copy(update={"scanned_through": _FILING_DAY, "pending": initial}),
        previous=before,
    )

    for _ in initial:
        deadline = now + timedelta(minutes=2)
        advance = source.advance_periodic_filings(target, deadline=deadline, max_filings=2)
        assert len(advance.plan.requested) == 2  # The planning cap is not the actual attempt count.
        assert advance.outcomes == {attempts[-1]: "index_unavailable"}
        assert advance.checkpoint is not None
        assert set(advance.checkpoint.checkpoint.pending) == set(initial)
    assert tuple(attempts) == initial


@pytest.mark.parametrize("status", [404, 403, 429], ids=["request-window", "denied", "limited"])
def test_unstarted_filing_keeps_priority_within_the_same_issuer(target, monkeypatch, status):
    rows = {
        _ACC_A: ("10-Q", _ACCEPTED, "2026-09-30", "quarter.htm"),
        _ACC_B: ("10-Q/A", _ACCEPTED_2, "2026-06-30", "old-amendment.htm"),
    }
    first, second = ((_CIK, accession) for accession in rows)
    first_index, second_index = (SecFilingDocumentQuery(*key).url for key in (first, second))
    respond = _ExpectedArchive.request
    deadline = target.price_close_at

    def stop_after_first(archive, request):
        if str(request.url) == first_index:
            archive.starts.append(first_index)
            if status == 404:
                # The filing and checkpoint window remains open, but no new provider call fits.
                archive.clock = deadline - timedelta(seconds=30)
            return _whole(request, {}, status=status)
        return respond(archive, request)

    store = _Store()
    with monkeypatch.context() as active:
        active.setattr(_ExpectedArchive, "request", stop_after_first)
        wire = _native(store, target, rows=rows, preclose_recent=True)
    result = wire.source.advance_periodic_filings(target, deadline=deadline, max_filings=2)
    assert result.plan.requested == (first, second)
    assert wire.starts.count(first_index) == 1
    assert second_index not in wire.starts
    assert result.outcomes == {first: "index_unavailable"}
    assert result.checkpoint.checkpoint.pending == (second, first)
    assert _ACC_B not in result.checkpoint.checkpoint.issuers[_CIK].filings

    if status == 404:
        next_run = wire.source.advance_periodic_filings(
            target, deadline=deadline + timedelta(minutes=5), max_filings=1
        )
        assert next_run.plan.requested == (second,)
        assert next_run.outcomes == {second: "ready"}
        assert next_run.checkpoint.checkpoint.pending == (first,)


def test_blocked_submissions_refresh_does_not_count_its_filings_as_attempted(target, monkeypatch):
    store = _Store()
    deadline = target.price_close_at
    respond = _ExpectedArchive.request
    delay = False

    def slow_directory(archive, request):
        result = respond(archive, request)
        if delay and str(request.url) == _QUARTER.directory_url:
            archive.clock = deadline - timedelta(seconds=30)
        return result

    with monkeypatch.context() as active:
        active.setattr(_ExpectedArchive, "request", slow_directory)
        wire = _native(store, target)  # The retained Submissions predates both accessions.
    first, second = ((_CIK, accession) for accession in wire.rows)
    discovered = wire.source.advance_periodic_filings(target, deadline=deadline, max_filings=0)
    assert discovered.plan.requested == ()
    assert discovered.outcomes == {}
    assert discovered.checkpoint.checkpoint.pending == (first, second)
    delay = True
    start = len(wire.starts)

    result = wire.source.advance_periodic_filings(target, deadline=deadline, max_filings=1)
    assert result.plan.requested == (first,)
    assert wire.starts[start:] == [_QUARTER.directory_url]
    assert result.outcomes == {}
    assert result.checkpoint.checkpoint.pending == (first, second)


def test_named_research_repairs_latest_before_cursor_once_without_replacing_other_receipts(
    target, monkeypatch
):
    store = _Store()
    wire = _native(store, target, rows={_ACC_B: _PRIOR_YEAR})
    first = wire.source.advance_periodic_filings(
        target, deadline=target.price_close_at, max_filings=1
    )
    # Even stale/out-of-scope entries are owned by the ordinary queue, not this request.
    unrelated = ((sec._OTHER, _FY), (_CIK, _ACC_B))
    before = first.checkpoint.checkpoint.model_copy(update={"pending": unrelated})
    write_sec_intake_current(store, before, previous=first.checkpoint)
    original_key = SEC_ORIGINAL_OBJECT_PREFIX + before.issuers[_CIK].submissions.body_sha256
    original_get = store.get_verified_object

    def verified(key, **kwargs):
        assert key != original_key, "named research must use the newly verified Submissions"
        return original_get(key, **kwargs)

    monkeypatch.setattr(store, "get_verified_object", verified)
    assert before.issuers[_CIK].filings[_ACC_B].acquisition == "ready"
    # The prior indexed day and the issuer are known; its new quarter is absent from both.
    wire.rows[_ACC_A] = ("10-Q", _ACCEPTED, "2026-09-30", "quarter.htm")
    future = f"{_CIK}-26-000099"
    wire.rows[future] = ("10-Q", "2027-01-30T16:00:00Z", "2026-12-31", "future.htm")
    named = USSecIdentityTarget(target.listing)
    start = len(wire.starts)
    result = wire.source.advance_periodic_filings(
        named, deadline=target.price_close_at, max_filings=1, research_listing=("XNAS", "GOOG")
    )
    assert result.research_latest == "ready"
    assert result.outcomes == {(_CIK, _ACC_A): "ready"}
    after = read_sec_intake_current(store).checkpoint
    assert (after.scanned_through, after.last_daily_index, after.pending) == (
        before.scanned_through,
        before.last_daily_index,
        unrelated,
    )
    assert set(after.issuers[_CIK].filings) == {_ACC_A, _ACC_B}
    assert after.issuers[_CIK].filings[_ACC_B] == before.issuers[_CIK].filings[_ACC_B]
    assert _QUARTER.directory_url not in wire.starts[start:]
    assert sec_daily_index_url(_FILING_DAY) not in wire.starts[start:]
    assert wire.starts[start:].count(_SUBMISSIONS) == 1
    assert after.issuers[_CIK].submissions != before.issuers[_CIK].submissions
    start = len(wire.starts)
    count = store.put_keys.count(SEC_INTAKE_CURRENT_KEY)
    repeat = wire.source.advance_periodic_filings(
        named, deadline=target.price_close_at, max_filings=1, research_listing=("XNAS", "GOOG")
    )
    assert repeat.research_latest == "already_saved"
    assert wire.starts[start:] == [_SUBMISSIONS]
    assert store.put_keys.count(SEC_INTAKE_CURRENT_KEY) == count


def test_named_research_requires_current_listing_and_one_slot(target):
    store = _Store()
    wire = _native(store, target)
    before = read_sec_intake_current(store)
    start = len(wire.starts)
    for key, limit, status in [
        (("XNYS", "GOOG"), 1, "listing_unavailable"),
        (("XNAS", "GOOG"), 0, "budget_exhausted"),
    ]:
        result = wire.source.advance_periodic_filings(
            USSecIdentityTarget(target.listing),
            deadline=target.price_close_at,
            max_filings=limit,
            research_listing=key,
        )
        assert result.research_latest == status
        assert result.checkpoint == before
    assert len(wire.starts) == start


def test_named_research_does_not_use_identity_from_replaced_listing(target):
    store = _Store()
    wire = _native(store, target)
    before = read_sec_intake_current(store)
    start = len(wire.starts)
    writes = list(store.put_keys)
    rows = tuple(
        replace(row, instrument_id="us:alpaca:replacement") if row.key == ("XNAS", "GOOG") else row
        for row in target.listing.slice.rows
    )
    changed = replace(target.listing, slice=replace(target.listing.slice, rows=rows))
    named = USSecIdentityTarget(changed)
    # The ordinary prior-directory observation contract remains independent of
    # the current listing. Named acquisition instead needs its exact identity.
    assert named.current_identity(before.checkpoint, cutoff=target.price_close_at) is not None
    result = wire.source.advance_periodic_filings(
        named,
        deadline=target.price_close_at,
        max_filings=1,
        research_listing=("XNAS", "GOOG"),
    )
    assert result.research_latest == "listing_unavailable"
    assert result.checkpoint == before
    assert len(wire.starts) == start
    assert store.put_keys == writes


def test_named_research_rejects_an_ambiguous_listing_without_a_provider_request(
    target, monkeypatch
):
    monkeypatch.setattr(sec, "_ALPHABET", [*sec._ALPHABET, [123456, "Other", "GOOG", "Nasdaq"]])
    store = _Store()
    wire = _native(store, target)
    start = len(wire.starts)
    before = read_sec_intake_current(store)
    result = wire.source.advance_periodic_filings(
        USSecIdentityTarget(target.listing),
        deadline=target.price_close_at,
        max_filings=1,
        research_listing=("XNAS", "GOOG"),
    )
    assert result.research_latest == "listing_unavailable"
    assert result.checkpoint == before
    assert len(wire.starts) == start


@pytest.mark.parametrize(
    "mode", ["annual", "newer_quarter", "lost_read", "denied", "saved_annual", "saved_no_exact"]
)
def test_annual_q4_release_is_optional_and_keeps_the_periodic_checkpoint(target, monkeypatch, mode):
    store = _Store()
    # ADI values from the exact official table, with the issuer identity of this mock roster.
    annual, release, older = _ACC_A, _ACC_B, _OLDER_FY
    form = "10-K"
    index_query = SecFilingDocumentQuery(_CIK, release)
    exhibit_query = SecFilingDocumentQuery(_CIK, release, "adiq426exhibit991.htm")
    index_body = release_fixture._INDEX.replace(
        release_fixture._EXHIBIT_QUERY.url.removeprefix("https://www.sec.gov").encode(),
        exhibit_query.url.removeprefix("https://www.sec.gov").encode(),
    ).replace(release_fixture._RELEASE.encode(), release.encode())
    rows = {
        annual: (form, "2026-11-24T21:00:00Z", "2026-10-31", "year.htm"),
        release: ("8-K", "2026-11-24T12:03:22Z", "2026-11-24", "current.htm"),
        older: ("10-K", "2025-11-25T21:00:00Z", "2025-11-01", "older.htm"),
    }
    saved_first = mode.startswith("saved_")
    announce_release = [not saved_first]
    if mode == "saved_no_exact":
        index_body = index_body.replace(b"EX-99.1", b"EX-99.2")
    if mode == "newer_quarter":
        rows[_FY] = ("10-Q", _ACCEPTED_2, "2026-11-22", "newer.htm")

    class ReleaseArchive(_ExpectedArchive):
        def request(self, request):
            url = str(request.url)
            if url in (index_query.url, exhibit_query.url):
                self.starts.append(url)
                self.times.append(self.clock)
                return _text(
                    request, index_body if url == index_query.url else release_fixture._EXHIBIT
                )
            response = super().request(request)
            if url != _SUBMISSIONS:
                return response
            payload = loads(response.read())
            recent = payload["filings"]["recent"]
            recent["items"] = [
                "2.02,9.01" if acc == release and announce_release[0] else ""
                for acc in recent["accessionNumber"]
            ]
            return _whole(request, payload)

    wire = ReleaseArchive(store, target, rows=rows, indexed={annual}, preclose_recent=True)
    assert wire.source.capture_identity(target, deadline=target.price_close_at) == "updated"
    previous = read_sec_intake_current(store)
    if mode in ("lost_read", "denied"):
        save = us_sec_source._save_sec_original
        failure = R2Error(
            "optional exhibit storage fault", http_status=403 if mode == "denied" else None
        )
        attempts = []

        def fail_optional_exhibit(store, receipt, **kwargs):
            query = getattr(receipt, "query", None)
            if query == exhibit_query:
                attempts.append(query)
                if mode == "lost_read":
                    raise failure from ReadTimeoutError(endpoint_url="https://r2.test")
                raise failure
            return save(store, receipt, **kwargs)

        monkeypatch.setattr(us_sec_source, "_save_sec_original", fail_optional_exhibit)
        puts = store.put_keys.count(SEC_INTAKE_CURRENT_KEY)
        with pytest.raises(R2Error) as caught:
            wire.source.advance_periodic_filings(
                target, deadline=target.price_close_at, max_filings=1
            )
        assert caught.value is failure
        assert attempts == [exhibit_query]
        saved = read_sec_intake_current(store)
        if mode == "denied":
            assert saved == previous
            assert store.put_keys.count(SEC_INTAKE_CURRENT_KEY) == puts
        else:
            assert store.put_keys.count(SEC_INTAKE_CURRENT_KEY) == puts + 1
            assert saved.checkpoint.scanned_through == previous.checkpoint.scanned_through
            assert saved.checkpoint.pending == previous.checkpoint.pending
            confirmed = saved.checkpoint.issuers[_CIK].filings[annual]
            assert confirmed.acquisition == "ready"
            assert confirmed.year_end_release is None
        return
    result = wire.source.advance_periodic_filings(
        target, deadline=target.price_close_at, max_filings=1
    )
    assert result.outcomes == {(_CIK, annual): "ready"}
    original_checkpoint = read_sec_intake_current(store)
    if saved_first:
        original = original_checkpoint.checkpoint.issuers[_CIK].filings[annual]
        assert original.year_end_release is None
        announce_release[0] = True
        started = len(wire.starts)
        # A normal market advance must not revisit this completed 10-K.
        regular = wire.source.advance_periodic_filings(
            target, deadline=target.price_close_at, max_filings=1
        )
        assert regular.checkpoint == original_checkpoint
        assert wire.starts[started:] == [_QUARTER.directory_url]
        started = len(wire.starts)
        named = USSecIdentityTarget(target.listing)
        repaired = wire.source.advance_periodic_filings(
            named, deadline=target.price_close_at, max_filings=1, research_listing=("XNAS", "GOOG")
        )
        if mode == "saved_no_exact":
            assert repaired.research_latest == "already_saved"
            assert repaired.checkpoint == original_checkpoint
            assert wire.starts[started:] == [_SUBMISSIONS, index_query.url]
            return
        assert repaired.research_latest == "ready"
        assert wire.starts[started:] == [_SUBMISSIONS, index_query.url, exhibit_query.url]
        assert repaired.checkpoint.checkpoint.pending == original_checkpoint.checkpoint.pending
        assert repaired.checkpoint.checkpoint.scanned_through == (
            original_checkpoint.checkpoint.scanned_through
        )
        ready = repaired.checkpoint.checkpoint.issuers[_CIK].filings[annual]
        assert ready == original.model_copy(update={"year_end_release": ready.year_end_release})
        assert ready.year_end_release is not None
        started = len(wire.starts)
        repeat = wire.source.advance_periodic_filings(
            named, deadline=target.price_close_at, max_filings=1, research_listing=("XNAS", "GOOG")
        )
        assert repeat.research_latest == "already_saved"
        assert repeat.checkpoint == repaired.checkpoint
        assert wire.starts[started:] == [_SUBMISSIONS]
        return
    issuer = original_checkpoint.checkpoint.issuers[_CIK]
    refs = issuer.filings[annual].year_end_release
    if mode == "newer_quarter":
        assert refs is None
        assert "year_end_release" not in issuer.filings[annual].model_dump()
        assert index_query.url not in wire.starts
        assert exhibit_query.url not in wire.starts
        return
    assert refs is not None
    assert issuer.submissions is not None
    assert tuple(wire.starts[-2:]) == (index_query.url, exhibit_query.url)
    assert wire.starts.count(_FACTS) == 1
    assert wire.starts.count(index_query.url) == wire.starts.count(exhibit_query.url) == 1
    sub = read_saved_sec_json(store, issuer.submissions, SecEdgarQuery("submissions", _CIK))
    selected = read_sec_periodic_submission_metadata(sub, annual, cutoff=target.price_close_at)
    assert selected is not None
    before = tuple(wire.starts)
    shared = {
        "annual": selected,
        "submissions": sub,
        "prior_end": date(2025, 11, 1),
        "expected_annual_revenue_usd": release_fixture._REVENUE_USD,
        "expected_annual_operating_income_usd": release_fixture._INCOME_USD,
    }
    assert (
        read_retained_sec_year_end_release(store, refs, cutoff=refs.index.received_at, **shared)
        is None
    )
    result_value = read_retained_sec_year_end_release(
        store, refs, cutoff=target.price_close_at, **shared
    )
    assert result_value is not None
    assert result_value.exhibit_sha256 == refs.exhibit.body_sha256
    assert result_value.prior_operating_income_usd == 945_212_000
    assert tuple(wire.starts) == before


@pytest.mark.parametrize("case", ["mismatched_listing", "identity_missing", "empty_scope"])
def test_exact_saved_identity_unavailable_does_not_plan_or_change_pending(
    target, monkeypatch, case
):
    store, wire, target, _, _ = _known_and_cold(target, monkeypatch, cold_has_filing=True)
    initial = read_sec_intake_current(store)
    assert initial is not None
    before = write_sec_intake_current(
        store,
        initial.checkpoint.model_copy(update={"pending": ((_CIK, _ACC_A),)}),
        previous=initial,
    )
    if case == "mismatched_listing":
        rows = tuple(
            replace(row, instrument_id="us:alpaca:replacement")
            if row.key == ("XNAS", "GOOG")
            else row
            for row in target.listing.slice.rows
        )
        target = USSecIdentityTarget(
            replace(target.listing, slice=replace(target.listing.slice, rows=rows))
        )
        assert target.current_identity(before.checkpoint, cutoff=wire.clock) is not None
    elif case == "identity_missing":
        # A checkpoint may have pending work before any usable identity receipt.
        # Seed that initial state rather than deleting a verified identity.
        store = _Store()
        before = write_sec_intake_current(
            store, before.checkpoint.model_copy(update={"identity": None}), previous=None
        )
        wire = _ExpectedArchive(store, target)
    else:
        match_directory = us_sec_source.match_sec_directory

        def no_match(*args, **kwargs):
            return replace(match_directory(*args, **kwargs), by_listing={})

        monkeypatch.setattr(us_sec_source, "match_sec_directory", no_match)

    def forbidden(*args, **kwargs):
        pytest.fail("unavailable fixed identity must not replan the existing queue")

    monkeypatch.setattr(us_sec_source, "plan_us_sec_intake", forbidden)
    starts = list(wire.starts)
    puts = list(store.put_keys)
    advanced = wire.source.advance_periodic_filings(
        target, deadline=wire.clock + timedelta(minutes=2), max_filings=64, exact_listing=True
    )
    assert advanced.exact_identity_unavailable
    assert advanced.checkpoint == read_sec_intake_current(store) == before
    assert advanced.plan.requested == ()
    assert advanced.plan.deferred == before.checkpoint.pending
    assert advanced.plan.scanned_through == before.checkpoint.scanned_through
    assert not advanced.outcomes
    assert wire.starts == starts
    assert store.put_keys == puts
