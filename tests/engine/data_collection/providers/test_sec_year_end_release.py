"""Fourth-quarter data must be native EX-99.1 facts, not an annual residual."""

import json
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from uuid import UUID

import pytest

from baibai_engine.data_collection.providers.sec_edgar import (
    SecEdgarQuery,
    SecEdgarReceipt,
    SecPeriodicSubmissionMetadata,
    SecYearEndReleaseLead,
    read_sec_periodic_submission_metadata,
    read_sec_year_end_release_lead,
)
from baibai_engine.data_collection.providers.sec_filing_archive import (
    SecFilingDocumentQuery,
    SecFilingDocumentReceipt,
)
from baibai_engine.data_collection.providers.sec_year_end_release import (
    is_sec_year_end_exhibit_candidate,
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


@pytest.mark.parametrize(
    ("metric", "before", "after"),
    [
        ("revenue", b"15,179,047", b"12,179,047"),
        ("revenue", b"11,019,707", b"10,019,707"),
        ("income", b"5,858,189", b"2,000,000"),
        ("income", b"2,932,496", b"(2,932,496)"),
    ],
)
def test_explicit_usd_cannot_hide_incompatible_reported_annual_pair(metric, before, after):
    # Synthetic conflict in a four-column statement; the original ADI receipt is normal.
    body = _EXHIBIT.replace(b"In thousands,", b"In thousands of USD,").replace(before, after)
    assert _adi_candidate(body)
    assert _read(exhibit_body=body) is None
    expected_key = (
        "expected_annual_revenue_usd"
        if metric == "revenue"
        else "expected_annual_operating_income_usd"
    )
    other_key = (
        "expected_annual_operating_income_usd"
        if metric == "revenue"
        else "expected_annual_revenue_usd"
    )
    assert _read(exhibit_body=body, **{other_key: None}) is None
    # The missing annual metric is not a contradictory observation.
    assert _read(exhibit_body=body, **{expected_key: None}) is not None


@pytest.mark.parametrize("delta", [-501, -500, -499, 0, 499, 500, 501])
def test_explicit_usd_thousand_column_rounding_is_not_an_annual_conflict(delta):
    body = _EXHIBIT.replace(b"In thousands,", b"In thousands of USD,")
    expected = (_REVENUE_USD[0] + delta, _REVENUE_USD[1])
    assert _adi_candidate(body)
    value = _read(exhibit_body=body, expected_annual_revenue_usd=expected)
    assert (value is not None) == (abs(delta) <= 500)
    # Without stated USD, the existing exact annual currency anchor is unchanged.
    assert (_read(expected_annual_revenue_usd=expected) is not None) == (delta == 0)


@pytest.mark.parametrize("delta", [-500_001, -500_000, 0, 500_000, 500_001])
def test_explicit_usd_million_column_rounding_keeps_only_compatible_annuals(delta):
    body = _EXHIBIT.replace(b"In thousands,", b"In millions of USD,")
    for before, after in (
        (b"4,373,420", b"4,373"),
        (b"3,076,117", b"3,076"),
        (b"15,179,047", b"15,179"),
        (b"11,019,707", b"11,020"),
        (b"1,868,514", b"1,869"),
        (b"945,212", b"945"),
        (b"5,858,189", b"5,858"),
        (b"2,932,496", b"2,932"),
    ):
        body = body.replace(before, after)
    value = _read(
        exhibit_body=body,
        expected_annual_revenue_usd=(15_179_000_000, 11_020_000_000),
        expected_annual_operating_income_usd=(5_858_000_000, 2_932_000_000 + delta),
    )
    assert _adi_candidate(body)
    assert (value is not None) == (abs(delta) <= 500_000)


def test_explicit_usd_unavailable_annual_pairs_are_not_conflicting():
    body = _EXHIBIT.replace(b"In thousands,", b"In thousands of USD,")
    value = _read(
        exhibit_body=body,
        expected_annual_revenue_usd=None,
        expected_annual_operating_income_usd=None,
    )
    assert _adi_candidate(body)
    assert value is not None
    assert value == replace(
        _read(),
        exhibit_sha256=value.exhibit_sha256,
        exhibit_receipt_id=value.exhibit_receipt_id,
    )
    assert (
        _read(
            expected_annual_revenue_usd=None,
            expected_annual_operating_income_usd=None,
        )
        is None
    )


def test_explicit_usd_without_annual_columns_does_not_invent_annual_conflict():
    body = (
        b"<html><body><p>CONSOLIDATED STATEMENTS OF INCOME</p><p>(In thousands of USD)</p>"
        b"<table><tr><td>Three Months Ended</td></tr>"
        b"<tr><td>Oct. 31, 2026</td><td>Nov. 1, 2025</td></tr>"
        b"<tr><td>Revenue</td><td>$4,373,420</td><td>$3,076,117</td></tr>"
        b"<tr><td>Operating income</td><td>1,868,514</td><td>945,212</td></tr>"
        b"</table></body></html>"
    )
    assert _adi_candidate(body)
    value = _read(exhibit_body=body, expected_annual_revenue_usd=(1, 2))
    assert value is not None
    assert value == replace(
        _read(),
        exhibit_sha256=value.exhibit_sha256,
        exhibit_receipt_id=value.exhibit_receipt_id,
    )
    assert (
        _read(
            exhibit_body=body,
            expected_annual_revenue_usd=None,
            expected_annual_operating_income_usd=None,
        )
        == value
    )


@pytest.mark.parametrize("reverse", [False, True])
def test_annual_conflict_cannot_select_one_of_two_statements(reverse):
    normal = _EXHIBIT.replace(b"In thousands,", b"In thousands of USD,")
    conflict = normal.replace(b"15,179,047", b"12,179,047").replace(b"1,868,514", b"500,000")
    first, second = (conflict, normal) if reverse else (normal, conflict)
    combined = _with_second_statement(first, second)
    assert _read(exhibit_body=normal) is not None
    assert not _adi_candidate(combined)
    assert _read(exhibit_body=combined) is None


def _adi_candidate(body):
    _, exhibit = _documents(exhibit_body=body)
    return is_sec_year_end_exhibit_candidate(
        exhibit, current_end=date(2026, 10, 31), prior_end=_PRIOR, cutoff=_CUTOFF
    )


def _with_second_statement(first, second):
    extra = second.split(b"<html><body>", 1)[1].split(b"</body></html>", 1)[0]
    return first.replace(b"</body></html>", extra + b"</body></html>")


@pytest.mark.parametrize(
    "heading",
    [
        b"UNCONSOLIDATED STATEMENTS OF INCOME",
        b"NON-CONSOLIDATED STATEMENTS OF INCOME",
        b"NON CONSOLIDATED STATEMENTS OF INCOME",
        "NON‑CONSOLIDATED STATEMENTS OF INCOME".encode(),
        b"STATEMENTS OF INCOME",
    ],
)
def test_scope_without_explicit_consolidation_does_not_supply_q4(heading):
    other = _EXHIBIT.replace(b"CONSOLIDATED STATEMENTS OF INCOME", heading)
    assert (_adi_candidate(other), _read(exhibit_body=other)) == (False, None)


@pytest.mark.parametrize(
    "heading",
    [
        b"UNCONSOLIDATED STATEMENTS OF INCOME",
        b"NON-CONSOLIDATED STATEMENTS OF INCOME",
        b"NON CONSOLIDATED STATEMENTS OF INCOME",
        "NON‑CONSOLIDATED STATEMENTS OF INCOME".encode(),
    ],
)
def test_nonconsolidated_statement_does_not_compete_with_consolidated(heading):
    # The nearby standalone entity could have the same annual anchor but a
    # different quarterly amount; scope, not the convenient figure, resolves it.
    other = _EXHIBIT.replace(b"CONSOLIDATED STATEMENTS OF INCOME", heading).replace(
        b"4,373,420", b"4,000,000"
    )
    original = _read()
    assert original is not None
    for body in (_with_second_statement(_EXHIBIT, other), _with_second_statement(other, _EXHIBIT)):
        candidate = _adi_candidate(body)
        value = _read(exhibit_body=body)
        assert candidate
        assert value is not None
        assert value == replace(
            original,
            exhibit_sha256=value.exhibit_sha256,
            exhibit_receipt_id=value.exhibit_receipt_id,
        )


@pytest.mark.parametrize("dash", ["-", "\u2010", "\u2011", "\u2012", "\u2013", "\u2014", "\u2015"])
@pytest.mark.parametrize("fragmented", [False, True])
@pytest.mark.parametrize("position", ["prefix", "suffix", "both"])
def test_non_gaap_heading_variants_never_compete_with_gaap(dash, fragmented, position):
    # Synthetic variants of the ADI excerpt, not a claim of actual non-GAAP publication.
    qualifier = (
        f"<span>NON</span><span>{dash}</span><span>GAAP</span>" if fragmented else f"NON{dash}GAAP"
    ).encode()
    base = b"CONSOLIDATED STATEMENTS OF INCOME"
    heading = qualifier + b" " + base if position in ("prefix", "both") else base
    if position in ("suffix", "both"):
        heading += b"</p><p>(" + qualifier + b")"
    non_gaap = _EXHIBIT.replace(base, heading).replace(b"1,868,514", b"500,000")
    assert (_adi_candidate(non_gaap), _read(exhibit_body=non_gaap)) == (False, None)

    original = _read()
    assert original is not None
    for body in (
        _with_second_statement(_EXHIBIT, non_gaap),
        _with_second_statement(non_gaap, _EXHIBIT),
    ):
        assert _adi_candidate(body)
        value = _read(exhibit_body=body)
        assert value is not None
        assert value == replace(
            original,
            exhibit_sha256=value.exhibit_sha256,
            exhibit_receipt_id=value.exhibit_receipt_id,
        )


def test_non_gaap_prose_before_consolidated_heading_does_not_disqualify():
    body = _EXHIBIT.replace(
        b"<p>CONSOLIDATED STATEMENTS OF INCOME</p>",
        "<p>NON‑GAAP disclosure.</p><p>CONSOLIDATED STATEMENTS OF INCOME</p>".encode(),
    )
    assert _adi_candidate(body)
    assert _read(exhibit_body=body) is not None


def test_explicit_consolidated_heading_keeps_local_scope_and_rejects_two_eligible_tables():
    prose = _EXHIBIT.replace(
        b"<p>CONSOLIDATED STATEMENTS OF INCOME</p>",
        b"<p>Unconsolidated affiliate information.</p><p>CONSOLIDATED STATEMENTS OF INCOME</p>",
    )
    assert _adi_candidate(prose)
    assert _read(exhibit_body=prose) is not None

    second = _EXHIBIT.replace(b"4,373,420", b"4,000,000")
    competing = _with_second_statement(_EXHIBIT, second)
    assert not _adi_candidate(competing)
    assert _read(exhibit_body=competing) is None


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


# AMAT uses this exact GAAP table in its Nov. 12, 2026 Item 2.02 release.
# https://www.sec.gov/Archives/edgar/data/6951/000162828026073360/exhibit991q42026earningsre.htm
# The following reduced HTML uses its original labels, units, dates, values;
# unlike an archived provider receipt, this is only a regression fixture.
_AMAT_CIK = "0000006951"
_AMAT_ANNUAL = "0001628280-26-078645"
_AMAT_RELEASE = "0001628280-26-073360"
_AMAT_CURRENT = date(2026, 10, 25)
_AMAT_PRIOR = date(2025, 10, 26)
_AMAT_CUTOFF = datetime(2026, 12, 27, tzinfo=UTC)
_AMAT_RECORDED = _AMAT_CUTOFF - timedelta(minutes=5)
_AMAT_QUERY = SecFilingDocumentQuery(_AMAT_CIK, _AMAT_RELEASE, "exhibit991q42026earningsre.htm")
_AMAT_EXHIBIT = (
    b"<html><body><p>APPLIED MATERIALS, INC.</p>"
    b"<p>UNAUDITED CONSOLIDATED CONDENSED STATEMENTS OF OPERATIONS</p>"
    b"<table><tr><td></td><td colspan='2'>Three Months Ended</td>"
    b"<td colspan='2'>Twelve Months Ended</td></tr>"
    b"<tr><td>(In millions, except per share amounts)</td>"
    b"<td>October 25, 2026</td><td>October 26, 2025</td>"
    b"<td>October 25, 2026</td><td>October 26, 2025</td></tr>"
    b"<tr><td>Revenue</td><td>$</td><td>10,409</td><td>$</td><td>6,800</td>"
    b"<td>$</td><td>34,446</td><td>$</td><td>28,368</td></tr>"
    b"<tr><td>Income from operations</td><td>3,658</td><td>1,712</td>"
    b"<td>11,087</td><td>8,289</td></tr>"
    b"<tr><td>Income before income taxes</td><td>3,077</td><td>2,267</td>"
    b"<td>11,537</td><td>9,271</td></tr></table></body></html>"
)
_AMAT_INDEX = (
    _INDEX.replace(
        _EXHIBIT_QUERY.url.removeprefix("https://www.sec.gov").encode(),
        _AMAT_QUERY.url.removeprefix("https://www.sec.gov").encode(),
    )
    .replace(_RELEASE.encode(), _AMAT_RELEASE.encode())
    .replace(b"adiq426exhibit991.htm", b"exhibit991q42026earningsre.htm")
    .replace(b"2026-11-24", b"2026-11-12")
    .replace(b"ANALOG DEVICES INC", b"APPLIED MATERIALS INC /DE")
)


def _amat_documents(exhibit_body=_AMAT_EXHIBIT):
    return (
        SecFilingDocumentReceipt(
            SecFilingDocumentQuery(_AMAT_CIK, _AMAT_RELEASE),
            _ATTEMPT,
            _AMAT_RECORDED,
            200,
            _AMAT_INDEX,
            None,
            (),
        ),
        SecFilingDocumentReceipt(
            _AMAT_QUERY,
            _ATTEMPT,
            _AMAT_RECORDED + timedelta(seconds=1),
            200,
            exhibit_body,
            None,
            (),
        ),
    )


def _amat_read(exhibit_body=_AMAT_EXHIBIT, **kwargs):
    index, exhibit = _amat_documents(exhibit_body)
    annual = SecPeriodicSubmissionMetadata(
        _AMAT_CIK,
        _AMAT_ANNUAL,
        "10-K",
        datetime(2026, 12, 11, 21, 26, 52, tzinfo=UTC),
        _AMAT_CURRENT,
        "amat-20261025.htm",
        _AMAT_RECORDED,
        "fixture-annual-submission",
    )
    lead = SecYearEndReleaseLead(
        _AMAT_CIK,
        _AMAT_RELEASE,
        datetime(2026, 11, 12, 21, 2, 46, tzinfo=UTC),
        date(2026, 11, 12),
        _AMAT_RECORDED,
    )
    options = {
        "cutoff": _AMAT_CUTOFF,
        "expected_annual_revenue_usd": (34_446_000_000, 28_368_000_000),
        "expected_annual_operating_income_usd": (11_087_000_000, 8_289_000_000),
        **kwargs,
    }
    return read_sec_year_end_release(
        index,
        exhibit,
        lead=lead,
        annual=annual,
        prior_end=_AMAT_PRIOR,
        **options,
    )


def test_amat_consolidated_operations_with_units_on_date_row_reads_reported_q4():
    _, exhibit = _amat_documents()
    assert is_sec_year_end_exhibit_candidate(
        exhibit, current_end=_AMAT_CURRENT, prior_end=_AMAT_PRIOR, cutoff=_AMAT_CUTOFF
    )
    value = _amat_read()
    assert value is not None
    assert (value.issuer_cik, value.annual_accession, value.release_accession) == (
        _AMAT_CIK,
        _AMAT_ANNUAL,
        _AMAT_RELEASE,
    )
    assert (value.current_end, value.prior_end) == (_AMAT_CURRENT, _AMAT_PRIOR)
    assert (value.current_revenue_usd, value.prior_revenue_usd) == (10_409_000_000, 6_800_000_000)
    assert (value.current_operating_income_usd, value.prior_operating_income_usd) == (
        3_658_000_000,
        1_712_000_000,
    )


@pytest.mark.parametrize(
    ("before", "after"),
    [
        (
            b"UNAUDITED CONSOLIDATED CONDENSED STATEMENTS OF OPERATIONS",
            b"NON-GAAP UNAUDITED CONSOLIDATED CONDENSED STATEMENTS OF OPERATIONS",
        ),
        (
            b"UNAUDITED CONSOLIDATED CONDENSED STATEMENTS OF OPERATIONS",
            b"CONSOLIDATED STATEMENTS OF OPERATIONS",
        ),
        (
            b"(In millions, except per share amounts)",
            b"(In millions of CAD, except per share amounts)",
        ),
        (b"(In millions, except per share amounts)", b"(In thousands, except per share amounts)"),
        (b"Income from operations", b"Income from continuing operations"),
        (b"Income from operations", b"Segment income from operations"),
        (b"Revenue", b"Net revenue"),
        (b"Twelve Months Ended", b"Fiscal Year Ended"),
        (b"October 26, 2025", b"October 25, 2025"),
        (b"11,087", b"11,086"),
        (b"28,368", b"28,369"),
    ],
)
def test_amat_operations_shape_does_not_guess_nearby_rows(before, after):
    assert _amat_read(_AMAT_EXHIBIT.replace(before, after)) is None


def test_amat_operations_requires_complete_audited_annual_anchor_and_unique_rows():
    assert _amat_read(expected_annual_revenue_usd=None) is None
    assert _amat_read(expected_annual_operating_income_usd=None) is None
    assert (
        _amat_read(
            _AMAT_EXHIBIT.replace(
                b"</table>", b"<tr><td>Income from operations</td><td>3,658</td></tr></table>"
            )
        )
        is None
    )


def test_amat_operations_requires_one_unique_eligible_statement():
    duplicate = _AMAT_EXHIBIT.replace(
        b"</body></html>", _AMAT_EXHIBIT.removeprefix(b"<html><body>")
    )
    assert _amat_read(duplicate) is None


# Reduced statement shapes and values transcribed from the two SEC EX-99.1
# originals, not a captured provider response. Preserve misleading nearby
# totals in the first case and the split month/year dates in the second.
_APPLE_OPERATIONS = (
    b"<html><body><p>Apple Inc.</p>"
    b"<p>CONDENSED CONSOLIDATED STATEMENTS OF OPERATIONS (Unaudited)</p>"
    b"<p>(In millions, except number of shares, which are reflected in thousands, "
    b"and per-share amounts)</p>"
    b"<table><tr><td></td><td>Three Months Ended</td>"
    b"<td></td><td>Twelve Months Ended</td></tr>"
    b"<tr><td></td><td>September 26,<br>2026</td><td>September 27,<br>2025</td>"
    b"<td>September 26,<br>2026</td><td>September 27,<br>2025</td></tr>"
    b"<tr><td></td></tr><tr><td>Net sales:</td><td></td></tr>"
    b"<tr><td>Products</td><td>$</td><td>82,904</td><td>$</td><td>73,716</td>"
    b"<td>$</td><td>355,533</td><td>$</td><td>307,003</td></tr>"
    b"<tr><td>Services</td><td>31,573</td><td>28,750</td>"
    b"<td>123,301</td><td>109,158</td></tr>"
    b"<tr><td>Total net sales (1)</td><td>114,477</td><td>102,466</td>"
    b"<td>478,834</td><td>416,161</td></tr>"
    b"<tr><td>Cost of sales:</td><td></td></tr>"
    b"<tr><td>Products</td><td>52,064</td><td>47,019</td>"
    b"<td>215,874</td><td>194,116</td></tr>"
    b"<tr><td>Services</td><td>7,593</td><td>7,106</td><td>29,358</td><td>26,844</td></tr>"
    b"<tr><td>Operating income</td><td>35,631</td><td>32,427</td>"
    b"<td>158,063</td><td>133,050</td></tr>"
    b"<tr><td>(1) Net sales by reportable segment:</td></tr>"
    b"<tr><td>Total net sales</td><td>$114,477</td><td>$102,466</td>"
    b"<td>$478,834</td><td>$416,161</td></tr>"
    b"<tr><td>(1) Net sales by category:</td></tr>"
    b"<tr><td>Total net sales</td><td>$114,477</td><td>$102,466</td>"
    b"<td>$478,834</td><td>$416,161</td></tr></table></body></html>"
)
_AGILENT_OPERATIONS = (
    b"<html><body><p>AGILENT TECHNOLOGIES, INC.</p>"
    b"<p>CONDENSED CONSOLIDATED STATEMENTS OF OPERATIONS</p>"
    b"<p>(In millions, except per share data)</p><p>(Unaudited)</p><p>PRELIMINARY</p>"
    b"<table><tr><td></td><td>Three Months Ended</td><td></td><td>Years Ended</td></tr>"
    b"<tr><td></td><td>October 31,</td><td></td><td>October 31,</td></tr>"
    b"<tr><td></td><td>2026</td><td>2025</td><td>2026</td><td>2025</td></tr>"
    b"<tr><td></td></tr><tr><td>Net revenue</td><td></td>"
    b"<td>$</td><td>2,040</td><td>$</td><td>1,861</td>"
    b"<td>$</td><td>7,551</td><td>$</td><td>6,948</td></tr>"
    b"<tr><td>Income from operations</td><td>509</td><td>443</td>"
    b"<td>1,705</td><td>1,479</td></tr></table></body></html>"
)


@dataclass(frozen=True)
class _OperationsCase:
    name: str
    exhibit_size: int
    cik: str
    annual_accession: str
    release_accession: str
    annual_file: str
    exhibit_file: str
    accepted_annual: datetime
    accepted_release: datetime
    release_date: date
    current: date
    prior: date
    annual_revenue: tuple[int, int]
    annual_income: tuple[int, int]
    quarter: tuple[int, int, int, int]
    body: bytes


_APPLE_CASE = _OperationsCase(
    "Apple Inc.",
    172_036,
    "0000320193",
    "0000320193-26-000026",
    "0000320193-26-000024",
    "aapl-20260926.htm",
    "a8-kex991q4202609262026.htm",
    datetime(2026, 11, 3, 13, 5, 15, tzinfo=UTC),
    datetime(2026, 11, 2, 21, 30, 23, tzinfo=UTC),
    date(2026, 11, 2),
    date(2026, 9, 26),
    date(2025, 9, 27),
    (478_834_000_000, 416_161_000_000),
    (158_063_000_000, 133_050_000_000),
    (114_477_000_000, 102_466_000_000, 35_631_000_000, 32_427_000_000),
    _APPLE_OPERATIONS,
)
_AGILENT_CASE = _OperationsCase(
    "AGILENT TECHNOLOGIES INC",
    416_906,
    "0001090872",
    "0001090872-26-000108",
    "0001090872-26-000082",
    "a-20261031.htm",
    "exhibit991-q426pressrelease.htm",
    datetime(2026, 12, 18, 23, 2, 55, tzinfo=UTC),
    datetime(2026, 11, 23, 21, 6, 20, tzinfo=UTC),
    date(2026, 11, 23),
    date(2026, 10, 31),
    date(2025, 10, 31),
    (7_551_000_000, 6_948_000_000),
    (1_705_000_000, 1_479_000_000),
    (2_040_000_000, 1_861_000_000, 509_000_000, 443_000_000),
    _AGILENT_OPERATIONS,
)
_OPERATIONS_CUTOFF = datetime(2026, 12, 30, tzinfo=UTC)
_OPERATIONS_RECORDED = _OPERATIONS_CUTOFF - timedelta(minutes=5)


def _operations_documents(case, body):
    query = SecFilingDocumentQuery(case.cik, case.release_accession, case.exhibit_file)
    # Same minimal native index shape; no arbitrary link on another issuer.
    index_body = (
        _INDEX.replace(
            _EXHIBIT_QUERY.url.removeprefix("https://www.sec.gov").encode(),
            query.url.removeprefix("https://www.sec.gov").encode(),
        )
        .replace(_RELEASE.encode(), case.release_accession.encode())
        .replace(b"adiq426exhibit991.htm", case.exhibit_file.encode())
        .replace(b"2026-11-24", case.release_date.isoformat().encode())
        .replace(b"ANALOG DEVICES INC", case.name.encode())
        .replace(b"462476", str(case.exhibit_size).encode())
    )
    return (
        SecFilingDocumentReceipt(
            SecFilingDocumentQuery(case.cik, case.release_accession),
            _ATTEMPT,
            _OPERATIONS_RECORDED,
            200,
            index_body,
            None,
            (),
        ),
        SecFilingDocumentReceipt(
            query,
            _ATTEMPT,
            _OPERATIONS_RECORDED + timedelta(seconds=1),
            200,
            body,
            None,
            (),
        ),
    )


def _operations_read(case, body=None, **kwargs):
    index, exhibit = _operations_documents(case, case.body if body is None else body)
    annual = SecPeriodicSubmissionMetadata(
        case.cik,
        case.annual_accession,
        "10-K",
        case.accepted_annual,
        case.current,
        case.annual_file,
        _OPERATIONS_RECORDED,
        "fixture-annual-submission",
    )
    lead = SecYearEndReleaseLead(
        case.cik,
        case.release_accession,
        case.accepted_release,
        case.release_date,
        _OPERATIONS_RECORDED,
    )
    options = {
        "cutoff": _OPERATIONS_CUTOFF,
        "expected_annual_revenue_usd": case.annual_revenue,
        "expected_annual_operating_income_usd": case.annual_income,
        **kwargs,
    }
    return read_sec_year_end_release(
        index, exhibit, lead=lead, annual=annual, prior_end=case.prior, **options
    )


@pytest.mark.parametrize("case", [_APPLE_CASE, _AGILENT_CASE])
def test_operations_statement_exact_dates_and_annual_columns(case):
    index, exhibit = _operations_documents(case, case.body)
    assert is_sec_year_end_exhibit_candidate(
        exhibit, current_end=case.current, prior_end=case.prior, cutoff=_OPERATIONS_CUTOFF
    )
    value = _operations_read(case)
    assert value is not None
    assert (value.issuer_cik, value.annual_accession, value.release_accession) == (
        case.cik,
        case.annual_accession,
        case.release_accession,
    )
    assert (value.current_end, value.prior_end) == (case.current, case.prior)
    assert (
        value.current_revenue_usd,
        value.prior_revenue_usd,
        value.current_operating_income_usd,
        value.prior_operating_income_usd,
    ) == case.quarter
    assert value.index_sha256 == index.body_sha256
    assert value.exhibit_sha256 == exhibit.body_sha256
    assert value.received_at == exhibit.received_at > value.accepted_at
    assert _operations_read(case, expected_annual_revenue_usd=None) is None
    assert _operations_read(case, expected_annual_operating_income_usd=None) is None
    assert _operations_read(case, cutoff=index.received_at) is None


@pytest.mark.parametrize("case", [_APPLE_CASE, _AGILENT_CASE])
def test_new_operations_reject_wrong_statement_or_duplicate_table(case):
    title = b"CONDENSED CONSOLIDATED STATEMENTS OF OPERATIONS"
    for qualifier in (b"NON-GAAP ", b"Adjusted ", b"Segment "):
        assert _operations_read(case, case.body.replace(title, qualifier + title)) is None
    duplicate = case.body.replace(b"</body></html>", case.body.removeprefix(b"<html><body>"))
    assert _operations_read(case, duplicate) is None
    label = b"Operating income" if case.cik == _APPLE_CASE.cik else b"Income from operations"
    duplicate_row = case.body.replace(b"</table>", b"<tr><td>" + label + b"</td></tr></table>")
    assert _operations_read(case, duplicate_row) is None


@pytest.mark.parametrize(
    ("before", "after"),
    [
        (b"Net sales:", b"Other sales:"),
        (b"Total net sales (1)", b"Total net sales"),
        (b"<td>$</td><td>82,904", b"<td></td><td>82,904"),
        (b"Services</td><td>31,573", b"Other</td><td>31,573"),
        (b"478,834</td>", b"478,835</td>"),
        (b"158,063</td>", b"158,064</td>"),
        (b"September 27,<br>2025", b"September 26,<br>2025"),
        (b"(In millions, except", b"(In millions of CAD, except"),
    ],
)
def test_footnoted_primary_total_does_not_guess_from_other_rows(before, after):
    assert _operations_read(_APPLE_CASE, _APPLE_OPERATIONS.replace(before, after)) is None


@pytest.mark.parametrize(
    ("before", "after"),
    [
        (b"<td>October 31,</td>", b"<td>October 30,</td>"),
        (
            b"<td>2026</td><td>2025</td><td>2026</td><td>2025</td>",
            b"<td>2026</td><td>2025</td><td>2025</td>",
        ),
        (b"Years Ended", b"Fiscal Year Ended"),
        (b"<td>$</td><td>2,040", b"<td></td><td>2,040"),
        (b"7,551</td>", b"7,552</td>"),
        (b"1,705</td>", b"1,706</td>"),
        (b"Income from operations", b"Income from continuing operations"),
        (b"(In millions, except per share data)", b"(In thousands, except per share data)"),
    ],
)
def test_split_year_layout_uses_no_assumed_dates_or_annual_totals(before, after):
    assert _operations_read(_AGILENT_CASE, _AGILENT_OPERATIONS.replace(before, after)) is None
