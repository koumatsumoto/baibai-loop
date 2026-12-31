"""JPX receipt URL identity and general transport admission have different scopes."""

import json
import subprocess
import sys

import pytest

from baibai_engine.data_collection.providers.jpx.models import (
    JPXAcquisitionError,
    validate_jpx_url,
)
from baibai_engine.primitives.jpx_disclosure import disclosure_identity
from baibai_jobs.acquisition.financial_pdfs import receive


@pytest.mark.parametrize(
    ("url", "ticker", "number"),
    [
        (
            "https://www2.jpx.co.jp/disc/64900/140120261109569770.pdf",
            "6490",
            "20261109569770",
        ),
        (
            "https://www2.jpx.co.jp/disc/285A0/140120261109569771.pdf",
            "285A",
            "20261109569771",
        ),
    ],
)
def test_jpx_disclosure_identity_preserves_alphanumeric_code_and_number(url, ticker, number):
    assert validate_jpx_url(url) is None
    assert disclosure_identity(url) == (ticker, number)


@pytest.mark.parametrize(
    "url",
    [
        "http://www2.jpx.co.jp/disc/64900/140120261109569770.pdf",
        "https://www2.jpx.co.jp/disc/64901/140120261109569770.pdf",
        "https://www2.jpx.co.jp/disc/64900/14012026110956977.pdf",
        "https://www2.jpx.co.jp/disc/64900/140120261109569770.pdf?a=1",
        "https://www2.jpx.co.jp/disc/64900/140120261109569770.pdf#p",
        "https://www2.jpx.co.jp.evil.example/disc/64900/140120261109569770.pdf",
    ],
)
def test_disclosure_and_transport_reject_nonmatching_disclosure(url):
    with pytest.raises(JPXAcquisitionError, match="JPX source must use"):
        validate_jpx_url(url)
    with pytest.raises(ValueError, match="unsupported JPX financial PDF URL"):
        disclosure_identity(url)


def test_general_jpx_site_page_remains_valid_transport_not_pdf(tmp_path):
    url = "https://www.jpx.co.jp/listing/stocks/new/index.html?next=1#details"
    assert validate_jpx_url(url) is None
    with pytest.raises(ValueError, match="unsupported JPX financial PDF URL"):
        disclosure_identity(url)
    manifest = tmp_path / "receipts.json"
    manifest.write_text(json.dumps([{"requested_url": url}]))
    output = tmp_path / "capture"
    with pytest.raises(ValueError, match="financial PDF import requires a JPX disclosure URL"):
        receive(manifest, output)
    assert not output.exists()
    manifest.write_text(json.dumps([{"requested_url": url.replace("https:", "http:")}]))
    with pytest.raises(JPXAcquisitionError, match="JPX source must use"):
        receive(manifest, output)
    assert not output.exists()


def test_listed_successor_wire_does_not_import_financial_statement_parser():
    script = (
        "import sys;"
        "import baibai_engine.machine_analysis.models.market_context.listed_successor_plan;"
        "assert 'baibai_engine.machine_analysis.observations.financials.pdf_statements' "
        "not in sys.modules;"
        "assert 'baibai_engine.data_collection.providers.jpx.models' not in sys.modules"
    )
    subprocess.run([sys.executable, "-c", script], check=True)
