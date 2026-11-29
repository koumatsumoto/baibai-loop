"""Fixed, locally acquired originals can be replayed without inventing fiscal periods."""

import json
from dataclasses import replace
from datetime import timedelta
from hashlib import sha256
from uuid import UUID

import pytest
from tests.engine.data_collection.providers.test_sec_edgar_native import _Store
from tests.engine.machine_analysis.observations.financials import test_sec_filing_cover as cover
from tests.engine.machine_analysis.observations.financials import test_us_sec_inputs as sec
from tests.jobs.integration.test_us_sec_source import _source
from tests.jobs.integration.test_us_sec_source import target as target

from baibai_engine.data_collection.providers.sec_edgar import SecEdgarQuery, capture_sec_edgar
from baibai_engine.data_collection.providers.sec_edgar_native import (
    SecFilingReceipts,
    SecIssuerReceipts,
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
from baibai_jobs.integration.us_sec_financial_read import (
    USSecIssuerPeriods,
    read_fixed_us_sec_financial,
)
from baibai_jobs.integration.us_sec_source import _save_sec_json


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
                    "accessionNumber": [accession],
                    "form": ["10-Q"],
                    "acceptanceDateTime": [filing.accepted_at.isoformat()],
                    "reportDate": [periodic.report_end.isoformat()],
                    "primaryDocument": [document],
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
    primary_url = index_url.rsplit("/", 1)[0] + "/" + document
    front_page = html_ref(primary_url, cover_body, stamp + timedelta(seconds=2))
    points = SecIssuerReceipts(
        submissions=recent_ref,
        companyfacts=facts_ref,
        filings={accession: SecFilingReceipts(index=index, cover=front_page)},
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
