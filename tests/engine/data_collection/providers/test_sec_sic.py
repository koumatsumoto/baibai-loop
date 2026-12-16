"""Synthetic cutoff and source binding checks for SEC's native SIC field."""

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from unittest.mock import Mock
from uuid import UUID

import pytest

from baibai_engine.data_collection.providers.sec_edgar import (
    SecEdgarQuery,
    SecEdgarReceipt,
    SecReportedTicker,
    observe_reported_ticker,
)
from baibai_engine.data_collection.providers.sec_sic import observe_sec_issuer_industry

_RECEIVED = datetime(2026, 11, 27, 12, tzinfo=timezone(timedelta(hours=-5)))


def _submissions(cik="0000021344", **fields):
    body = json.dumps(
        {
            "cik": cik,
            "tickers": ["SYNTH"],
            "filings": {
                "recent": {"accessionNumber": [], "form": [], "acceptanceDateTime": []},
                "files": [],
            },
            **fields,
        }
    ).encode()
    return SecEdgarReceipt(
        SecEdgarQuery("submissions", cik),
        UUID(int=1),
        _RECEIVED,
        200,
        body,
        "received",
        False,
        None,
    )


@pytest.mark.parametrize(
    ("cik", "code", "category"),
    [
        ("0000764065", "1000", "non_financial"),  # CLF, SEC 10-Q 2026-09-30.
        ("0000021344", "2080", "non_financial"),  # Official example: beverages.
        ("0000070866", "3578", "non_financial"),  # VYX, SEC 10-Q 2026-09-30.
        ("0000277948", "4011", "non_financial"),  # CSX, SEC 10-Q 2026-09-30.
        ("0001090727", "4210", "non_financial"),  # UPS, SEC 10-Q 2026-09-30.
        ("0000878927", "4213", "non_financial"),  # ODFL, SEC 10-Q 2026-09-30.
        ("0001492691", "4213", "non_financial"),  # KNX, SEC 10-Q 2026-09-30.
        ("0001166003", "4700", "unknown"),  # XPO is not in the SEC 4213 group.
        ("0000092380", "4512", "non_financial"),  # Southwest Airlines, SEC 10-Q 2026-09-30.
        ("0001652044", "7370", "non_financial"),  # Alphabet's filed primary SIC.
        ("0000019617", "6021", "financial"),  # Official example: national commercial banks.
        ("0000000123", "6331", "financial"),
        ("0000000123", "6200", "financial"),
        ("0000000123", "4378", "unknown"),
        ("0000745308", "6552", "unknown"),  # Land development remains unclassified.
        ("0000000123", "6770", "unknown"),  # Blank checks.
        ("0000000123", "6799", "unknown"),  # Investors, NEC: no operating-sector conclusion.
        ("0000000123", "6798", "unknown"),  # Not sufficient to classify a REIT.
        ("0000000123", "7389", "unknown"),  # Generic services can include financial firms.
    ],
)
def test_only_documented_clear_codes_classify_an_issuer(cik, code, category):
    receipt = _submissions(cik, sic=code)
    observed = observe_sec_issuer_industry(receipt, expected_cik=cik, cutoff=_RECEIVED)
    assert observed is not None
    assert (observed.issuer_cik, observed.sic, observed.category) == (cik, code, category)
    assert observed.received_at == _RECEIVED.astimezone(UTC)
    assert observed.receipt_id == receipt.receipt_id
    assert observed.body_sha256 == receipt.body_sha256


@pytest.mark.parametrize(
    "code", [None, "", "0", "0000", " 6021", "６０２１", 2080, ["2080", "6021"]]
)
def test_missing_or_mixed_sic_cannot_use_the_narrative_as_industry(code):
    receipt = _submissions(sic=code, sicDescription="BANK")
    observed = observe_sec_issuer_industry(receipt, expected_cik="21344", cutoff=_RECEIVED)
    assert observed is not None
    assert (observed.sic, observed.category) == (None, "unknown")


@pytest.mark.parametrize(
    "update",
    [
        {"request": SecEdgarQuery("submissions", "19617")},
        {"request": SecEdgarQuery("companyfacts", "21344")},
        {"status_code": 206},
        {"state": "issuer_mismatch"},
        {"_transfer_failure": "incomplete_transfer"},
        {"received_at": _RECEIVED + timedelta(microseconds=1)},
        {"body": _submissions("19617", sic="6021").body},
        {
            "body": _submissions(sic="2080").body.replace(
                b'"sic": "2080"', b'"sic": "2080", "sic": "6021"'
            )
        },
    ],
)
def test_untrusted_late_or_ambiguous_receipts_do_not_establish_a_classification(update):
    receipt = replace(_submissions(sic="2080"), **update)
    assert observe_sec_issuer_industry(receipt, expected_cik="21344", cutoff=_RECEIVED) is None


def test_unzoned_cutoff_is_not_a_verified_clock():
    with pytest.raises(ValueError, match="offset"):
        observe_sec_issuer_industry(
            _submissions(sic="2080"), expected_cik="21344", cutoff=_RECEIVED.replace(tzinfo=None)
        )


@pytest.mark.parametrize("symbols", [("SYNTH",), ("SYNTH.A", "SYNTH.B")])
def test_tickers_and_sic_share_one_decode_per_receipt(monkeypatch, symbols):
    receipt = _submissions(tickers=symbols, exchanges=["Nasdaq"], sic="7370")
    decode = Mock(wraps=json.loads)
    monkeypatch.setattr(json, "loads", decode)

    for index, symbol in enumerate(symbols):
        observed = observe_reported_ticker(
            receipt,
            symbol=symbol,
            expected_cik="21344",
            expected_exchange="NASDAQ",
            cutoff=_RECEIVED,
        )
        assert isinstance(observed, SecReportedTicker)
        assert observed.ticker_pointer == f"/tickers/{index}"
    industry = observe_sec_issuer_industry(receipt, expected_cik="21344", cutoff=_RECEIVED)
    assert industry is not None
    assert industry.sic == "7370"
    assert decode.call_count == 1

    earlier = _RECEIVED - timedelta(microseconds=1)
    assert observe_sec_issuer_industry(receipt, expected_cik="21344", cutoff=earlier) is None
    changed = replace(receipt, body=_submissions(tickers=["X", "X"], sic="4700").body)
    assert (
        observe_reported_ticker(changed, symbol="X", expected_cik="21344", cutoff=_RECEIVED)
        == "ticker_list_unverified"
    )
    industry = observe_sec_issuer_industry(changed, expected_cik="21344", cutoff=_RECEIVED)
    assert industry is not None
    assert (industry.sic, industry.category) == ("4700", "unknown")
    assert decode.call_count == 2
