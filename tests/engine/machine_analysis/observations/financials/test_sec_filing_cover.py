"""A disclosure classifies a real listing only where its three cover facts agree."""

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from html import escape

import pytest

from baibai_engine.data_collection.providers.sec_edgar import SecReportedTicker
from baibai_engine.machine_analysis.observations.financials import sec_filing_cover
from baibai_engine.machine_analysis.observations.financials.sec_companyfacts import (
    SEC_PARENT_EQUITY_COMPONENTS,
    SecFilingWitness,
    SecParentEquityScope,
    SecReportedDuration,
)
from baibai_engine.machine_analysis.observations.financials.sec_filing_cover import (
    SecCoverSecurity,
    SecFilingCoverCapture,
    SecFilingCoverReader,
)
from baibai_engine.machine_analysis.observations.financials.us_sec_inputs import SecListingIssuer

_CIK = "0000123456"
_ACCESSION = "0000123456-26-000010"
_PRIMARY = "issuer-20261231.htm"
_URL = f"https://www.sec.gov/Archives/edgar/data/123456/000012345626000010/{_PRIMARY}"
_ACCEPTED = datetime(2026, 11, 27, 15, tzinfo=UTC)
_RECEIVED = _ACCEPTED + timedelta(minutes=3)
_CUTOFF = _RECEIVED + timedelta(minutes=1)
_FILING = SecFilingWitness(
    _CIK, _ACCESSION, "10-Q", "native:submission", _ACCEPTED, None, None, _RECEIVED
)


def _context(ref="a", cik=_CIK, scheme="http://www.sec.gov/CIK"):
    return (
        f'<xbrli:context id="{ref}"><xbrli:entity><xbrli:identifier scheme="{scheme}">'
        f"{cik}</xbrli:identifier></xbrli:entity><xbrli:period>"
        "<xbrli:instant>2026-09-30</xbrli:instant></xbrli:period></xbrli:context>"
    )


def _fact(name, text, ref="a", *, attrs=""):
    return (
        f'<ix:nonNumeric name="dei:{name}" contextRef="{ref}"{attrs}>{escape(text)}</ix:nonNumeric>'
    )


def _row(
    title="Class A Common Stock, par value $0.001 per share", symbol="ABC.A", venue="NYSE", ref="a"
):
    return (
        "<tr>"
        f"<td>{_fact('Security12bTitle', title, ref)}</td>"
        f"<td>{_fact('TradingSymbol', symbol, ref)}</td>"
        f"<td>{_fact('SecurityExchangeName', venue, ref)}</td>"
        "</tr>"
    )


def _capture(rows=None, *, contexts=None, doctype="<!DOCTYPE html>", hidden="", namespace=None):
    contexts = _context() if contexts is None else contexts
    rows = _row() if rows is None else rows
    namespace = namespace or "http://xbrl.sec.gov/dei/2026"
    body = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'{doctype}<html xmlns="http://www.w3.org/1999/xhtml" xmlns:dei="{namespace}"'
        ' xmlns:ix="http://www.xbrl.org/2013/inlineXBRL"'
        ' xmlns:xbrli="http://www.xbrl.org/2003/instance">'
        "<head><title>Form 10-Q</title></head><body>"
        '<div style="display:none"><ix:header>'
        f"<ix:hidden>{hidden}</ix:hidden><ix:resources>{contexts}</ix:resources></ix:header></div>"
        f"<table>{rows}</table></body></html>"
    ).encode()
    return SecFilingCoverCapture(
        _URL, _URL, _RECEIVED, 200, True, False, sha256(body).hexdigest(), body
    )


def subtotal_capture(
    base,
    columns,
    *,
    extra="",
    heading="Operating profit (loss) (before general and administrative expenses):",
):
    """Reduced structure of BRN 2026 10-K Note 9: distinct post-subtotal G&A."""
    contexts = "".join(
        f'<xbrli:context id="{ref}"><xbrli:entity><xbrli:identifier scheme="http://www.sec.gov/CIK">'
        f"{cik}</xbrli:identifier></xbrli:entity><xbrli:period>"
        f"<xbrli:startDate>{start}</xbrli:startDate><xbrli:endDate>{end}</xbrli:endDate>"
        "</xbrli:period></xbrli:context>"
        for ref, cik, start, end, _ in columns
    )
    contexts += '<xbrli:unit id="usd"><xbrli:measure>iso4217:USD</xbrli:measure></xbrli:unit>'
    table = (
        f"<table><tr><td/><td>{heading}</td></tr><tr><td>Segment A</td></tr>"
        "<tr><td>Total operating profit</td>"
        + "".join(
            f'<td><ix:nonFraction contextRef="{ref}" unitRef="usd" '
            f'name="us-gaap:OperatingIncomeLoss" scale="0">{value}</ix:nonFraction></td>'
            for ref, _, _, _, value in columns
        )
        + "</tr><tr><td/></tr><tr><td>General and administrative expenses</td>"
        + "".join(
            f'<td><ix:nonFraction contextRef="{ref}" unitRef="usd" '
            'name="us-gaap:GeneralAndAdministrativeExpense" scale="0">100</ix:nonFraction></td>'
            for ref, *_ in columns
        )
        + "</tr></table>"
        + extra
    )
    body = (
        base.body.replace(
            b"<html ",
            b'<html xmlns:us-gaap="http://fasb.org/us-gaap/2026" '
            b'xmlns:iso4217="http://www.xbrl.org/2003/iso4217" ',
            1,
        )
        .replace(b"</ix:resources>", contexts.encode() + b"</ix:resources>", 1)
        .replace(b"</body>", table.encode() + b"</body>", 1)
    )
    return replace(base, body=body, body_sha256=sha256(body).hexdigest())


_OP_COLUMNS = (
    ("current", _CIK, "2025-10-01", "2026-09-30", 1_883_000),
    ("prior", _CIK, "2024-10-01", "2025-09-30", 30_000),
)


def test_explicit_pre_gna_subtotal_is_not_entity_operating_income():
    capture = subtotal_capture(_capture(), _OP_COLUMNS)
    reader = SecFilingCoverReader(capture, _FILING, _PRIMARY, _CUTOFF)
    assert reader.operating_income_subtotals == frozenset(
        SecReportedDuration(date.fromisoformat(start), date.fromisoformat(end))
        for _, _, start, end, _ in _OP_COLUMNS
    )
    assert isinstance(_observe(capture), SecCoverSecurity)
    assert not SecFilingCoverReader(
        capture, _FILING, _PRIMARY, _RECEIVED - timedelta(microseconds=1)
    ).operating_income_subtotals


@pytest.mark.parametrize(
    "heading",
    [
        "Operating profit (loss) (before <span>general and administrative</span> expenses):",
        "Operating Profit (Loss) (BEFORE GENERAL AND ADMINISTRATIVE EXPENSES):",
        "Operating profit (loss) (before&#160;general and administrative expenses):",
    ],
)
def test_pre_gna_subtotal_uses_displayed_label_not_xml_serialization(heading):
    capture = subtotal_capture(_capture(), _OP_COLUMNS, heading=heading)
    reader = SecFilingCoverReader(capture, _FILING, _PRIMARY, _CUTOFF)
    assert reader.operating_income_subtotals == frozenset(
        SecReportedDuration(date.fromisoformat(start), date.fromisoformat(end))
        for _, _, start, end, _ in _OP_COLUMNS
    )
    assert isinstance(_observe(capture), SecCoverSecurity)


@pytest.mark.parametrize(
    "wrapper", ["<table><tr><td>Operating income", '<div style="display:none">']
)
def test_same_period_competing_standard_operating_income_preserves_its_amount(wrapper):
    fact = (
        '<ix:nonFraction contextRef="current" unitRef="usd" '
        'name="us-gaap:OperatingIncomeLoss" scale="0">1883000</ix:nonFraction>'
    )
    end = "</td></tr></table>" if wrapper.startswith("<table") else "</div>"
    capture = subtotal_capture(_capture(), _OP_COLUMNS, extra=wrapper + fact + end)
    reader = SecFilingCoverReader(capture, _FILING, _PRIMARY, _CUTOFF)
    assert reader.operating_income_subtotals == frozenset(
        {SecReportedDuration(date(2024, 10, 1), date(2025, 9, 30))}
    )


def test_pre_gna_words_alone_do_not_exclude_operating_income():
    capture = subtotal_capture(
        _capture(),
        _OP_COLUMNS,
        heading="Operating profit (loss):",
        extra="<p>Segment A (before general and administrative expenses)</p>",
    )
    reader = SecFilingCoverReader(capture, _FILING, _PRIMARY, _CUTOFF)
    assert not reader.operating_income_subtotals


def parent_equity_capture(base, *, cik, end, amounts=(0, 70, -2, 12, 80), extra_row=""):
    """POR's complete parent shareholders' equity section, reduced to its scope."""
    context = (
        '<xbrli:context id="equity"><xbrli:entity><xbrli:identifier scheme="http://www.sec.gov/CIK">'
        f"{cik}</xbrli:identifier></xbrli:entity><xbrli:period>"
        f"<xbrli:instant>{end}</xbrli:instant></xbrli:period></xbrli:context>"
        '<xbrli:unit id="usd"><xbrli:measure>iso4217:USD</xbrli:measure></xbrli:unit>'
    )
    labels = (
        "Preferred stock, no par value, none issued",
        "Common stock, no par value",
        "Accumulated other comprehensive loss",
        "Retained earnings",
        "Total shareholders’ equity",
    )
    tags = (
        *SEC_PARENT_EQUITY_COMPONENTS,
        "us-gaap:StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest",
    )
    rows = []
    for label, tag, amount in zip(labels, tags, amounts, strict=True):
        sign = ' sign="-"' if amount < 0 else ""
        rows.append(
            f'<tr><td>{label}</td><td><ix:nonFraction contextRef="equity" unitRef="usd" '
            f'name="{tag}" scale="0"{sign}>{abs(amount)}</ix:nonFraction></td></tr>'
        )
    table = (
        "<table><tr><td>Liabilities and shareholders’ equity</td></tr>"
        "<tr><td>Total liabilities</td></tr><tr><td>Shareholders’ Equity:</td></tr>"
        + "".join(rows[:-1])
        + extra_row
        + rows[-1]
        + "<tr><td>Total liabilities and shareholders’ equity</td></tr></table>"
    )
    body = (
        base.body.replace(
            b"<html ",
            b'<html xmlns:us-gaap="http://fasb.org/us-gaap/2026" '
            b'xmlns:iso4217="http://www.xbrl.org/2003/iso4217" ',
            1,
        )
        .replace(b"</ix:resources>", context.encode() + b"</ix:resources>", 1)
        .replace(b"</body>", table.encode() + b"</body>", 1)
    )
    return replace(base, body=body, body_sha256=sha256(body).hexdigest())


def test_complete_parent_equity_requires_the_same_visible_instant_and_section():
    end = date(2026, 9, 30)
    capture = parent_equity_capture(_capture(), cik=_CIK, end=end)
    reader = SecFilingCoverReader(capture, _FILING, _PRIMARY, _CUTOFF)
    assert reader.parent_equity_scope(end) == SecParentEquityScope(_CIK, _ACCESSION, end)
    assert reader.parent_equity_scope(end - timedelta(days=1)) is None
    assert (
        SecFilingCoverReader(
            capture, _FILING, _PRIMARY, _RECEIVED - timedelta(microseconds=1)
        ).parent_equity_scope(end)
        is None
    )


@pytest.mark.parametrize("mutation", ["alias", "single quote", "prior nci", "other entity nci"])
def test_parent_equity_scope_uses_resolved_concepts_and_same_instant(mutation):
    end = date(2026, 9, 30)
    capture = parent_equity_capture(_capture(), cik=_CIK, end=end)
    body = capture.body
    if mutation == "alias":
        body = body.replace(b"xmlns:us-gaap=", b"xmlns:financial=").replace(
            b'name="us-gaap:', b'name="financial:'
        )
    elif mutation == "single quote":
        body = body.replace(
            b'name="us-gaap:StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest"',
            b"name='us-gaap:StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest'",
        )
    else:
        other = (
            _context("other", _CIK).replace("2026-09-30", "2025-09-30")
            if mutation == "prior nci"
            else _context("other", "0000123457")
        )
        body = body.replace(b"</ix:resources>", other.encode() + b"</ix:resources>", 1)
        body = body.replace(
            b"</body>",
            b'<div style="display:none"><ix:nonFraction contextRef="other" unitRef="usd" '
            b'name="us-gaap:MinorityInterest">5</ix:nonFraction></div></body>',
        )
    capture = replace(capture, body=body, body_sha256=sha256(body).hexdigest())
    reader = SecFilingCoverReader(capture, _FILING, _PRIMARY, _CUTOFF)
    assert reader.parent_equity_scope(end) == SecParentEquityScope(_CIK, _ACCESSION, end)
    assert reader.parent_equity_scope(end - timedelta(days=1)) is None


@pytest.mark.parametrize(
    "mutation",
    [
        "extra NCI row",
        "different owner",
        "missing component",
        "hidden minority",
        "aliased parent",
        "unlabeled amount",
    ],
)
def test_incomplete_or_non_parent_equity_section_is_not_scope_proof(mutation):
    end = date(2026, 9, 30)
    nci = (
        '<ix:nonFraction contextRef="equity" unitRef="usd" '
        'name="us-gaap:MinorityInterest">5</ix:nonFraction>'
    )
    extra = {
        "extra NCI row": f"<tr><td>Noncontrolling interest</td><td>{nci}</td></tr>",
        "unlabeled amount": (
            '<tr><td/><td><ix:nonFraction contextRef="equity" unitRef="usd" '
            'name="us-gaap:OtherStockholdersEquity" format="ixt:fixed-zero"/>'
            "</td></tr>"
        ),
    }.get(mutation, "")
    capture = parent_equity_capture(
        _capture(),
        cik="0000123457" if mutation == "different owner" else _CIK,
        end=end,
        extra_row=extra,
    )
    body = capture.body
    if mutation == "missing component":
        body = body.replace(
            b'name="us-gaap:RetainedEarningsAccumulatedDeficit"',
            b'name="us-gaap:OtherLiabilitiesCurrent"',
        )
    if mutation == "hidden minority":
        body = body.replace(b"</body>", f'<div style="display:none">{nci}</div></body>'.encode())
    if mutation == "aliased parent":
        body = body.replace(
            b"<html ", b'<html xmlns:alternate="http://fasb.org/us-gaap/2026" ', 1
        ).replace(
            b"</body>",
            b'<div style="display:none"><ix:nonFraction contextRef="equity" unitRef="usd" '
            b'name="alternate:StockholdersEquity">79</ix:nonFraction></div></body>',
        )
    capture = replace(capture, body=body, body_sha256=sha256(body).hexdigest())
    assert (
        SecFilingCoverReader(capture, _FILING, _PRIMARY, _CUTOFF).parent_equity_scope(end) is None
    )


def _observe(
    receipt,
    *,
    symbol="ABC.A",
    reported_symbol=None,
    association_cik=_CIK,
    venue="XNYS",
    filing=_FILING,
    cutoff=_CUTOFF,
    listing_keys=None,
):
    reported = SecReportedTicker(
        reported_symbol or symbol,
        association_cik,
        "native:submissions",
        "a" * 64,
        _ACCEPTED,
        "/tickers/0",
    )
    reader = SecFilingCoverReader(receipt, filing, _PRIMARY, cutoff, listing_keys=listing_keys)
    return reader.observe(SecListingIssuer((venue, symbol), "/data/0", reported.symbol, reported))


@pytest.mark.parametrize(
    ("title", "common"),
    [
        ("Common Stock", True),
        ("Class A Common Stock, par value $0.001 per share", True),
        ("Class A - Common Stock, par value $.033 per share", True),  # CATO 2026 Q3.
        ("Class C Capital Stock", None),
        ("Class A Common Stock (voting), $0.15 par value", True),
        ("Class B Common Stock (nonvoting), $0.15 par value", True),
        ("Class B Common Stock (nonvoting), $0.15 par value and warrants", None),
        ("Class B Common Stock (nonvoting)", None),
        ("Class A Preferred Stock (voting), $0.15 par value", False),
        # SHOP 2026 Q3 tags this exact listed class; voting status is not economic priority.
        ("Class A Subordinate Voting Shares", True),
        ("Class A Voting Shares", None),
        ("Class A Subordinate Voting Preferred Shares", False),
        ("American Depositary Shares representing Class A Subordinate Voting Shares", False),
        ("Rights to acquire Class A Subordinate Voting Shares", None),
        ("Units consisting of Class A Subordinate Voting Shares", None),
        ("Class A Subordinate Voting Shares and warrants", None),
        ("Nonvoting Common Stock, without par value", True),
        ("Class B Ordinary Shares of US$0.00001 par value each", True),
        ("Common Stock, $0.01 par value", True),
        ("$5 Par Value Preferred Stock", False),
        ("$5 Par Value Common Stock and warrants", None),
        ("Units consisting of $5 Par Value Common Stock", None),
        ("Common Stock \u2011 $2.50 Par Value", True),  # NJR: nonbreaking hyphen.
        ("Ordinary Shares, nominal value $0.01 per share", True),  # PNR
        ("Common Stock, par value $1.66 2/3", True),  # PPG
        ("Common Stock, $1.66 2/3 Par Value", True),  # NTRS
        ("Common Stock, par value $1.66 2/0", None),
        ("Ordinary Shares, nominal value $0.01 per share and warrants", None),
        ("Common Stock ($1.00 par value)", True),  # LUV 2026 Q3 tagged 12(b) title.
        ("Common Stock, par value $0.50 (per share)", True),  # CRK 2026 Q3 SEC cover.
        ("Common Stock ($1.00 par value) and warrants", None),
        ("Common Stock ($1.00 par value and warrants)", None),
        ("Common Stock (Class A)", None),
        ("Common Stock ($1.00 par value) options", None),
        ("Senior Notes ($1.00 par value)", None),
        ("6.500% Notes due 2051", None),  # CTGG: a different form, not inferred here.
        ("6.750% Notes due 2052", None),  # CTHH: same boundary.
        ("6.25% Junior Subordinated Notes", None),
        ("6.25% Junior Subordinated Notes due 85", None),
        ("6.25% Junior Subordinated Notes due 2085 and Common Stock", None),
        ("6.25% Junior Subordinated Notes ETF", None),
        ("Rights", None),
        ("Rights, each right convertible into common stock", None),
        ("Rights, each right convertible into one-tenth of one share of common stock", None),
        (
            "Rights, each right convertible into one-twentieth of one share of common stock ETF",
            None,
        ),
        ("Common Stock, par value $0.0001 per share and subscription rights", None),
        ("Preferred Stock ($1.00 par value)", False),
        ("Common Stock, par value 1-2/3 cents per share", True),
        ("Ordinary Shares, par value of 3/4 cent each", True),
        ("Ordinary Shares, no par value", True),
        ("Common stock, no par value per share", True),  # QMLS 10-Q cover
        ("Common Stock, with no par value", True),  # NEU 2026 Q3 SEC cover.
        ("Common Stock with no par value", True),  # CKX 2026 Q3 SEC cover.
        ("Common Stock with no par value and warrants", None),
        ("Common Stock, no par value per share and warrants", None),
        ("Common Stock, $0.10 Par Value(voting) and warrants", None),
        ("Preferred Stock, $0.10 Par Value(voting)", False),
        ("Common Stock (voting)", None),
        ("No par value preferred stock", False),
        ("No par value common stock and warrants", None),
        ("No par value common stock or preferred stock", False),
        ("No par value common shares", None),
        ("Common Stock and warrants", None),
        ("Common Stock, par value 1-2/3 cents per share and warrants", None),
        ("Common Stock, par value 1-2/0 cents per share", None),
        ("Common Stock, par value $0.06-2/3 per share", True),
        ("Common Stock, par value $.06-2/0 per share", None),
        ("Common Stock, par value $.06-0/3 per share", None),
        ("Common Stock, par value $.06-2/3 per share and warrants", None),
        ("Preferred Stock, par value $.06-2/3 per share", False),
        (
            "American Depositary Shares representing Common Stock, par value $.06-2/3 per share",
            False,
        ),
        ("Common Stock Plan Interests", None),
        ("Common Shares Purchase Warrants", None),
        ("Warrants to purchase Common Stock", False),
        ("Series B Preferred Stock", False),
        ("Series B Preferred Stock, par value 1-2/3 cents per share", False),
        ("Redeemable Preference Shares", False),
        ("American Depositary Shares, each representing one Ordinary Share", False),
        ("American Depositary Receipts", False),
        ("Depositary Shares representing a fractional interest in preferred stock", False),
        ("Unspecified security", None),
    ],
)
def test_explicit_cover_titles_distinguish_known_common_excluded_and_unknown(title, common):
    receipt = _capture(_row(title))
    observed = _observe(receipt)
    assert isinstance(observed, SecCoverSecurity)
    assert observed.common_stock is common
    assert (observed.security_title, observed.context_ref) == (title, "a")
    assert (observed.issuer_cik, observed.accession, observed.symbol) == (_CIK, _ACCESSION, "ABC.A")
    assert (observed.source_url, observed.body_sha256, observed.received_at) == (
        _URL,
        receipt.body_sha256,
        _RECEIVED,
    )


_RYDER_NAME = "RYDER SYSTEM, INC."
_RYDER_TITLE = "Ryder System, Inc. Common Stock ($0.50 par value)"


def _registrant_row(name, ref="c-1"):
    return f"<tr><td>{_fact('EntityRegistrantName', name, ref)}</td></tr>"


def test_ryder_exact_cover_accepts_only_its_visible_registrant_prefix():
    # 0001628280-26-066919: all four visible DEI facts share the listed security's c-1 context.
    exchange = "New York Stock Exchange"
    receipt = _capture(
        _registrant_row(_RYDER_NAME) + _row(_RYDER_TITLE, "R", exchange, "c-1"),
        contexts=_context("c-1"),
    )
    observed = _observe(receipt, symbol="R")
    assert isinstance(observed, SecCoverSecurity)
    assert (observed.common_stock, observed.symbol, observed.context_ref) == (True, "R", "c-1")
    assert (observed.security_title, observed.exchange_label, observed.body_sha256) == (
        _RYDER_TITLE,
        exchange,
        receipt.body_sha256,
    )
    assert _observe(receipt, symbol="R", venue="XNAS") == "no_matching_context"
    assert _observe(receipt, symbol="OTHER") == "no_matching_context"


@pytest.mark.parametrize(
    ("names", "hidden", "title", "common"),
    [
        ((), "", _RYDER_TITLE, None),
        ((("RYDER SYSTEM INC.", "c-1"),), "", _RYDER_TITLE, None),
        ((("RYDER SYSTEM", "c-1"),), "", _RYDER_TITLE, None),
        (((_RYDER_NAME, "foreign"),), "", _RYDER_TITLE, None),
        ((), _fact("EntityRegistrantName", _RYDER_NAME, "c-1"), _RYDER_TITLE, None),
        (((_RYDER_NAME, "c-1"), ("Other Inc.", "c-2")), "", _RYDER_TITLE, None),
        (((_RYDER_NAME, "c-2"),), "", _RYDER_TITLE, True),
        (((_RYDER_NAME, "c-1"), (_RYDER_NAME.lower(), "c-2")), "", _RYDER_TITLE, True),
        (((_RYDER_NAME, "c-1"),), "", _RYDER_TITLE + " and warrants", None),
        (((_RYDER_NAME, "c-1"),), "", _RYDER_TITLE + " options", None),
        (((_RYDER_NAME, "c-1"),), "", "Ryder System, Inc. Preferred Stock", False),
        (((_RYDER_NAME, "c-1"),), "", "Ryder System, Inc.Common Stock", None),
        (((_RYDER_NAME, "c-1"),), "", "Common Stock", True),
    ],
)
def test_registrant_prefix_leaves_unproven_or_noncommon_covers_unchanged(
    names, hidden, title, common
):
    receipt = _capture(
        "".join(_registrant_row(name, ref) for name, ref in names)
        + _row(title, "R", "New York Stock Exchange", "c-1"),
        contexts=_context("c-1") + _context("c-2") + _context("foreign", cik="0000654321"),
        hidden=hidden,
    )
    observed = _observe(receipt, symbol="R")
    assert isinstance(observed, SecCoverSecurity)
    assert (observed.common_stock, observed.security_title) == (common, title)


def test_registrant_prefix_does_not_expand_alternate_symbol_binding():
    title = "Ryder System, Inc. Class A Common Stock ($0.50 par value)"
    receipt = _capture(
        _registrant_row(_RYDER_NAME) + _row(title, "R.A", "New York Stock Exchange", "c-1"),
        contexts=_context("c-1"),
    )
    exact = _observe(receipt, symbol="R.A")
    assert isinstance(exact, SecCoverSecurity)
    assert exact.common_stock is True
    assert _observe(receipt, symbol="R.A", reported_symbol="R-A") == "no_matching_context"


def test_bcpc_cover_accepts_explicit_fractional_dollar_par_value():
    # SEC 0000009326-26-000035: the ordinary title, symbol and venue use context c-1.
    title = "Common Stock, par value $.06-2/3 per share"
    exchange = "The Nasdaq Stock Market LLC"
    receipt = _capture(_row(title, "BCPC", exchange, "c-1"), contexts=_context("c-1"))
    stock = _observe(receipt, symbol="BCPC", venue="XNAS")
    assert isinstance(stock, SecCoverSecurity)
    assert (stock.symbol, stock.context_ref, stock.common_stock) == ("BCPC", "c-1", True)
    assert (stock.security_title, stock.exchange_label, stock.body_sha256) == (
        title,
        exchange,
        receipt.body_sha256,
    )
    assert _observe(receipt, symbol="BCPC", venue="XNYS") == "no_matching_context"
    assert _observe(
        receipt, symbol="BCPC", venue="XNAS", cutoff=_RECEIVED - timedelta(microseconds=1)
    ) == ("not_yet_received")
    other_class = _capture(_row(f"Class A {title}", "BCPC.B", exchange))
    assert _observe(other_class, symbol="BCPC.B", reported_symbol="BCPC-B", venue="XNAS") == (
        "no_matching_context"
    )


def test_cbsh_cover_matches_nasdaq_listing_only():
    # Commerce Bancshares 2026-09-30 10-Q: all three cover facts use context c-1.
    title = "$5 Par Value Common Stock"
    receipt = _capture(
        _row(title, "CBSH", "NASDAQ Global Select Market", "c-1"), contexts=_context("c-1")
    )
    security = _observe(receipt, symbol="CBSH", venue="XNAS")
    assert isinstance(security, SecCoverSecurity)
    assert (security.common_stock, security.security_title, security.context_ref) == (
        True,
        title,
        "c-1",
    )
    assert _observe(receipt, symbol="CBSH", venue="XNYS") == "no_matching_context"


@pytest.mark.parametrize(
    ("symbol", "exchange", "title", "common"),
    [
        # Exact venue texts from SEC 10-Q accessions 0001104659-26-121109 and 0000101199-26-000067.
        ("NSSC", "Nasdaq Stock Market", "Common Stock, par value $0.01 per share", True),
        ("UFCS", "The NASDAQ Global Select Market", "Common Stock, $0.001 par value", True),
        # Exact visible DEI market-tier texts from CSPI 0001104659-26-139238 and
        # TRNS 0001628280-26-069462. The listing remains XNAS.
        ("CSPI", "Nasdaq Global Market", "Common Stock, par value $0.01 per share", True),
        ("TRNS", "Nasdaq Global Market", "Common Stock,$0.50 par value", True),
        (
            "NSSC",
            "Nasdaq Stock Market",
            "Series B Preferred Stock, par value $0.01 per share",
            False,
        ),
    ],
)
def test_nasdaq_cover_venue_alias_does_not_infer_stock_class(symbol, exchange, title, common):
    receipt = _capture(_row(title, symbol, exchange, "same"), contexts=_context("same"))
    security = _observe(receipt, symbol=symbol, venue="XNAS")
    assert isinstance(security, SecCoverSecurity)
    assert (security.context_ref, security.security_title, security.common_stock) == (
        "same",
        title,
        common,
    )
    assert _observe(receipt, symbol=symbol, venue="XNYS") == "no_matching_context"


@pytest.mark.parametrize("hidden_exchange", ["NASDAQ", "Nasdaq Global Market"])
def test_visible_market_tier_text_does_not_supply_a_missing_exchange_fact(hidden_exchange):
    # VALU 0001437749-26-039825 has an untagged visible Capital Market name
    # and an ix:hidden exchange fact. Neither establishes a visible DEI triple.
    title = "Common Stock"
    receipt = _capture(
        _fact("Security12bTitle", title)
        + _fact("TradingSymbol", "VALU")
        + "<span>The Nasdaq Capital Market</span>",
        hidden=_fact("SecurityExchangeName", hidden_exchange),
    )
    assert _observe(receipt, symbol="VALU", venue="XNAS") == "no_matching_context"
    assert (
        _observe(
            _capture(_row(title, "VALU", "The Nasdaq Capital Market")),
            symbol="VALU",
            venue="XNAS",
        )
        == "no_matching_context"
    )


def test_adp_cover_par_value_voting_suffix():
    # SEC 0000008670-26-000044: the voting annotation follows the par value.
    title = "Common Stock, $0.10 Par Value(voting)"
    receipt = _capture(_row(title, "ADP", "NASDAQ Global Select Market"))
    security = _observe(receipt, symbol="ADP", venue="XNAS")
    assert isinstance(security, SecCoverSecurity)
    assert (security.security_title, security.common_stock) == (title, True)
    assert _observe(receipt, symbol="ADP", venue="TXSE") == "no_matching_context"


def test_son_cover_no_par_value_prefix():
    # SEC 0000091767-26-000051 uses this exact Section 12(b) title.
    title = "No par value common stock"
    receipt = _capture(_row(title, "SON", "New York Stock Exchange"))
    security = _observe(receipt, symbol="SON", venue="XNYS")
    assert isinstance(security, SecCoverSecurity)
    assert (security.security_title, security.common_stock) == (title, True)
    assert _observe(receipt, symbol="SON", venue="TXSE") == "no_matching_context"


def test_xelll_cover_subordinated_notes_do_not_classify_the_common_stock():
    # SEC 0000072903-26-000181: exact visible DEI triples from contexts c-2 and c-3.
    common_title = "Common Stock, $2.50 par value"
    debt_title = "6.25% Junior Subordinated Notes due 2085"
    exchange = "Nasdaq Stock Market LLC"
    receipt = _capture(
        _row(common_title, "XEL", exchange, "c-2") + _row(debt_title, "XELLL", exchange, "c-3"),
        contexts=_context("c-2") + _context("c-3"),
    )
    common = _observe(receipt, symbol="XEL", venue="XNAS")
    assert isinstance(common, SecCoverSecurity)
    assert (common.context_ref, common.security_title, common.common_stock) == (
        "c-2",
        common_title,
        True,
    )
    debt = _observe(receipt, symbol="XELLL", venue="XNAS")
    assert isinstance(debt, SecCoverSecurity)
    assert (debt.context_ref, debt.security_title, debt.common_stock) == ("c-3", debt_title, False)
    assert _observe(receipt, symbol="XELLL", venue="XNYS") == "no_matching_context"
    assert _observe(receipt, symbol="XELLL", venue="XNAS", association_cik="0000123455") == (
        "no_matching_context"
    )
    assert _observe(receipt, symbol="XELM", venue="XNAS") == "no_matching_context"


def test_bax_cover_venue_annotation_identifies_only_the_bound_nyse_symbol():
    # SEC 0001628280-26-068278: visible DEI triples c-2 and c-3, raw TradingSymbol f-16/f-19.
    title = "Common Stock, $1.00 par value"
    debt_title = "1.3% Global Notes due 2029"
    exchange = "New York Stock Exchange"
    receipt = _capture(
        _row(title, "BAX (NYSE)", exchange, "c-2") + _row(debt_title, "BAX 29", exchange, "c-3"),
        contexts=_context("c-2") + _context("c-3"),
    )
    stock = _observe(receipt, symbol="BAX")
    assert isinstance(stock, SecCoverSecurity)
    assert (stock.symbol, stock.context_ref, stock.common_stock) == ("BAX", "c-2", True)
    assert (stock.security_title, stock.exchange_label) == (title, exchange)
    assert stock.body_sha256 == receipt.body_sha256
    debt = _observe(receipt, symbol="BAX 29")
    assert isinstance(debt, SecCoverSecurity)
    assert (debt.symbol, debt.context_ref, debt.common_stock) == ("BAX 29", "c-3", None)
    assert _observe(receipt, symbol="BAX", venue="XNAS") == "no_matching_context"
    assert _observe(receipt, symbol="BAX", cutoff=_RECEIVED - timedelta(microseconds=1)) == (
        "not_yet_received"
    )
    assert _observe(receipt, symbol="BAX", association_cik="0000999999") == "no_matching_context"


@pytest.mark.parametrize(
    ("symbol", "exchange", "venue"),
    [
        ("BAX (NYSE)", "NYSE American", "XASE"),
        ("BAX (NYSE)", "Nasdaq", "XNAS"),
        ("BAX (NYSE)", "Nasdaq", "XNYS"),
        ("BAX (NYSE American)", "NYSE", "XNYS"),
        ("BAX (NASDAQ)", "NYSE", "XNYS"),
        ("BAX (Class A)", "NYSE", "XNYS"),
        ("BAX (NYSE) notes", "NYSE", "XNYS"),
        ("BAX 29 (NYSE)", "NYSE", "XNYS"),
        ("BAXX (NYSE)", "NYSE", "XNYS"),
        ("BAX.A (NYSE)", "NYSE", "XNYS"),
    ],
)
def test_explicit_nyse_annotation_does_not_expand_the_bound_symbol_or_venue(
    symbol, exchange, venue
):
    assert _observe(
        _capture(_row("Common Stock", symbol, exchange)), symbol="BAX", venue=venue
    ) == ("no_matching_context")


def test_nyse_annotation_preserves_share_class_and_title_checks():
    receipt = _capture(
        _row("Class A Common Stock", "BIO.A (NYSE)", ref="a")
        + _row("Class B Preferred Stock", "BIO.B (NYSE)", ref="b")
        + _row("American Depositary Shares", "BIO (NYSE)", ref="adr"),
        contexts=_context("a") + _context("b") + _context("adr"),
    )
    ordinary = _observe(receipt, symbol="BIO.A", reported_symbol="BIO-A")
    preferred = _observe(receipt, symbol="BIO.B")
    adr = _observe(receipt, symbol="BIO")
    assert isinstance(ordinary, SecCoverSecurity)
    assert isinstance(preferred, SecCoverSecurity)
    assert isinstance(adr, SecCoverSecurity)
    assert (ordinary.symbol, ordinary.context_ref, ordinary.common_stock) == ("BIO.A", "a", True)
    assert preferred.common_stock is False
    assert adr.common_stock is False
    assert _observe(receipt, symbol="BIO.B", reported_symbol="BIO-B") == "no_matching_context"
    contradictory = _capture(_row("Class A Common Stock", "BIO.B (NYSE)"))
    assert _observe(contradictory, symbol="BIO.B", reported_symbol="BIO-B") == "no_matching_context"


def test_nyse_annotation_does_not_resolve_conflicting_cover_facts():
    rows = _row("Common Stock", "BAX (NYSE)")
    assert _observe(_capture(rows + _fact("TradingSymbol", "BAX")), symbol="BAX") == (
        "ambiguous_context"
    )
    assert _observe(_capture(rows + _fact("SecurityExchangeName", "Nasdaq")), symbol="BAX") == (
        "ambiguous_context"
    )
    assert (
        _observe(
            _capture(
                rows + _row("Common Stock", "BAX", ref="b"), contexts=_context("a") + _context("b")
            ),
            symbol="BAX",
        )
        == "ambiguous_context"
    )


def test_ibacr_cover_keeps_conversion_rights_out_of_the_ordinary_listing():
    # SEC 0001493152-26-056241: visible DEI facts 30-32 (IBAC) and 33-35 (IBACR).
    ordinary = "Common Stock, par value $0.0001 per share"
    rights = "Rights, each right convertible into one-twentieth of one share of common stock"
    exchange = "The NASDAQ Stock Market LLC"
    receipt = _capture(
        _row(ordinary, "IBAC", exchange, "ordinary") + _row(rights, "IBACR", exchange, "rights"),
        contexts=_context("ordinary") + _context("rights"),
    )
    stock = _observe(receipt, symbol="IBAC", venue="XNAS")
    assert isinstance(stock, SecCoverSecurity)
    assert (stock.context_ref, stock.security_title, stock.common_stock) == (
        "ordinary",
        ordinary,
        True,
    )
    right = _observe(receipt, symbol="IBACR", venue="XNAS")
    assert isinstance(right, SecCoverSecurity)
    assert (right.context_ref, right.security_title, right.common_stock) == (
        "rights",
        rights,
        False,
    )
    assert _observe(receipt, symbol="IBACR", venue="XNYS") == "no_matching_context"
    assert _observe(receipt, symbol="IBACR", venue="XNAS", association_cik="0000123455") == (
        "no_matching_context"
    )
    assert _observe(receipt, symbol="IBACU", venue="XNAS") == "no_matching_context"


def test_ndaq_dual_listing_uses_exact_exchange_context_not_nasdaq_brand():
    # SEC 0001120193-26-000020: c-2 has the tagged exchange; c-3 prints Nasdaq
    # Texas, LLC as ordinary text. A shared ticker is not shared venue evidence.
    title = "Common Stock, $0.01 par value per share"
    texas = (
        _fact("Security12bTitle", title, "c-3")
        + _fact("TradingSymbol", "NDAQ", "c-3")
        + "<span>Nasdaq Texas, LLC</span>"
    )
    receipt = _capture(
        _row(title, "NDAQ", "The Nasdaq Stock Market", "c-2") + texas,
        contexts=_context("c-2") + _context("c-3"),
    )
    stock = _observe(receipt, symbol="NDAQ", venue="XNAS")
    assert isinstance(stock, SecCoverSecurity)
    assert (stock.context_ref, stock.common_stock) == ("c-2", True)
    assert _observe(receipt, symbol="NDAQ", venue="TXSE") == "no_matching_context"
    texas_only = _capture(_row(title, "NDAQ", "Nasdaq Texas, LLC"))
    assert _observe(texas_only, symbol="NDAQ", venue="XNAS") == "no_matching_context"


def test_wen_acquisition_cover_separates_ordinary_warrant_and_composite_unit():
    # WEN 2026 Q3 Form 10-Q, accession 0001213900-26-120012. Never infer from W/U suffixes.
    titles = {
        "WENN": ("Class A Ordinary Shares, par value $0.0001 per share", True),
        "WENNW": (
            "Redeemable Warrants, each whole Warrant exercisable for one Class A Ordinary Share",
            False,
        ),
        "WENNU": (
            "Units, each consisting of one Class A Ordinary Share and one-half of one Redeemable Warrant",
            False,
        ),
    }
    receipt = _capture(
        "".join(
            _row(title, symbol, "The Nasdaq Stock Market LLC", symbol)
            for symbol, (title, _) in titles.items()
        ),
        contexts="".join(_context(symbol) for symbol in titles),
    )
    for symbol, (title, expected) in titles.items():
        security = _observe(receipt, symbol=symbol, venue="XNAS")
        assert isinstance(security, SecCoverSecurity)
        assert (security.symbol, security.security_title, security.common_stock) == (
            symbol,
            title,
            expected,
        )
    assert _observe(receipt, symbol="WENNW", venue="XNYS") == "no_matching_context"
    assert _observe(receipt, symbol="WENNWT", venue="XNAS") == "no_matching_context"
    assert _observe(receipt, symbol="WENNW", venue="XNAS", association_cik="0000999999") == (
        "no_matching_context"
    )
    assert _observe(receipt, symbol="WENNW", venue="XNAS", reported_symbol="wenNW") == (
        "no_matching_context"
    )


def test_no_par_common_stock_does_not_classify_notes_on_same_filing_cover():
    # Separate security contexts from Lumen's 2026-09-30 Form 10-Q.
    titles = {
        "LUMN": "Common Stock, no par value per share",
        "CTGG": "Guarantees of Qwest Corporation's 6.500% Senior Notes due 2051, denominations of $25",
        "CTHH": "Guarantees of Qwest Corporation's 6.750% Senior Notes due 2052, denominations of $25",
    }
    receipt = _capture(
        "".join(
            _row(title, symbol, "The Nasdaq Stock Market LLC", symbol)
            for symbol, title in titles.items()
        ),
        contexts="".join(_context(symbol) for symbol in titles),
    )
    for symbol in titles:
        security = _observe(receipt, symbol=symbol, venue="XNAS")
        assert isinstance(security, SecCoverSecurity)
        assert security.symbol == symbol
        assert security.common_stock is (True if symbol == "LUMN" else None)


def test_one_share_class_does_not_inherit_another_class_title():
    receipt = _capture(
        _row("Common Stock", symbol="ABC.A", ref="a")
        + _row("Preferred Stock", symbol="ABC.B", ref="b"),
        contexts=_context("a") + _context("b"),
    )
    class_a, class_b = _observe(receipt), _observe(receipt, symbol="ABC.B")
    assert isinstance(class_a, SecCoverSecurity)
    assert class_a.common_stock is True
    assert isinstance(class_b, SecCoverSecurity)
    assert class_b.common_stock is False
    assert class_a.context_ref != class_b.context_ref
    assert _observe(receipt, symbol="ABC") == "no_matching_context"


def test_exact_bound_class_spelling_can_identify_filed_common_stock():
    receipt = _capture(
        _row("Common Stock", symbol="BIO", ref="a")
        + _row("Class B Common Stock, Par Value $0.0001 per share", symbol="BIO.B", ref="b"),
        contexts=_context("a") + _context("b"),
    )
    class_b = _observe(receipt, symbol="BIO.B", reported_symbol="BIO-B")
    assert isinstance(class_b, SecCoverSecurity)
    assert class_b.common_stock is True
    assert (class_b.symbol, class_b.context_ref) == ("BIO.B", "b")
    assert _observe(receipt, symbol="BIO.B", reported_symbol="BIO-A") == "no_matching_context"
    assert _observe(receipt, symbol="BIO-B") == "no_matching_context"
    assert (
        _observe(receipt, symbol="BIO.B", reported_symbol="BIO-B", association_cik="0000999999")
        == "no_matching_context"
    )


@pytest.mark.parametrize("title", ["Class A Common Stock", "Common Stock Class A"])
def test_conflicting_cover_class_title_disqualifies_only_the_alternate(title):
    receipt = _capture(_row(title, symbol="BIO.B"))
    assert _observe(receipt, symbol="BIO.B", reported_symbol="BIO-B") == "no_matching_context"
    exact = _observe(receipt, symbol="BIO.B")
    assert isinstance(exact, SecCoverSecurity)
    assert exact.common_stock is True


def test_bound_series_common_stock_keeps_each_class_in_its_own_cover_context():
    # The legal series name does not have to be the ticker's suffix.
    title = "Series N Non-Voting Common Stock, $0.001 par value"
    receipt = _capture(
        _row("Common Stock", symbol="UHAL", ref="a") + _row(title, symbol="UHAL.B", ref="b"),
        contexts=_context("a") + _context("b"),
    )
    ordinary = _observe(receipt, symbol="UHAL")
    series = _observe(receipt, symbol="UHAL.B", reported_symbol="UHAL-B")
    assert isinstance(ordinary, SecCoverSecurity)
    assert isinstance(series, SecCoverSecurity)
    assert (ordinary.symbol, ordinary.context_ref, ordinary.common_stock) == ("UHAL", "a", True)
    assert (series.symbol, series.context_ref, series.common_stock) == ("UHAL.B", "b", True)
    assert series.security_title == title
    assert _observe(receipt, symbol="UHAL.N", reported_symbol="UHAL-N") == "no_matching_context"
    assert (
        _observe(receipt, symbol="UHAL.B", reported_symbol="UHAL-B", venue="XNAS")
        == "no_matching_context"
    )
    assert (
        _observe(receipt, symbol="UHAL.B", reported_symbol="UHAL-B", association_cik="0000999999")
        == "no_matching_context"
    )


@pytest.mark.parametrize(
    "title",
    [
        "Series N Class A Non-Voting Common Stock",
        "Series N Non-Voting Common Stock Class A",
        "Series N Non-Voting Preferred Stock",
        "Series N American Depositary Shares",
        "Series N Common Stock Purchase Warrants",
    ],
)
def test_series_prefix_does_not_admit_the_wrong_class_or_a_noncommon_security(title):
    receipt = _capture(_row(title, symbol="UHAL.B"))
    assert _observe(receipt, symbol="UHAL.B", reported_symbol="UHAL-B") == "no_matching_context"


def test_bound_series_common_stock_still_rejects_competing_cover_contexts():
    title = "Series N Non-Voting Common Stock, $0.001 par value"
    receipt = _capture(
        _row(title, symbol="UHAL.B", ref="a") + _row(title, symbol="UHAL-B", ref="b"),
        contexts=_context("a") + _context("b"),
    )
    assert _observe(receipt, symbol="UHAL.B", reported_symbol="UHAL-B") == "ambiguous_context"


def test_generic_common_title_is_enough_when_both_bound_symbols_identify_the_same_class():
    receipt = _capture(_row("Common Stock", symbol="BIO.B"))
    observed = _observe(receipt, symbol="BIO.B", reported_symbol="BIO-B")
    assert isinstance(observed, SecCoverSecurity)
    assert observed.common_stock is True


def test_dual_cover_spellings_for_one_bound_class_are_ambiguous():
    receipt = _capture(
        _row("Common Stock", symbol="BIO-B", ref="a")
        + _row("Common Stock", symbol="BIO.B", ref="b"),
        contexts=_context("a") + _context("b"),
    )
    assert _observe(receipt, symbol="BIO.B", reported_symbol="BIO-B") == "ambiguous_context"


@pytest.mark.parametrize(
    ("cover_symbol", "title"),
    [
        ("BIO/B", "Common Stock"),
        ("BIOB", "Common Stock"),
        ("BIO.A", "Common Stock"),
        ("BIO.B", "Preferred Stock"),
    ],
)
def test_unwitnessed_spelling_or_noncommon_alternative_does_not_expand_cover_match(
    cover_symbol, title
):
    receipt = _capture(_row(title, symbol=cover_symbol))
    assert _observe(receipt, symbol="BIO.B", reported_symbol="BIO-B") == "no_matching_context"


# The SEC 0000014693-26-000052 cover has BFA/BFB in c-2/c-3
# (its notes are BF28 in c-4). Keep the actual class titles and raw symbols.
_BFA_TITLE = "Class A Common Stock (voting), $0.15 par value"
_BFB_TITLE = "Class B Common Stock (nonvoting), $0.15 par value"
_BF_LISTINGS = frozenset({("XNYS", "BF.A"), ("XNYS", "BF.B"), ("XNYS", "BF28")})


def test_compact_nyse_class_cover_needs_the_fixed_roster_and_keeps_raw_symbol():
    receipt = _capture(
        _row(_BFA_TITLE, "BFA", "NYSE", "c-2")
        + _row(_BFB_TITLE, "BFB", "NYSE", "c-3")
        + _row("2.600% Notes due 2028", "BF28", "NYSE", "c-4"),
        contexts=_context("c-2") + _context("c-3") + _context("c-4"),
    )
    for share_class, context, title in (("A", "c-2", _BFA_TITLE), ("B", "c-3", _BFB_TITLE)):
        symbol, reported = f"BF.{share_class}", f"BF-{share_class}"
        result = _observe(
            receipt, symbol=symbol, reported_symbol=reported, listing_keys=_BF_LISTINGS
        )
        assert isinstance(result, SecCoverSecurity)
        assert (result.symbol, result.context_ref, result.security_title) == (
            f"BF{share_class}",
            context,
            title,
        )
        assert result.common_stock is True
        assert result.body_sha256 == receipt.body_sha256
        for scope in (
            None,
            frozenset(),
            _BF_LISTINGS | {("XNYS", f"BF{share_class}")},
        ):
            stock = _observe(receipt, symbol=symbol, reported_symbol=reported, listing_keys=scope)
            assert stock == "no_matching_context"
    note = _observe(receipt, symbol="BF28", listing_keys=_BF_LISTINGS)
    assert isinstance(note, SecCoverSecurity)
    assert note.common_stock is None
    assert _observe(receipt, symbol="BF", listing_keys=_BF_LISTINGS) == "no_matching_context"


@pytest.mark.parametrize(
    ("title", "symbol", "venue", "cik"),
    [
        ("Common Stock", "BFA", "NYSE", _CIK),
        (_BFB_TITLE, "BFA", "NYSE", _CIK),
        (_BFA_TITLE.replace("Common Stock", "Preferred Stock"), "BFA", "NYSE", _CIK),
        (_BFA_TITLE + " and warrants", "BFA", "NYSE", _CIK),
        (_BFA_TITLE, "BF/A", "NYSE", _CIK),
        (_BFA_TITLE, "BFB", "NYSE", _CIK),
        (_BFA_TITLE, "BFA", "Nasdaq", _CIK),
        (_BFA_TITLE, "BFA", "NYSE", "0000654321"),
        (_BFA_TITLE, "BFA (NYSE)", "NYSE", _CIK),
        (_BFA_TITLE, "BFA", "", _CIK),
    ],
)
def test_compact_nyse_spelling_does_not_prove_generic_or_mismatched_security(
    title, symbol, venue, cik
):
    receipt = _capture(_row(title, symbol, venue), contexts=_context(cik=cik))
    assert (
        _observe(receipt, symbol="BF.A", reported_symbol="BF-A", listing_keys=_BF_LISTINGS)
        == "no_matching_context"
    )


@pytest.mark.parametrize(
    "exact",
    [
        _fact("TradingSymbol", "BF-A", "b") + _fact("SecurityExchangeName", "NYSE", "b"),
        _row(_BFB_TITLE, "BF.A", "NYSE", "b"),
        _row(_BFA_TITLE, "BF.A", "Nasdaq", "b"),
        _fact("TradingSymbol", "BF.A (NYSE)", "b"),
    ],
)
def test_compact_nyse_spelling_cannot_repair_an_existing_invalid_bound_token(exact):
    receipt = _capture(
        _row(_BFA_TITLE, "BFA", "NYSE", "a") + exact,
        contexts=_context("a") + _context("b"),
    )
    assert (
        _observe(receipt, symbol="BF.A", reported_symbol="BF-A", listing_keys=_BF_LISTINGS)
        == "no_matching_context"
    )


def test_compact_nyse_spelling_keeps_existing_exact_or_punctuated_evidence_authoritative():
    receipt = _capture(
        _row(_BFA_TITLE, "BFA", "NYSE", "a") + _row("Common Stock", "BF.A", "NYSE", "b"),
        contexts=_context("a") + _context("b"),
    )
    stock = _observe(receipt, symbol="BF.A", reported_symbol="BF-A", listing_keys=_BF_LISTINGS)
    assert isinstance(stock, SecCoverSecurity)
    assert (stock.symbol, stock.context_ref, stock.common_stock) == ("BF.A", "b", True)
    unknown = _capture(
        _row(_BFA_TITLE, "BFA", "NYSE", "a") + _row("Capital Stock", "BF.A", "NYSE", "b"),
        contexts=_context("a") + _context("b"),
    )
    stock = _observe(unknown, symbol="BF.A", listing_keys=_BF_LISTINGS)
    assert isinstance(stock, SecCoverSecurity)
    assert (stock.symbol, stock.context_ref, stock.common_stock) == ("BF.A", "b", None)


@pytest.mark.parametrize(
    "extra",
    [
        _row(_BFA_TITLE, "BFA", "NYSE", "b"),
        _fact("Security12bTitle", _BFB_TITLE, "a"),
        _fact("TradingSymbol", "BFB", "a"),
        _fact("SecurityExchangeName", "Nasdaq", "a"),
    ],
)
def test_compact_nyse_spelling_requires_one_context_with_one_value_per_fact(extra):
    receipt = _capture(
        _row(_BFA_TITLE, "BFA", "NYSE", "a") + extra,
        contexts=_context("a") + _context("b"),
    )
    assert (
        _observe(receipt, symbol="BF.A", reported_symbol="BF-A", listing_keys=_BF_LISTINGS)
        == "ambiguous_context"
    )


def test_nyse_american_common_shares_form_of_title_is_ordinary_not_main_nyse():
    receipt = _capture(_row("Common shares, no par value", symbol="UUUU", venue="NYSE American"))
    observed = _observe(receipt, symbol="UUUU", venue="XASE")
    assert isinstance(observed, SecCoverSecurity)
    assert observed.common_stock is True
    assert observed.security_title == "Common shares, no par value"
    assert _observe(receipt, symbol="UUUU", venue="XNYS") == "no_matching_context"


@pytest.mark.parametrize(
    "symbol_facts",
    [
        _fact("TradingSymbol", "ABC.A", "b"),
        _fact("TradingSymbol", "ABC.A", "missing"),
        _fact("TradingSymbol", "ABC.A", "a", attrs=' continuedAt="later"'),
        '<span hidden="hidden">' + _fact("TradingSymbol", "ABC.A") + "</span>",
        '<span style="font-size: 0; DISPLAY : none !important">'
        + _fact("TradingSymbol", "ABC.A")
        + "</span>",
        '<span aria-hidden="true">' + _fact("TradingSymbol", "ABC.A") + "</span>",
    ],
)
def test_title_symbol_and_venue_must_be_visible_and_bound_to_one_declared_context(symbol_facts):
    visible = (
        _fact("Security12bTitle", "Common Stock")
        + symbol_facts
        + _fact("SecurityExchangeName", "NYSE")
    )
    receipt = _capture(
        visible, contexts=_context("a") + _context("b"), hidden=_fact("TradingSymbol", "ABC.A")
    )
    assert _observe(receipt) == "no_matching_context"


@pytest.mark.parametrize(
    "contexts",
    [_context(cik="0000654321"), _context(scheme="http://example.org/CIK"), _context() * 2],
)
def test_wrong_or_ambiguous_entity_context_is_not_an_issuer_match(contexts):
    assert _observe(_capture(contexts=contexts)) == "no_matching_context"


def test_conflicting_titles_and_duplicate_matching_contexts_are_ambiguous():
    added = _fact("Security12bTitle", "Preferred Stock")
    assert _observe(_capture(_row() + added)) == "ambiguous_context"
    assert (
        _observe(_capture(_row() + _row(ref="b"), contexts=_context("a") + _context("b")))
        == "ambiguous_context"
    )


@pytest.mark.parametrize(
    ("visible", "mic"),
    [
        ("The Nasdaq Stock Market LLC", "XNAS"),
        ("New York Stock Exchange", "XNYS"),
        ("NYSE American LLC", "XASE"),
        ("NYSE Arca, Inc.", "ARCX"),
        ("Cboe BZX Exchange, Inc.", "BATS"),
        ("The Texas Stock Exchange", "TXSE"),
        ("TXSE", "TXSE"),
    ],
)
def test_filing_cover_requires_the_identified_primary_listing_venue(visible, mic):
    correct = _observe(_capture(_row(venue=visible)), venue=mic)
    assert isinstance(correct, SecCoverSecurity)
    assert (correct.exchange_label, correct.primary_mic) == (visible, mic)
    wrong = "XNYS" if mic != "XNYS" else "XASE"
    assert _observe(_capture(_row(venue=visible)), venue=wrong) == "no_matching_context"


@pytest.mark.parametrize("venue", ["NYSE", "NYSE Texas", "Nasdaq Texas", "TXSD"])
def test_other_texas_venues_and_the_previous_nyse_listing_are_not_txse_cover_evidence(venue):
    assert _observe(_capture(_row(venue=venue)), venue="TXSE") == "no_matching_context"


@pytest.mark.parametrize("generic_venue", ["CBOE", "Cboe BYX Exchange, Inc.", "NYSE Group"])
def test_generic_venue_and_a_different_cboe_exchange_are_not_bzx_proof(generic_venue):
    assert _observe(_capture(_row(venue=generic_venue)), venue="BATS") == "no_matching_context"


@pytest.mark.parametrize(
    "bad",
    [
        {"response_url": _URL + "?other"},
        {"request_url": _URL.replace(_PRIMARY, "ex99.htm")},
        {"status_code": 206},
        {"redirected": True},
        {"complete": False},
        {"body_sha256": "0" * 64},
        {"received_at": _ACCEPTED - timedelta(seconds=1)},
    ],
)
def test_original_primary_document_clock_completed_scope_and_hash_are_required(bad):
    assert _observe(replace(_capture(), **bad)) == "unusable_filing_original"


def test_bad_future_receipt_does_not_fake_missing_or_negative_evidence():
    future = replace(
        _capture(), body_sha256="0" * 64, received_at=_CUTOFF + timedelta(microseconds=1)
    )
    assert _observe(future) == "not_yet_received"


def test_wrong_taxonomy_does_not_supply_sec_dei_facts():
    assert _observe(_capture(namespace="https://example.org/dei/2026")) == "no_matching_context"


def test_active_dtd_malformed_xhtml_and_size_are_not_admitted(monkeypatch):
    assert _observe(_capture(doctype="<!DOCTYPE html [ ]>")) == "unusable_filing_original"
    incomplete = _capture()
    cut = incomplete.body[:-10]
    assert (
        _observe(replace(incomplete, body=cut, body_sha256=sha256(cut).hexdigest()))
        == "unusable_filing_original"
    )
    original = _capture()
    monkeypatch.setattr(sec_filing_cover, "SEC_ORIGINAL_MAX_BYTES", len(original.body))
    assert isinstance(_observe(original), SecCoverSecurity)
    monkeypatch.setattr(sec_filing_cover, "SEC_ORIGINAL_MAX_BYTES", len(original.body) - 1)
    assert _observe(original) == "unusable_filing_original"


def test_large_complete_primary_preserves_visible_cover_identity():
    original = _capture()
    body = original.body.replace(b"</body>", b"<!--" + b"x" * (16 * 1024 * 1024) + b"--></body>")
    assert 16 * 1024 * 1024 < len(body) <= sec_filing_cover.SEC_ORIGINAL_MAX_BYTES
    observed = _observe(replace(original, body=body, body_sha256=sha256(body).hexdigest()))
    assert isinstance(observed, SecCoverSecurity)
    assert (observed.symbol, observed.common_stock) == ("ABC.A", True)


_CERT_SCOPE = (
    'This Amendment No. 1 (the "Amendment") to the Annual Report on Form 10-K of '
    'Example Inc. (the "Company") for the fiscal year ended December 31, 2025, '
    'originally filed with the Securities and Exchange Commission (the "SEC") on '
    'February 1, 2026 (the "Original Filing"), is being filed solely for the '
    "purpose of filing revised versions of Exhibits 31.1 and 31.2 (the "
    '"Exhibits") filed with the Original Filing. The Company is filing revised '
    "Exhibits solely in order to include in the certifications set forth in the "
    "Exhibits the language of revised paragraph 4(b), which was inadvertently "
    "omitted from the certifications when originally filed. The Amendment does "
    "not reflect events occurring after the date of the filing of the Original "
    "Filing or modify or update any of the other disclosures contained therein in "
    "any way. Accordingly, the Amendment should be read in conjunction with the "
    "Original Filing. This Amendment consists solely of the preceding cover page, "
    "this explanatory note, the signature page and the revised certifications. "
    "Because no financial statements have been included in this Amendment, "
    "paragraph 3 of each of the certifications set forth in the Exhibits has been "
    "omitted."
)
_PROXY_SCOPE = (
    'Example Inc. (the "Company") is filing this Amendment No. 1 (this '
    '"Amendment") to its Annual Report on Form 10-K for the fiscal year ended '
    "December 31, 2025, as filed with the Securities and Exchange Commission (the "
    '"SEC") on February 1, 2026 (the "Fiscal 2025 Form 10-K"), solely to provide '
    "the remaining information required by Items 10-14 of Part III of Form 10-K. "
    "Except as it relates to the provision of such information, this Amendment "
    "does not reflect subsequent events occurring after the filing date of the "
    "Fiscal 2025 Form 10-K or modify or update in any way disclosures made in the "
    "Fiscal 2025 Form 10-K. Pursuant to Rule 12b-15 under the Securities Exchange "
    'Act of 1934, as amended (the "Exchange Act"), this Amendment also contains '
    "new certifications of the Company's principal executive officer and "
    "principal financial officer pursuant to Section 302 of the Sarbanes-Oxley "
    "Act of 2002. Because no financial statements are included in this Amendment "
    "and this Amendment does not contain or amend any disclosure with respect to "
    "Items 307 or 308 of Regulation S-K promulgated by the SEC under the Exchange "
    "Act, paragraphs 3, 4 and 5 of the Section 302 certifications have been "
    "omitted. In addition, because no financial statements are included in this "
    "Amendment, new certifications of the Company's principal executive officer "
    "and principal financial officer pursuant to Section 906 of the "
    "Sarbanes-Oxley Act of 2002 are not required to be included with this "
    "Amendment."
)


@pytest.mark.parametrize(
    ("scope", "fault"),
    [
        ("proxy", None),
        ("cert", None),
        ("proxy", "flag"),
        ("cert", "correction"),
        ("proxy", "flag_transform_conflict"),
        ("cert", "correction_transform_conflict"),
        ("cert", "continuation"),
        ("proxy", "wrong_context"),
        ("proxy", "extra_item"),
    ],
)
def test_explicit_nonfinancial_annual_amendment_scope(scope, fault):
    original = sec_filing_cover.SecPeriodicSubmissionMetadata(
        _CIK,
        "0000123456-26-000001",
        "10-K",
        datetime(2026, 2, 1, tzinfo=UTC),
        date(2025, 12, 31),
        "old.htm",
        _RECEIVED,
        "old",
    )
    amendment = sec_filing_cover.SecPeriodicSubmissionMetadata(
        _CIK,
        _ACCESSION,
        "10-K/A",
        _ACCEPTED,
        original.report_end,
        _PRIMARY,
        _RECEIVED,
        "new",
    )
    text = _PROXY_SCOPE if scope == "proxy" else _CERT_SCOPE
    cik = "0000999999" if fault == "wrong_context" else _CIK
    context = (
        f'<xbrli:context id="a"><xbrli:entity><xbrli:identifier scheme="http://www.sec.gov/CIK">'
        f"{cik}</xbrli:identifier></xbrli:entity><xbrli:period>"
        "<xbrli:startDate>2025-01-01</xbrli:startDate><xbrli:endDate>2025-12-31</xbrli:endDate>"
        "</xbrli:period></xbrli:context>"
    )
    flag_transform = "fixed-false" if fault == "flag_transform_conflict" else "fixed-true"
    hidden = _fact(
        "AmendmentFlag",
        "false" if fault == "flag" else "true",
        attrs=f' format="ixt:{flag_transform}"',
    )
    correction_transform = fault == "correction_transform_conflict"
    hidden += _fact(
        "DocumentFinStmtErrorCorrectionFlag",
        "false" if correction_transform else "☒" if fault == "correction" else "☐",
        attrs=' format="ixt:fixed-true"'
        if correction_transform
        else ' format="ixt-sec:boolballotbox"',
    )
    if scope == "proxy":
        hidden += _fact("AmendmentDescription", text)
        note = f"<p>EXPLANATORY NOTE</p><p>{escape(text)}</p><p>PART III</p>"
    else:
        continuation = "missing" if fault == "continuation" else "continued"
        heading = _fact(
            "AmendmentDescription", "EXPLANATORY NOTE", attrs=f' continuedAt="{continuation}"'
        )
        note = f'<p>{heading}</p><ix:continuation id="continued"><p>{escape(text)}</p></ix:continuation><p>PART IV</p>'
    if fault == "extra_item":
        note += "<p>Item 7. Restated Results</p>"
    capture = _capture("", contexts=context, hidden=hidden)
    body = capture.body.replace(
        b"<html ",
        b'<html xmlns:ixt="http://www.xbrl.org/inlineXBRL/transformation/2022-02-16" '
        b'xmlns:ixt-sec="http://www.sec.gov/inlineXBRL/transformation/2015-08-31" ',
        1,
    ).replace(b"</body>", (f"<p>{_fact('DocumentType', '10-K/A')}</p>{note}</body>").encode())
    capture = replace(capture, body=body, body_sha256=sha256(body).hexdigest())
    assert sec_filing_cover.proves_nonfinancial_annual_amendment(
        capture,
        amendment=amendment,
        original=original,
        original_filing_date=date(2026, 2, 1),
        cutoff=_CUTOFF,
    ) is (fault is None)
