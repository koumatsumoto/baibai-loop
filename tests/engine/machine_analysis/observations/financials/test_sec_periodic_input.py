"""Fixed public-index replays and the typed owner of explicit SEC fiscal periods."""

import json
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta, timezone
from hashlib import sha256

import pytest

from baibai_engine.machine_analysis.observations.financials.sec_companyfacts import (
    SecFilingWitness,
    SecReportedDuration,
    sec_filing_index_url,
)
from baibai_engine.machine_analysis.observations.financials.sec_fiscal_observations import (
    SecFiscalQuarterInput,
    SecFiscalYearInput,
)
from baibai_engine.machine_analysis.observations.financials.sec_periodic_input import (
    SecFilingIndexCapture,
    pin_sec_fiscal_input,
    read_sec_public_filing_index,
)
from baibai_engine.primitives.sec_companyfacts import SecCompanyFactsCapture

_CIK = "0000010789"
_ACCESSION = "0000123456-26-000001"  # A different filing agent CIK in the accession is valid.
_ACCEPTED = datetime(2026, 11, 5, 21, 33, tzinfo=UTC)
_CUTOFF = _ACCEPTED + timedelta(minutes=5)
_END = date(2026, 9, 30)
_URL = f"https://www.sec.gov/Archives/edgar/data/10789/{_ACCESSION.replace('-', '')}/{_ACCESSION}-index.htm"
_FILING = SecFilingWitness(
    _CIK, _ACCESSION, "10-Q", "submissions:recorded", _ACCEPTED, None, None, _ACCEPTED
)
_QUARTER = SecReportedDuration(date(2026, 7, 1), _END)
_PREV_QUARTER = SecReportedDuration(date(2025, 7, 1), date(2025, 9, 30))
_QUARTERS = ("Q3", _PREV_QUARTER, date(2026, 1, 1), date(2025, 1, 1))


def _index(end=_END):
    body = (
        "<html><head>"
        f"<title>EDGAR Filing Documents for {_ACCESSION}</title>"
        '</head><body><div class="formGrouping"><div class="infoHead">Period of Report</div>'
        f'<div class="info">{end}</div></div>'
        f'<a href="{_ACCESSION}.txt">Complete submission text file</a>'
        "</body></html>"
    ).encode()
    return SecFilingIndexCapture(
        request_url=_URL,
        response_url=_URL,
        received_at=_CUTOFF.astimezone(timezone(timedelta(hours=-5))),
        status=200,
        complete=True,
        redirected=False,
        body_sha256=sha256(body).hexdigest(),
        body=body,
        headers=(("Content-Type", "text/html"), ("Content-Length", str(len(body)))),
    )


def _companyfacts():
    body = b'{"cik":10789,"facts":{}}'
    return SecCompanyFactsCapture("companyfacts:recorded", _CUTOFF, sha256(body).hexdigest(), body)


def test_direct_exact_index_observation_is_distinct_from_acceptance_and_publication():
    capture = _index()
    index = read_sec_public_filing_index(capture, filing=_FILING, cutoff=_CUTOFF)
    assert index is not None
    assert index.observed_at == _CUTOFF != _FILING.accepted_at
    assert index.observed_at.tzinfo is UTC
    assert (index.issuer_cik, index.accession, index.report_end, index.index_url) == (
        _CIK,
        _ACCESSION,
        _END,
        _URL,
    )
    expected = json.dumps([_URL, _CUTOFF.isoformat(), capture.body_sha256]).encode()
    assert index.receipt_id == f"sec-index:{sha256(expected).hexdigest()}"
    assert _FILING.published_at is None
    assert sec_filing_index_url("10789", _ACCESSION) == _URL


@pytest.mark.parametrize(
    "change",
    [
        {"response_url": f"{_URL}?cache=1"},
        {"request_url": _URL.replace("10789", "123456")},
        {"complete": False},
        {"redirected": True},
        {"status": 206},
        {"headers": (("Content-Length", "1"),)},
        {"headers": (("Content-Encoding", "gzip"),)},
        {"body_sha256": "0" * 64},
    ],
)
def test_unverifiable_complete_original_is_not_a_public_observation(change):
    with pytest.raises(ValueError, match=r"single-hop|HTTP 200|SHA-256|incomplete, encoded"):
        read_sec_public_filing_index(replace(_index(), **change), filing=_FILING, cutoff=_CUTOFF)


def test_later_unverifiable_index_does_not_change_the_cutoff_result():
    capture = replace(
        _index(), body_sha256="0" * 64, received_at=_CUTOFF + timedelta(microseconds=1)
    )
    assert read_sec_public_filing_index(capture, filing=_FILING, cutoff=_CUTOFF) is None
    with pytest.raises(ValueError, match="before filing acceptance"):
        read_sec_public_filing_index(
            replace(_index(), received_at=_ACCEPTED - timedelta(microseconds=1)),
            filing=_FILING,
            cutoff=_CUTOFF,
        )


def test_periodic_constructor_preserves_the_original_index_period_not_a_comparative():
    companyfacts = _companyfacts()
    wrong_period = read_sec_public_filing_index(
        _index(_PREV_QUARTER.end), filing=_FILING, cutoff=_CUTOFF
    )
    selected = pin_sec_fiscal_input(
        companyfacts, _FILING, current=_QUARTER, comparison=_QUARTERS, public_index=wrong_period
    )
    assert isinstance(selected, SecFiscalQuarterInput)
    assert selected.observe(issuer_cik=_CIK, cutoff=_CUTOFF) == "filing_period_mismatch"


def test_only_the_supported_periodic_forms_can_choose_financial_columns():
    companyfacts = _companyfacts()
    current = SecReportedDuration(date(2025, 10, 1), _END)
    prior = SecReportedDuration(date(2024, 10, 1), _PREV_QUARTER.end)
    for form, columns in (
        ("8-K", _QUARTERS),
        ("10-K/A", prior),
        ("10-Q", prior),
        ("10-K", _QUARTERS),
    ):
        with pytest.raises(ValueError, match="comparison requires"):
            pin_sec_fiscal_input(
                companyfacts,
                replace(_FILING, form=form),
                current=current,
                comparison=columns,
                public_index=None,
            )
    with_publication = replace(
        _FILING, form="10-K", published_at=_ACCEPTED, publication_ref="publication:fixed"
    )
    annual = pin_sec_fiscal_input(
        companyfacts, with_publication, current=current, comparison=prior, public_index=None
    )
    assert isinstance(annual, SecFiscalYearInput)
    assert annual.observe(issuer_cik=_CIK, cutoff=_CUTOFF) == "filing_period_unverified"
