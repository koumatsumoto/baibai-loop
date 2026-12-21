"""Fourth-quarter data must be native EX-99.1 facts, not an annual residual."""

import json
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from uuid import UUID

import pytest

from baibai_engine.data_collection.providers.sec_edgar import (
    SecEdgarQuery,
    SecEdgarReceipt,
    read_sec_periodic_submission_metadata,
    read_sec_year_end_release_lead,
)
from baibai_engine.data_collection.providers.sec_filing_archive import (
    SecFilingDocumentQuery,
    SecFilingDocumentReceipt,
)
from baibai_engine.data_collection.providers.sec_year_end_release import (
    read_sec_year_end_release,
    sec_year_end_exhibit_query,
)

_CIK = "0000006281"
_ANNUAL = "0000006281-26-000089"
_RELEASE = "0000006281-26-000087"
_PRIOR = date(2025, 11, 1)
_CUTOFF = datetime(2026, 11, 25, tzinfo=UTC)
_EXHIBIT_QUERY = SecFilingDocumentQuery(_CIK, _RELEASE, "adiq426exhibit991.htm")
_ATTEMPT = UUID(int=1)
_RECORDED_AT = _CUTOFF - timedelta(minutes=5)
_REVENUE_USD = (15_179_047_000, 11_019_707_000)
_INCOME_USD = (5_858_189_000, 2_932_496_000)

# Values and labels transcribed from these original SEC filing records:
# /Archives/edgar/data/6281/000000628126000087/{0000006281-26-000087-index.htm,adiq426exhibit991.htm}
# Short HTML with the two SEC tables only; this is not a captured provider receipt.
_INDEX = (
    f"<html><head><title>EDGAR Filing Documents for {_RELEASE}</title></head><body>"
    '<div id="contentDiv"><p>Item 2.02: Results of Operations and Financial Condition</p>'
    '<div class="formGrouping"><div class="infoHead">Period of Report</div>'
    '<div class="info">2026-11-24</div></div>'
    "<!-- START DOCUMENT DIV -->"
    "<table><tr><th>Seq</th><th>Description</th><th>Document</th><th>Type</th><th>Size</th></tr>"
    "<tr><td>2</td><td>EX-99.1</td><td>"
    f'<a href="{_EXHIBIT_QUERY.url.removeprefix("https://www.sec.gov")}">adiq426exhibit991.htm</a>'
    "</td><td>EX-99.1</td><td>462476</td></tr>"
    f'<tr><td></td><td></td><td><a href="{_RELEASE}.txt">Complete submission text file</a></td>'
    "<td></td><td></td></tr></table>"
    "<!-- END DOCUMENT DIV --><!-- START FILER DIV -->"
    '<div class="filerDiv">ANALOG DEVICES INC</div><!-- END FILER DIV -->\n</div>\n'
).encode()
_EXHIBIT = (
    b"<DOCUMENT><TYPE>EX-99.1\n<TEXT>\n<html><body><p>ANALOG DEVICES, INC.</p><p>CONSOLIDATED STATEMENTS OF INCOME</p>"
    b"<p>(Unaudited)</p><p>(In thousands, except per share amounts)</p>"
    b"<table><tr><td colspan='3'>&nbsp;</td><td colspan='9'>Three Months Ended</td>"
    b"<td colspan='3'>&nbsp;</td><td colspan='9'>Twelve Months Ended</td></tr>"
    b"<tr><td colspan='3'>&nbsp;</td><td colspan='3'>Oct. 31, 2026</td>"
    b"<td colspan='3'>&nbsp;</td><td colspan='3'>&nbsp;</td><td colspan='3'>&#160;</td>"
    b"<td colspan='3'>Nov. 1, 2025</td><td colspan='3'>&nbsp;</td>"
    b"<td colspan='3'>Oct. 31, 2026</td><td colspan='3'>&nbsp;</td>"
    b"<td colspan='3'>Nov. 1, 2025</td></tr>"
    b"<tr><td colspan='3'>Revenue</td><td>$</td><td>4,373,420</td><td>&nbsp;</td>"
    b"<td colspan='3'>&nbsp;</td><td colspan='3'>&nbsp;</td><td colspan='3'>&nbsp;</td>"
    b"<td>$</td><td>3,076,117</td><td>&nbsp;</td><td colspan='3'>&nbsp;</td>"
    b"<td>$</td><td>15,179,047</td><td>&nbsp;</td><td colspan='3'>&nbsp;</td>"
    b"<td>$</td><td>11,019,707</td><td>&nbsp;</td></tr>"
    b"<tr><td colspan='3'>Operating income</td><td colspan='2'>1,868,514</td><td>&nbsp;</td>"
    b"<td colspan='3'>&nbsp;</td><td colspan='3'>&nbsp;</td><td colspan='3'>&nbsp;</td>"
    b"<td colspan='2'>945,212</td><td>&nbsp;</td><td colspan='3'>&nbsp;</td>"
    b"<td colspan='2'>5,858,189</td><td>&nbsp;</td><td colspan='3'>&nbsp;</td>"
    b"<td colspan='2'>2,932,496</td><td>&nbsp;</td></tr></table></body></html>\n</TEXT></DOCUMENT>"
)


def _submissions(*extra, recorded=_RECORDED_AT):
    rows = (
        (_ANNUAL, "10-K", "2026-11-24T21:00:00Z", "2026-10-31", "adi-20261031.htm", ""),
        (_RELEASE, "8-K", "2026-11-24T12:03:22Z", "2026-11-24", "adi-20261124.htm", "2.02,9.01"),
        (
            "0000006281-25-000101",
            "10-K",
            "2025-11-25T21:00:00Z",
            "2025-11-01",
            "adi-20251101.htm",
            "",
        ),
        *extra,
    )
    keys = (
        "accessionNumber",
        "form",
        "acceptanceDateTime",
        "reportDate",
        "primaryDocument",
        "items",
    )
    body = json.dumps(
        {
            "cik": 6281,
            "filings": {
                "recent": dict(zip(keys, zip(*rows, strict=True), strict=True)),
                "files": [],
            },
        }
    ).encode()
    return SecEdgarReceipt(
        SecEdgarQuery("submissions", _CIK), _ATTEMPT, recorded, 200, body, "received", False, None
    )


def _documents(index_body=_INDEX, exhibit_body=_EXHIBIT):
    return (
        SecFilingDocumentReceipt(
            SecFilingDocumentQuery(_CIK, _RELEASE),
            _ATTEMPT,
            _RECORDED_AT,
            200,
            index_body,
            None,
            (("Content-Type", "text/html"), ("Content-Length", str(len(index_body)))),
        ),
        SecFilingDocumentReceipt(
            _EXHIBIT_QUERY,
            _ATTEMPT,
            _RECORDED_AT + timedelta(seconds=1),
            200,
            exhibit_body,
            None,
            (),
        ),
    )


def _read(index_body=_INDEX, exhibit_body=_EXHIBIT, **kwargs):
    sub = _submissions()
    annual = read_sec_periodic_submission_metadata(sub, _ANNUAL, cutoff=_CUTOFF)
    assert annual is not None
    pair = read_sec_year_end_release_lead(sub, annual, cutoff=_CUTOFF, has_complete_quarter=False)
    assert pair is not None
    lead, prior_end = pair
    index, exhibit = _documents(index_body, exhibit_body)
    options = {
        "cutoff": _CUTOFF,
        "expected_annual_revenue_usd": _REVENUE_USD,
        "expected_annual_operating_income_usd": _INCOME_USD,
        **kwargs,
    }
    return read_sec_year_end_release(
        index, exhibit, lead=lead, annual=annual, prior_end=prior_end, **options
    )


def test_adi_same_filing_gaap_quarterly_rows_not_the_annual_rows():
    value = _read()
    assert value is not None
    assert (value.issuer_cik, value.annual_accession, value.release_accession) == (
        _CIK,
        _ANNUAL,
        _RELEASE,
    )
    assert (value.current_end, value.prior_end) == (date(2026, 10, 31), _PRIOR)
    assert (value.current_revenue_usd, value.prior_revenue_usd) == (4_373_420_000, 3_076_117_000)
    assert (value.current_operating_income_usd, value.prior_operating_income_usd) == (
        1_868_514_000,
        945_212_000,
    )
    index, exhibit = _documents()
    assert value.received_at == exhibit.received_at > value.accepted_at
    assert value.index_sha256 == index.body_sha256
    assert value.exhibit_receipt_id == exhibit.receipt_id
    assert value.exhibit_url == _EXHIBIT_QUERY.url


@pytest.mark.parametrize(
    ("before", "after"),
    [
        (b"CONSOLIDATED STATEMENTS OF INCOME", b"NON-GAAP CONSOLIDATED STATEMENTS OF INCOME"),
        (b"CONSOLIDATED STATEMENTS OF INCOME", b"(NON-GAAP) CONSOLIDATED STATEMENTS OF INCOME"),
        (
            b"CONSOLIDATED STATEMENTS OF INCOME",
            b"NON-GAAP CONDENSED CONSOLIDATED STATEMENTS OF INCOME",
        ),
        (b"In thousands, except", b"In thousands of CAD, except"),
        (b"Three Months Ended", b"Twelve Months Ended"),
        (b"Nov. 1, 2025", b"Oct. 31, 2025"),
        (b"1,868,514", b"-"),
        (b"5,858,189", b"5,858,188"),
    ],
)
def test_wrong_scope_period_number_or_annual_currency_anchor_is_not_replaced(before, after):
    assert _read(exhibit_body=_EXHIBIT.replace(before, after)) is None


def test_metadata_bounds_source_and_clock_before_exhibit_value_is_available():
    sub = _submissions()
    annual = read_sec_periodic_submission_metadata(sub, _ANNUAL, cutoff=_CUTOFF)
    assert annual is not None
    assert (
        read_sec_year_end_release_lead(sub, annual, cutoff=_CUTOFF, has_complete_quarter=True)
        is None
    )
    assert (
        read_sec_year_end_release_lead(
            sub, annual, cutoff=sub.received_at - timedelta(seconds=1), has_complete_quarter=False
        )
        is None
    )
    pair = read_sec_year_end_release_lead(sub, annual, cutoff=_CUTOFF, has_complete_quarter=False)
    assert pair is not None
    index, exhibit = _documents()
    assert sec_year_end_exhibit_query(index, pair[0], cutoff=_CUTOFF) == exhibit.query
    assert (
        sec_year_end_exhibit_query(
            replace(index, query=SecFilingDocumentQuery("6190", _RELEASE)), pair[0], cutoff=_CUTOFF
        )
        is None
    )
    assert _read(cutoff=index.received_at) is None
    assert _read(index_body=_INDEX.replace(b"EX-99.1", b"EX-99.2")) is None
    assert (
        _read(
            index_body=_INDEX.replace(
                b'href="/Archives/', b'href="https://example.invalid/Archives/'
            )
        )
        is None
    )
    assert _read(index_body=_INDEX.split(b"<!-- END FILER DIV -->")[0]) is None
    assert _read(index_body=_INDEX.replace(b"2026-11-24", b"2026-11-23")) is None
    assert (
        sec_year_end_exhibit_query(replace(index, headers=()), pair[0], cutoff=_CUTOFF)
        == exhibit.query
    )


@pytest.mark.parametrize(
    "extra",
    [
        ("0000006281-26-000090", "10-K/A", "2026-11-24T22:00:00Z", "2026-10-31", "a.htm", ""),
        ("0000006281-26-000091", "8-K/A", "2026-11-24T22:00:00Z", "2026-11-24", "a.htm", "2.02"),
        ("0000006281-26-000092", "8-K", "2026-11-24T12:30:00Z", "2026-11-24", "b.htm", "2.02"),
        ("0000006281-26-000093", "10-Q", "2026-11-24T22:00:00Z", "2026-11-24", "c.htm", ""),
    ],
)
def test_competing_current_filing_or_release_is_not_a_fetch_lead(extra):
    sub = _submissions(extra)
    annual = read_sec_periodic_submission_metadata(sub, _ANNUAL, cutoff=_CUTOFF)
    assert annual is not None
    assert (
        read_sec_year_end_release_lead(sub, annual, cutoff=_CUTOFF, has_complete_quarter=False)
        is None
    )


# JBL uses this exact GAAP presentation in its Aug. 31, 2026 results:
# SEC accession 0001628280-26-063890, jbl-20260930ex991.htm.
# Use the same fixed annuals and clock as the ADI transport fixture.
_JBL_OPERATIONS_SHAPE = (
    _EXHIBIT.replace(
        b"CONSOLIDATED STATEMENTS OF INCOME", b"CONDENSED CONSOLIDATED STATEMENTS OF OPERATIONS"
    )
    .replace(b"Twelve Months Ended", b"Fiscal Year Ended")
    .replace(b">Revenue</td>", b">Net revenue</td>")
)


def test_jbl_operations_shape_requires_unchanged_audited_usd_annuals():
    value = _read(exhibit_body=_JBL_OPERATIONS_SHAPE)
    original = _read()
    assert value is not None
    assert original is not None
    assert value == replace(
        original, exhibit_receipt_id=value.exhibit_receipt_id, exhibit_sha256=value.exhibit_sha256
    )

    explicit_usd = _JBL_OPERATIONS_SHAPE.replace(b"(In thousands,", b"(In thousands of USD,")
    assert _read(exhibit_body=explicit_usd, expected_annual_operating_income_usd=None) is None
    assert _read(exhibit_body=explicit_usd.replace(b"15,179,047", b"15,179,046")) is None


@pytest.mark.parametrize(
    ("before", "after"),
    [
        (b"CONDENSED CONSOLIDATED STATEMENTS OF OPERATIONS", b"Adjusted Results"),
        (
            b"CONDENSED CONSOLIDATED STATEMENTS OF OPERATIONS",
            b"NON-GAAP CONDENSED CONSOLIDATED STATEMENTS OF OPERATIONS",
        ),
        (b"Fiscal Year Ended", b"Fiscal Year Ended October 31"),
        (b"Net revenue", b"Segment net revenue"),
        (b"Three Months Ended", b"Nine Months Ended"),
        (b"Nov. 1, 2025", b"Oct. 31, 2025"),
    ],
)
def test_jbl_operations_shape_does_not_substitute_near_matches(before, after):
    assert _read(exhibit_body=_JBL_OPERATIONS_SHAPE.replace(before, after)) is None
