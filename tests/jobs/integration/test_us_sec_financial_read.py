"""Fixed, locally acquired originals can be replayed without inventing fiscal periods."""

import json
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from uuid import UUID

import pytest
from tests.engine.data_collection.providers.test_sec_edgar_native import _Store
from tests.engine.machine_analysis.observations.financials import test_sec_filing_cover as cover
from tests.engine.machine_analysis.observations.financials import test_us_sec_inputs as sec
from tests.jobs.integration.test_us_sec_source import _source
from tests.jobs.integration.test_us_sec_source import target as target

from baibai_engine.data_collection.providers.sec_edgar import (
    SEC_TICKER_EXCHANGE_URL,
    SecEdgarQuery,
    capture_sec_edgar,
)
from baibai_engine.data_collection.providers.sec_edgar_native import (
    SecFilingReceipts,
    SecIssuerReceipts,
    SecPrecloseIdentity,
    SecRawReceipt,
    read_sec_intake_current,
    write_sec_intake_current,
    write_sec_original,
)
from baibai_engine.machine_analysis.observations.financials.sec_companyfacts import (
    SecCompanyFactsCapture,
    sec_filing_index_url,
)
from baibai_engine.machine_analysis.observations.financials.sec_periodic_input import (
    SecFilingIndexCapture,
    read_sec_public_filing_index,
)
from baibai_engine.storage.objects.r2 import R2OperationStopped
from baibai_jobs.integration.us_sec_daily import USSecDailyTarget
from baibai_jobs.integration.us_sec_financial_read import (
    USSecIssuerPeriods,
    read_fixed_us_sec_financial,
)
from baibai_jobs.integration.us_sec_source import _save_sec_json, read_saved_sec_json


@pytest.fixture
def originals(target):
    store = _Store()
    source, _ = _source(store, target)
    assert source.capture_identity(target, deadline=target.price_close_at) == "updated"
    fixed = read_sec_intake_current(store)
    stamp = target.price_close_at + timedelta(minutes=10)
    cik = sec._CIK
    periodic = sec._filing(received=stamp, published=None)
    filing = periodic.filing
    accession = filing.accession
    document = "example-10q.htm"
    annual_accession = f"{cik}-26-000020"
    annual_end = date(2025, 12, 31)
    annual_accepted = datetime(2026, 2, 1, 20, tzinfo=UTC)

    def acquire(endpoint, body, attempt):
        receipt = capture_sec_edgar(
            SecEdgarQuery(endpoint, cik),
            transport=sec._transport(body),
            contact_email="team@baibai.test",
            attempt_id=UUID(int=attempt),
            clock=lambda: stamp,
        )
        return receipt, _save_sec_json(store, receipt)

    recent, recent_ref = acquire(
        "submissions",
        {
            "cik": int(cik),
            "tickers": ["GOOG", "GOOGL"],
            "exchanges": ["Nasdaq"],
            "filings": {
                "files": [],
                "recent": {
                    "accessionNumber": [accession, annual_accession],
                    "form": ["10-Q", "10-K"],
                    "acceptanceDateTime": [
                        filing.accepted_at.isoformat(),
                        annual_accepted.isoformat(),
                    ],
                    "reportDate": [periodic.report_end.isoformat(), annual_end.isoformat()],
                    "primaryDocument": [document, "example-10k.htm"],
                },
            },
        },
        11,
    )
    facts = json.loads(periodic.capture.body)
    facts["facts"]["us-gaap"]["StockholdersEquity"] = {
        "units": {
            "USD": [
                {
                    "end": periodic.report_end.isoformat(),
                    "accn": accession,
                    "form": "10-Q",
                    "val": 80,
                }
            ]
        }
    }
    facts["facts"]["us-gaap"]["OperatingIncomeLoss"] = {
        "units": {
            "USD": [
                {"accn": ident, "form": form, "start": str(start), "end": str(end), "val": val}
                for ident, form, start, end, val in (
                    (accession, "10-Q", periodic.current_quarter.start, periodic.report_end, 30),
                    (
                        accession,
                        "10-Q",
                        periodic.prior_quarter.start,
                        periodic.prior_quarter.end,
                        20,
                    ),
                    (accession, "10-Q", periodic.current_fiscal_start, periodic.report_end, 90),
                    (
                        accession,
                        "10-Q",
                        periodic.prior_fiscal_start,
                        periodic.prior_quarter.end,
                        70,
                    ),
                    (annual_accession, "10-K", date(2025, 1, 1), annual_end, 120),
                    (annual_accession, "10-K", date(2024, 1, 1), date(2024, 12, 31), 110),
                )
            ]
        }
    }
    captured, facts_ref = acquire("companyfacts", facts, 12)
    filing = replace(filing, receipt_id=recent.receipt_id)
    index_url = sec_filing_index_url(cik, accession)
    index_body = (
        f"<html><head><title>EDGAR Filing Documents for {accession}</title></head>"
        '<body><div class="formGrouping"><div class="infoHead">Period of Report</div>'
        f'<div class="info">{periodic.report_end}</div></div>'
        f'<a href="{accession}.txt">Complete submission text file</a></body></html>'
    ).encode()
    cover_body = cover._capture(
        cover._row("Common Stock", symbol="GOOG", venue="Nasdaq"),
        contexts=cover._context(cik=cik),
    ).body

    def html_ref(url, raw, captured_at):
        ref = SecRawReceipt(
            url=url,
            received_at=captured_at,
            status_code=200,
            size=len(raw),
            body_sha256=sha256(raw).hexdigest(),
            headers=(("Content-Type", "text/html"),),
        )
        write_sec_original(store, ref, raw)
        return ref

    index = html_ref(index_url, index_body, stamp + timedelta(seconds=1))
    annual_body = index_body.replace(accession.encode(), annual_accession.encode()).replace(
        str(periodic.report_end).encode(), str(annual_end).encode()
    )
    annual_index = html_ref(sec_filing_index_url(cik, annual_accession), annual_body, stamp)
    primary_url = index_url.rsplit("/", 1)[0] + "/" + document
    front_page = html_ref(primary_url, cover_body, stamp + timedelta(seconds=2))
    points = SecIssuerReceipts(
        submissions=recent_ref,
        companyfacts=facts_ref,
        filings={
            accession: SecFilingReceipts(index=index, cover=front_page),
            annual_accession: SecFilingReceipts(index=annual_index),
        },
    )
    write_sec_intake_current(
        store,
        fixed.checkpoint.model_copy(update={"issuers": {cik: points}}),
        previous=fixed,
    )
    cutoff = front_page.received_at + timedelta(minutes=5)
    verified = read_sec_public_filing_index(
        SecFilingIndexCapture(
            index.url,
            index.url,
            index.received_at,
            200,
            True,
            False,
            index.body_sha256,
            index_body,
            index.headers,
        ),
        filing=filing,
        cutoff=cutoff,
    )
    return (
        store,
        replace(
            periodic,
            capture=SecCompanyFactsCapture(
                captured.receipt_id,
                captured.received_at,
                captured.body_sha256,
                captured.body,
            ),
            filing=filing,
            publicly_observed_by=verified,
        ),
        front_page,
        cutoff,
    )


def test_original_filing_and_cover_are_replayed_only_at_their_actual_clocks(target, originals):
    store, period, cover, cutoff = originals

    def confirmed(cik, refs, *, cutoff):
        assert cik == sec._CIK
        assert period.capture.receipt_id == refs.companyfacts.receipt_id
        return USSecIssuerPeriods(period)

    result = read_fixed_us_sec_financial(
        store,
        target,
        cutoff=cutoff,
        previous_reference=None,
        read_periods=confirmed,
    )
    assert result is not None
    assert result.sec.cutoff == cutoff
    assert result.sec.by_issuer[sec._CIK].periodic_period_end == period.report_end
    (instrument,) = result.operands_by_instrument
    assert instrument == "us:alpaca:class-c"
    stock = result.operands_by_instrument[instrument]
    assert stock.common_stock is True
    assert stock.available_at == cover.received_at
    assert stock.equity.amount_usd == 80
    assert stock.annual is None
    before_cover = read_fixed_us_sec_financial(
        store,
        target,
        cutoff=cover.received_at - timedelta(microseconds=1),
        previous_reference=None,
        read_periods=confirmed,
    )
    assert before_cover is not None
    assert not before_cover.operands_by_instrument

    def no_read(*_, **__):
        pytest.fail("identical eligible originals should short-circuit")

    assert (
        read_fixed_us_sec_financial(
            store, target, cutoff=cutoff, previous_reference=result.reference, read_periods=no_read
        )
        is None
    )


def test_misdeclared_acceptance_cannot_inherit_pinned_source_identity(target, originals):
    store, period, _, cutoff = originals

    def forged(*_, **__):
        return USSecIssuerPeriods(
            replace(
                period,
                filing=replace(
                    period.filing, accepted_at=period.filing.accepted_at - timedelta(seconds=1)
                ),
            )
        )

    with pytest.raises(ValueError, match="different native Submissions"):
        read_fixed_us_sec_financial(
            store,
            target,
            cutoff=cutoff,
            previous_reference=None,
            read_periods=forged,
        )


def test_native_selection_reopens_reported_annual_and_quarter_periods_without_a_caller_selector(
    target, originals, monkeypatch
):
    store, period, cover, cutoff = originals
    result = read_fixed_us_sec_financial(store, target, cutoff=cutoff, previous_reference=None)
    assert result is not None
    issuer = result.sec.by_issuer[sec._CIK]
    assert issuer.periodic_period_end == period.report_end
    assert issuer.periodic_accession == period.filing.accession
    stock = result.operands_by_instrument["us:alpaca:class-c"]
    assert stock.available_at == cover.received_at
    assert stock.annual is not None
    assert stock.annual.amount_usd == 140
    assert stock.annual.period.end == period.report_end
    assert stock.annual.period.start == date(2025, 10, 1)

    def no_original_read(*_, **__):
        pytest.fail("same eligible proof must not read the native originals again")

    monkeypatch.setattr(store, "get_verified_object", no_original_read)
    assert (
        read_fixed_us_sec_financial(
            store, target, cutoff=cutoff, previous_reference=result.reference
        )
        is None
    )


def test_future_quarter_index_cannot_turn_a_known_fy_into_a_current_quarter(target, originals):
    store, period, _, _ = originals
    result = read_fixed_us_sec_financial(
        store, target, cutoff=period.capture.received_at, previous_reference=None
    )
    assert result is not None
    known = result.sec.by_issuer[sec._CIK]
    assert known.periodic_period_end == date(2025, 12, 31)
    assert known.periodic_accession != period.filing.accession
    assert not result.operands_by_instrument


def _observe_annual_amendment(store, report_end, *, received_at):
    """Only the changed native Submissions receipt exists; neither new index nor cover was read."""
    saved = read_sec_intake_current(store)
    checkpoint = saved.checkpoint
    refs = checkpoint.issuers[sec._CIK]
    query = SecEdgarQuery("submissions", sec._CIK)
    recent = read_saved_sec_json(store, refs.submissions, query)
    payload = json.loads(recent.body)
    accession = f"{sec._CIK}-26-009999"
    fields = payload["filings"]["recent"]
    fields["accessionNumber"].append(accession)
    fields["form"].append("10-K/A")
    fields["reportDate"].append(report_end.isoformat())
    fields["acceptanceDateTime"].append((received_at - timedelta(seconds=30)).isoformat())
    fields["primaryDocument"].append("amendment.htm")
    captured = capture_sec_edgar(
        query,
        transport=sec._transport(payload),
        contact_email="team@baibai.test",
        attempt_id=UUID(int=93),
        clock=lambda: received_at,
    )
    assert accession not in refs.filings
    advanced = refs.model_copy(update={"submissions": _save_sec_json(store, captured)})
    updated = checkpoint.model_copy(update={"issuers": {sec._CIK: advanced}})
    write_sec_intake_current(store, updated, previous=saved)


@pytest.mark.parametrize(
    ("amended_end", "ttm_expected"),
    [(date(2025, 12, 31), None), (date(2024, 12, 31), 140)],
)
def test_native_annual_amendment_blocks_only_the_ttm_input_for_its_exact_fy(
    target, originals, amended_end, ttm_expected
):
    store, period, _, cutoff = originals
    before = read_fixed_us_sec_financial(store, target, cutoff=cutoff, previous_reference=None)
    assert before is not None
    old = before.operands_by_instrument["us:alpaca:class-c"]
    assert old.annual.amount_usd == 140

    observed_at = cutoff + timedelta(minutes=1)
    _observe_annual_amendment(store, amended_end, received_at=observed_at)
    after = read_fixed_us_sec_financial(
        store, target, cutoff=observed_at, previous_reference=before.reference
    )
    assert after is not None
    issuer = after.sec.by_issuer[sec._CIK]
    assert issuer.periodic_accession == period.filing.accession
    prior = before.sec.by_issuer[sec._CIK]
    assert issuer.periodic_period_end == prior.periodic_period_end
    for current, former in zip(issuer.periodic, prior.periodic, strict=True):
        assert (current.metric, current.basis, current.current_period, current.prior_period) == (
            former.metric,
            former.basis,
            former.current_period,
            former.prior_period,
        )
        for a, b in ((current.current, former.current), (current.prior, former.prior)):
            assert getattr(a, "amount", a) == getattr(b, "amount", b)
    output = after.operands_by_instrument["us:alpaca:class-c"]
    assert output.common_stock is old.common_stock is True
    assert output.equity == old.equity
    assert output.available_at == observed_at
    actual_ttm = None if output.annual is None else output.annual.amount_usd
    assert actual_ttm == ttm_expected


def test_standalone_original_annual_is_replaced_by_a_typed_unavailable_year(target, originals):
    store, quarter, _, cutoff = originals
    saved = read_sec_intake_current(store)
    refs = saved.checkpoint.issuers[sec._CIK]
    annual = refs.model_copy(
        update={
            "filings": {
                key: row for key, row in refs.filings.items() if key != quarter.filing.accession
            },
        }
    )
    checkpoint = saved.checkpoint.model_copy(update={"issuers": {sec._CIK: annual}})
    write_sec_intake_current(store, checkpoint, previous=saved)
    before = read_fixed_us_sec_financial(store, target, cutoff=cutoff, previous_reference=None)
    assert before is not None
    assert isinstance(before.sec.by_issuer[sec._CIK].periodic, tuple)

    observed_at = cutoff + timedelta(minutes=1)
    _observe_annual_amendment(store, date(2025, 12, 31), received_at=observed_at)
    after = read_fixed_us_sec_financial(
        store, target, cutoff=observed_at, previous_reference=before.reference
    )
    assert after is not None  # A deliberate unavailable year must replace the saved original.
    issuer = after.sec.by_issuer[sec._CIK]
    assert issuer.periodic == "annual_amendment_unresolved"
    assert issuer.periodic_accession is None
    assert not after.operands_by_instrument


@pytest.mark.parametrize("failure", ["missing_identity", "unavailable_period", "stop"])
def test_missing_original_of_one_issuer_does_not_hide_independent_verified_periods(
    target, originals, monkeypatch, failure
):
    store, _, _, cutoff = originals
    prior = read_sec_intake_current(store)
    old = prior.checkpoint.identity
    other = sec._OTHER
    listing = sec._master(listings=(*sec._STANDARD_LISTINGS, ("XNAS", "OTHER", "us:alpaca:other")))
    target = USSecDailyTarget(listing, target.price_close_at)
    directory = sec._directory(
        [*sec._ALPHABET, [int(other), "Other Inc.", "OTHER", "Nasdaq"]],
        at=old.directory.received_at + timedelta(minutes=1),
    )
    directory_ref = old.directory.model_copy(
        update={
            "url": SEC_TICKER_EXCHANGE_URL,
            "body_sha256": directory.body_sha256,
            "received_at": directory.received_at,
            "attempt_id": directory.attempt_id,
            "size": len(directory.body),
        }
    )
    write_sec_original(store, directory_ref, directory.body)
    other_identity = _save_sec_json(
        store,
        sec._submissions(
            "OTHER", cik=other, venue="Nasdaq", at=directory.received_at + timedelta(seconds=1)
        ),
    )
    proof = SecPrecloseIdentity(
        listing_session=listing.slice.session,
        listing_sha256=target.listing_sha256,
        directory=directory_ref,
        submissions={**old.submissions, other: other_identity},
    )
    checkpoint = prior.checkpoint.with_preclose_identity(
        proof, price_close_at=target.price_close_at
    )
    # The second issuer has a valid pre-close identity but its periodic inputs cannot be reopened.
    existing = prior.checkpoint.issuers[sec._CIK]
    stale = existing.model_copy(update={"submissions": other_identity})
    checkpoint = checkpoint.model_copy(update={"issuers": {sec._CIK: existing, other: stale}})
    write_sec_intake_current(store, checkpoint, previous=prior)

    get_verified = store.get_verified_object

    def lost(key, **kwargs):
        if key.endswith(other_identity.body_sha256):
            if failure == "stop":
                raise R2OperationStopped("fixture exact explicit stop")
            if failure == "missing_identity":
                return None
        return get_verified(key, **kwargs)

    monkeypatch.setattr(store, "get_verified_object", lost)
    if failure == "stop":
        with pytest.raises(R2OperationStopped):
            read_fixed_us_sec_financial(store, target, cutoff=cutoff, previous_reference=None)
        return
    result = read_fixed_us_sec_financial(store, target, cutoff=cutoff, previous_reference=None)
    assert result is not None
    assert result.sec.by_issuer[sec._CIK].periodic_period_end == date(2026, 9, 30)
    if failure == "unavailable_period":
        assert "us:alpaca:other" in result.sec.by_instrument
        assert result.sec.by_issuer[other].periodic == "periodic_source_missing"
        assert "us:alpaca:other" not in result.operands_by_instrument
    else:
        assert result.sec.unbound == {"us:alpaca:other": "submissions_missing"}
    assert result.operands_by_instrument["us:alpaca:class-c"].annual is not None
