from __future__ import annotations

import gc
import json
import sys
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from uuid import UUID

import httpx2
import pytest
from httpx2 import ByteStream, MockTransport, Request, Response, SyncByteStream

from baibai_engine.data_collection.providers import sec_edgar
from baibai_engine.data_collection.providers.sec_edgar import (
    SecEdgarQuery,
    SecEdgarReceipt,
    capture_sec_edgar,
)

_CONTACT = "edgar-team@research.example.org"
_TIME = datetime.fromisoformat("2026-02-17T12:00:52.112233-05:00")
_ATTEMPT = UUID("f8a16217-47bc-4675-9e45-1fc2b1327df5")
_FACTS = b'{"cik":10789,"entityName":"Synthetic","facts":{}}\n'
_SUBMISSIONS = (
    b'{"cik":"0000010789","filings":{"recent":{"form":["10-Q"],'
    b'"accessionNumber":["0000099999-25-000001"],"acceptanceDateTime":["2025-12-08T20:11:12Z"]},'
    b'"files":[{"name":"CIK0000010789-submissions-001.json"}]}}'
)


def _response(
    body: bytes,
    *,
    status: int = 200,
    headers: dict[str, str] | None = None,
    request: Request | None = None,
) -> Response:
    return Response(status, headers=headers, stream=ByteStream(body), request=request)


def _capture(query: SecEdgarQuery, fake, **overrides):
    return capture_sec_edgar(
        query,
        **{
            "transport": MockTransport(fake),
            "contact_email": _CONTACT,
            "attempt_id": _ATTEMPT,
            "clock": lambda: _TIME,
            **overrides,
        },
    )


@pytest.mark.parametrize(
    ("endpoint", "path", "body", "has_older"),
    [
        ("companyfacts", "/api/xbrl/companyfacts", _FACTS, None),
        ("submissions", "/submissions", _SUBMISSIONS, True),
    ],
)
def test_fixed_get_only_and_original_bytes(endpoint, path, body, has_older) -> None:
    seen = []

    def fake(req):
        seen.append(req)
        return _response(body, headers={"Date": "Tue, 02 Dec 2025 04:15:05 GMT"})

    query = SecEdgarQuery(endpoint, "10789")
    receipt = _capture(query, fake)
    assert len(seen) == 1  # No older filing URL, even when advertised.
    req = seen[0]
    assert req.method == "GET"
    assert str(req.url) == f"https://data.sec.gov{path}/CIK0000010789.json" == query.url
    assert req.headers["Host"] == "data.sec.gov"
    assert req.headers["Accept"] == "application/json"
    assert req.headers["Accept-Encoding"] == "identity"
    assert req.headers["User-Agent"] == f"Baibai Loop {_CONTACT}"
    assert "Authorization" not in req.headers
    assert "Cookie" not in req.headers
    assert isinstance(receipt, SecEdgarReceipt)
    assert receipt.state == "received"
    assert (receipt.request, receipt.attempt_id) == (query, _ATTEMPT)
    assert receipt.body == body
    assert receipt.body_sha256 == sha256(body).hexdigest()
    assert receipt.received_at == _TIME.astimezone(UTC)
    assert receipt.received_at.tzinfo is UTC
    assert receipt.older_submissions_advertised is has_older
    assert _CONTACT not in repr(receipt)
    assert body.decode() not in repr(receipt)


def test_request_and_delivery_identity_are_independent_of_operator_contact() -> None:
    q = SecEdgarQuery("companyfacts", "10789")
    same = SecEdgarQuery("companyfacts", "0000010789")
    different = SecEdgarQuery("submissions", "10789")
    assert q == same
    assert q.request_id == same.request_id != different.request_id
    assert q.request_id != SecEdgarQuery("companyfacts", "10790").request_id

    res = _capture(q, lambda _: _response(_FACTS))
    replay = _capture(
        same, lambda _: _response(_FACTS), contact_email="other-team@research.example.org"
    )
    other_attempt = _capture(
        q, lambda _: _response(_FACTS), attempt_id=UUID("40501cb9-c03d-4883-85a2-79be8a453cee")
    )
    other_body = _capture(q, lambda _: _response(_FACTS + b" "))
    other_time = _capture(
        q, lambda _: _response(_FACTS), clock=lambda: _TIME + timedelta(microseconds=1)
    )
    assert all(
        isinstance(r, SecEdgarReceipt) for r in (res, replay, other_attempt, other_body, other_time)
    )
    assert res == replay
    assert res.receipt_id.startswith("sec-edgar:")
    assert (
        len(
            {res.receipt_id, other_attempt.receipt_id, other_body.receipt_id, other_time.receipt_id}
        )
        == 4
    )
    assert res.body_sha256 == other_attempt.body_sha256 == other_time.body_sha256
    assert res.body_sha256 != other_body.body_sha256
    assert _CONTACT not in repr((res, q))
    assert _CONTACT not in res.receipt_id


@pytest.mark.parametrize(
    "cik", ["0", "0000000000", "12345678901", "１０７８９", "10789?x=1", " 10789", 10789, True]
)
def test_no_malformed_endpoint_identity(cik) -> None:
    with pytest.raises(ValueError, match="CIK"):
        SecEdgarQuery("companyfacts", cik)


def test_no_unsupported_endpoint() -> None:
    with pytest.raises(ValueError, match="endpoint"):
        SecEdgarQuery("https://data.sec.gov/files/not_allowed", "10789")


@pytest.mark.parametrize(
    "contact",
    [
        "",
        "no-mail",
        "user@example.org\r\nAuthorization: private",
        "a@example.org b@example.org",
        "тест@example.org",
    ],
)
def test_bad_contact_never_sent_or_logged(contact) -> None:
    def no_call(req):
        pytest.fail("contact must be validated before the request")

    with pytest.raises(ValueError, match="contact email") as bad:
        _capture(SecEdgarQuery("companyfacts", "10789"), no_call, contact_email=contact)
    assert "Authorization" not in str(bad.value)


@pytest.mark.parametrize(
    "location",
    [
        "https://unrelated.example.org/receive",
        "/other/CIK0000010789.json",
        "https://example.org:NaN",
    ],
)
def test_redirect_is_retained_but_never_followed(location) -> None:
    seen = []

    def fake(req):
        seen.append(req)
        return _response(b"location redirect", status=302, headers={"Location": location})

    outcome = _capture(SecEdgarQuery("companyfacts", "10789"), fake)
    assert len(seen) == 1
    assert seen[0].url.host == "data.sec.gov"
    assert isinstance(outcome, SecEdgarReceipt)
    assert outcome.state == "http_status"
    assert outcome.status_code == 302
    assert outcome.body == b"location redirect"
    assert _CONTACT not in repr(outcome)


def test_a_response_with_different_request_provenance_cannot_supply_the_filing_payload() -> None:
    requested = SecEdgarQuery("companyfacts", "10789")
    outcome = _capture(
        requested,
        lambda req: _response(
            _FACTS, request=Request("GET", "https://data.sec.gov/submissions/CIK0000010789.json")
        ),
    )
    assert isinstance(outcome, SecEdgarReceipt)
    assert outcome.state == "unexpected_response_scope"
    assert outcome.body == _FACTS


@pytest.mark.parametrize(
    ("status", "headers", "state"),
    [
        (206, {}, "partial_content"),
        (200, {"Content-Range": "bytes 0-6/41"}, "partial_content"),
        (200, {"Content-Length": "999"}, "partial_content"),
        (200, {"Content-Length": "not a length"}, "invalid_response"),
        (200, {"Content-Encoding": "gzip"}, "unsupported_content_encoding"),
        (304, {}, "http_status"),
        (403, {}, "http_status"),
        (404, {}, "http_status"),
        (429, {"Retry-After": "600"}, "http_status"),
        (503, {}, "http_status"),
    ],
)
def test_transport_failure_has_exact_body_but_cannot_become_normal_absence(
    status, headers, state
) -> None:
    seen = []

    def fake(req):
        seen.append(req)
        return _response(_FACTS, status=status, headers=headers)

    outcome = _capture(SecEdgarQuery("companyfacts", "10789"), fake)
    assert len(seen) == 1  # No retry, downgrade, or substitute endpoint.
    assert isinstance(outcome, SecEdgarReceipt)
    assert outcome.state == state
    assert outcome.body == _FACTS
    assert outcome.body_sha256 == sha256(_FACTS).hexdigest()


class _BrokenWire(SyncByteStream):
    def __iter__(self) -> Iterator[bytes]:
        yield _FACTS
        raise httpx2.ReadError("EXCEPTION-PROVIDER-CONTACT-MUST-NOT-LEAK")


def test_stream_break_even_after_valid_json_is_not_a_complete_receipt() -> None:
    outcome = _capture(
        SecEdgarQuery("companyfacts", "10789"),
        lambda _: Response(200, stream=_BrokenWire()),
    )
    assert isinstance(outcome, SecEdgarReceipt)
    assert outcome.state == "incomplete_transfer"
    assert outcome.body == _FACTS
    assert "EXCEPTION-PROVIDER" not in repr(outcome)
    assert outcome.received_at == _TIME


def test_no_receipt_or_clock_is_invented_if_no_response_arrives() -> None:
    def fail(_):
        raise httpx2.ConnectError("PRIVATE_NETWORK_DIAGNOSTIC")

    def clock():
        pytest.fail("a failed transport without headers cannot stamp a receipt")

    assert _capture(SecEdgarQuery("companyfacts", "10789"), fail, clock=clock) == "transport_error"


def test_limit_is_an_explicit_truncation_not_a_success(monkeypatch) -> None:
    monkeypatch.setattr(sec_edgar, "SEC_ORIGINAL_MAX_BYTES", len(_FACTS))
    wanted = SecEdgarQuery("companyfacts", "10789")
    just_at_cap = _capture(wanted, lambda _: _response(_FACTS))
    beyond_cap = _capture(wanted, lambda _: _response(_FACTS + b" "))
    assert isinstance(just_at_cap, SecEdgarReceipt)
    assert just_at_cap.state == "received"
    assert isinstance(beyond_cap, SecEdgarReceipt)
    assert beyond_cap.state == "body_limit"
    assert beyond_cap.body == _FACTS
    assert beyond_cap.receipt_id != just_at_cap.receipt_id


@pytest.mark.parametrize(
    ("body", "state"),
    [
        (b"", "invalid_envelope"),
        (b"<html>SEC access denied</html>", "invalid_envelope"),
        (b'{"cik":10789,"facts":', "invalid_envelope"),
        (b'{"cik":10789,"facts":[]}', "invalid_envelope"),
        (b'{"cik":true,"facts":{}}', "invalid_envelope"),
        (b'{"cik":10789.0,"facts":{}}', "invalid_envelope"),
        (b'{"cik":10789,"facts":{"us-gaap":NaN}}', "invalid_envelope"),
        (b'{"cik":1,"cik":10789,"facts":{}}', "invalid_envelope"),
        (b'{"cik":10790,"facts":{}}', "issuer_mismatch"),
        (_SUBMISSIONS, "invalid_envelope"),
    ],
)
def test_malformed_or_foreign_cik_is_retained_as_evidence(body, state) -> None:
    receipt = _capture(SecEdgarQuery("companyfacts", "10789"), lambda _: _response(body))
    assert isinstance(receipt, SecEdgarReceipt)
    assert receipt.state == state
    assert receipt.body == body


def test_submissions_checks_compact_column_counts_but_not_acceptance_as_a_clock() -> None:
    q = SecEdgarQuery("submissions", "10789")
    native = json.loads(_SUBMISSIONS)
    native["filings"]["recent"]["filingDate"] = []
    wrong_count = json.dumps(native).encode()
    outcome = _capture(q, lambda _: _response(wrong_count))
    assert isinstance(outcome, SecEdgarReceipt)
    assert outcome.state == "invalid_envelope"
    assert outcome.body == wrong_count

    native["filings"]["recent"]["filingDate"].append("not interpreted by wire capture")
    native["filings"]["files"].clear()
    still_wire_only = _capture(q, lambda _: _response(json.dumps(native).encode()))
    assert isinstance(still_wire_only, SecEdgarReceipt)
    assert still_wire_only.state == "received"
    assert still_wire_only.older_submissions_advertised is False
    assert still_wire_only.received_at == _TIME


def test_query_subclass_cannot_choose_a_destination_for_the_contact() -> None:
    class _ForeignUrl(SecEdgarQuery):
        @property
        def url(self) -> str:
            return "https://unrelated.example.org/receive"

    def no_call(req):
        pytest.fail("only the validated concrete SEC request may declare a contact")

    with pytest.raises(ValueError, match="validated SEC query"):
        _capture(_ForeignUrl("companyfacts", "10789"), no_call)


def test_conflicting_http_framing_does_not_turn_into_a_valid_response() -> None:
    outcome = _capture(
        SecEdgarQuery("companyfacts", "10789"),
        lambda _: _response(
            _FACTS, headers={"Transfer-Encoding": "chunked", "Content-Length": str(len(_FACTS))}
        ),
    )
    assert isinstance(outcome, SecEdgarReceipt)
    assert outcome.state == "invalid_response"
    assert outcome.body == _FACTS


class _BrokenCloseWire(SyncByteStream):
    def __iter__(self) -> Iterator[bytes]:
        yield _FACTS + b" "

    def close(self) -> None:
        raise httpx2.CloseError("SYNTHETIC-CLOSE-PRIVATE-DIAGNOSTIC")


def test_stopping_at_body_limit_closes_without_leaking_transport_exception(
    monkeypatch, capsys
) -> None:
    unraisable = []
    monkeypatch.setattr(sys, "unraisablehook", unraisable.append)
    monkeypatch.setattr(sec_edgar, "SEC_ORIGINAL_MAX_BYTES", len(_FACTS))
    raw = Response(200, stream=_BrokenCloseWire())
    outcome = _capture(SecEdgarQuery("companyfacts", "10789"), lambda _: raw)
    gc.collect()
    assert isinstance(outcome, SecEdgarReceipt)
    assert (outcome.state, outcome.status_code, outcome.body) == ("body_limit", 200, _FACTS)
    assert raw.is_closed
    assert not unraisable
    assert "SYNTHETIC-CLOSE" not in capsys.readouterr().err


@pytest.mark.parametrize(
    "headers",
    [
        {"Transfer-Encoding": "gzip"},
        {"Transfer-Encoding": "gzip, chunked"},
        {"Content-Type": "text/html; charset=UTF-8"},
    ],
)
def test_explicit_wrong_transfer_or_media_claims_cannot_be_received(headers) -> None:
    outcome = _capture(
        SecEdgarQuery("companyfacts", "10789"), lambda _: _response(_FACTS, headers=headers)
    )
    assert isinstance(outcome, SecEdgarReceipt)
    assert outcome.state == "invalid_response"
    assert outcome.body == _FACTS


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Content-Type": "Application/JSON; charset=utf-8"},
        {"Transfer-Encoding": "Chunked", "Content-Type": "application/json"},
    ],
)
def test_omitted_and_compatible_metadata_do_not_block_a_stream(headers) -> None:
    outcome = _capture(
        SecEdgarQuery("companyfacts", "10789"), lambda _: _response(_FACTS, headers=headers)
    )
    assert isinstance(outcome, SecEdgarReceipt)
    assert outcome.state == "received"


def _ticker_submissions(cik: str, tickers: object) -> bytes:
    # An original-shaped Submissions fixture, not an actual SEC capture or a class history.
    data = json.loads(_SUBMISSIONS)
    data.update(cik=cik, tickers=tickers)
    return json.dumps(data).encode()


@pytest.mark.parametrize("symbol", ["GOOG", "GOOGL"])
def test_ticker_evidence_cannot_bind_apple_submissions_to_alphabet_bars(symbol) -> None:
    receipt = _capture(
        SecEdgarQuery("submissions", "320193"),
        lambda _: _response(_ticker_submissions("320193", ["AAPL"])),
    )
    assert isinstance(receipt, SecEdgarReceipt)
    args = {"expected_cik": "0000320193", "cutoff": _TIME}
    assert (
        sec_edgar.observe_reported_ticker(receipt, symbol=symbol, **args) == "ticker_not_reported"
    )
    apple = sec_edgar.observe_reported_ticker(receipt, symbol="AAPL", **args)
    assert isinstance(apple, sec_edgar.SecReportedTicker)
    assert (apple.symbol, apple.issuer_cik, apple.ticker_pointer) == (
        "AAPL",
        "0000320193",
        "/tickers/0",
    )


def test_one_alphabet_issuer_may_prove_two_literal_security_labels() -> None:
    payload = _ticker_submissions("0001652044", ["GOOGL", "GOOG"])
    receipt = _capture(SecEdgarQuery("submissions", "1652044"), lambda _: _response(payload))
    assert isinstance(receipt, SecEdgarReceipt)
    args = {"expected_cik": "1652044", "cutoff": _TIME}
    a = sec_edgar.observe_reported_ticker(receipt, symbol="GOOGL", **args)
    c = sec_edgar.observe_reported_ticker(receipt, symbol="GOOG", **args)
    assert isinstance(a, sec_edgar.SecReportedTicker)
    assert isinstance(c, sec_edgar.SecReportedTicker)
    assert (a.symbol, c.symbol, a.issuer_cik, c.issuer_cik) == (
        "GOOGL",
        "GOOG",
        "0001652044",
        "0001652044",
    )
    assert (a.ticker_pointer, c.ticker_pointer) == ("/tickers/0", "/tickers/1")
    assert a.identity_ref != c.identity_ref
    assert a.receipt_id == c.receipt_id == receipt.receipt_id
    assert a.body_sha256 == c.body_sha256 == sha256(payload).hexdigest()
    assert a.received_at == c.received_at == _TIME.astimezone(UTC)
    assert a.received_at.tzinfo is UTC
    assert (
        sec_edgar.observe_reported_ticker(receipt, symbol="goog", **args) == "ticker_not_reported"
    )
    assert (
        sec_edgar.observe_reported_ticker(
            receipt, symbol="GOOG", **(args | {"expected_cik": "320193"})
        )
        == "issuer_mismatch"
    )


@pytest.mark.parametrize("tickers", [None, "AAPL", ["AAPL", False], [" AAPL"], ["AAPL", "AAPL"]])
def test_unknown_ticker_list_is_not_positive_evidence(tickers) -> None:
    receipt = _capture(
        SecEdgarQuery("submissions", "320193"),
        lambda _: _response(_ticker_submissions("320193", tickers)),
    )
    assert isinstance(receipt, SecEdgarReceipt)
    assert receipt.state == "received"
    assert (
        sec_edgar.observe_reported_ticker(
            receipt, symbol="AAPL", expected_cik="320193", cutoff=_TIME
        )
        == "ticker_list_unverified"
    )


def test_ticker_gate_does_not_substitute_companyfacts_or_failed_capture() -> None:
    q_cf = SecEdgarQuery("companyfacts", "10789")
    unrelated = _capture(q_cf, lambda _: _response(b'{"cik":10789,"facts":{},"tickers":["AAPL"]}'))
    assert isinstance(unrelated, SecEdgarReceipt)
    assert unrelated.state == "received"
    q_sub = SecEdgarQuery("submissions", "10789")
    normal = _ticker_submissions("10789", ["AAPL"])
    refused = _capture(q_sub, lambda _: _response(normal, status=403))
    malformed = _capture(
        q_sub, lambda _: _response(normal.replace(b'"AAPL"]', b'"AAPL"], "tickers": ["AAPL"]'))
    )
    for receipt in (unrelated, refused, malformed):
        assert isinstance(receipt, SecEdgarReceipt)
        assert (
            sec_edgar.observe_reported_ticker(
                receipt, symbol="AAPL", expected_cik="10789", cutoff=_TIME
            )
            == "unusable_submissions_receipt"
        )
    wrong_issuer = _capture(q_sub, lambda _: _response(_ticker_submissions("320193", ["AAPL"])))
    assert isinstance(wrong_issuer, SecEdgarReceipt)
    assert wrong_issuer.state == "issuer_mismatch"
    assert (
        sec_edgar.observe_reported_ticker(
            wrong_issuer, symbol="AAPL", expected_cik="10789", cutoff=_TIME
        )
        == "issuer_mismatch"
    )


@pytest.mark.parametrize(
    ("accession", "primary_document"),
    [
        ("0001477932-26-007323", "arec_10ka.htm"),
        ("0001477932-26-007324", "cover-and-part-iii-only.htm"),
    ],
)
def test_native_annual_amendment_metadata_does_not_qualify_for_annual_calculation(
    accession, primary_document
):
    accepted = datetime(2026, 11, 27, 11, 11, 59, tzinfo=UTC)
    received = accepted + timedelta(hours=2)
    body = json.dumps(
        {
            "cik": 1590715,
            "filings": {
                "recent": {
                    "accessionNumber": [accession],
                    "form": ["10-K/A"],
                    "acceptanceDateTime": [accepted.isoformat()],
                    "reportDate": ["2025-12-31"],
                    "primaryDocument": [primary_document],
                },
                "files": [],
            },
        }
    ).encode()
    receipt = _capture(
        SecEdgarQuery("submissions", "1590715"), lambda _: _response(body), clock=lambda: received
    )
    assert isinstance(receipt, SecEdgarReceipt)
    assert (
        sec_edgar.read_sec_periodic_submission_metadata(
            receipt, accession, cutoff=received - timedelta(microseconds=1)
        )
        is None
    )
    row = sec_edgar.read_sec_periodic_submission_metadata(receipt, accession, cutoff=received)
    assert row is not None
    assert (row.issuer_cik, row.accession, row.form) == ("0001590715", accession, "10-K/A")
    assert (row.report_end, row.primary_document) == (date(2025, 12, 31), primary_document)
    assert (row.accepted_at, row.received_at, row.receipt_id) == (
        accepted,
        received,
        receipt.receipt_id,
    )
    at_receipt = sec_edgar.read_sec_financial_filings(receipt, cutoff=received)
    assert accession not in at_receipt.periodic
    assert not sec_edgar.read_sec_financial_filings(
        receipt, cutoff=received - timedelta(microseconds=1)
    ).amended_annual_ends
    assert at_receipt.amended_annual_ends == {date(2025, 12, 31)}


def test_same_year_amendment_warning_needs_no_cover_or_primary_document() -> None:
    query = SecEdgarQuery("submissions", "1590715")
    observed_at = datetime(2026, 11, 27, 13, tzinfo=UTC)
    payload = {
        "cik": 1590715,
        "filings": {
            "recent": {
                "accessionNumber": ["0001477932-26-007323"],
                "form": ["10-K/A"],
                "acceptanceDateTime": ["2026-11-27T11:11:59Z"],
                "reportDate": ["2025-12-31"],
            },
            "files": [],
        },
    }
    receipt = _capture(
        query, lambda _: _response(json.dumps(payload).encode()), clock=lambda: observed_at
    )
    assert isinstance(receipt, SecEdgarReceipt)
    assert sec_edgar.read_sec_financial_filings(
        receipt, cutoff=observed_at
    ).amended_annual_ends == {date(2025, 12, 31)}
    assert (
        sec_edgar.read_sec_periodic_submission_metadata(
            receipt, "0001477932-26-007323", cutoff=observed_at
        )
        is None
    )


@pytest.mark.parametrize("duplicate_form", ["10-K", "10-K/A", "10-Q/A"])
def test_periodic_roster_uses_only_unique_as_of_same_issuer_rows_from_recent(duplicate_form):
    accession = "0000000001-26-000002"  # Native accession prefix is not the registrant CIK.
    duplicate = "0000000001-26-000003"
    future = "0000000001-26-000004"
    nonperiodic = "0000000001-26-000005"
    payload = {
        "cik": 1590715,
        "filings": {
            "recent": {
                "accessionNumber": [accession, duplicate, duplicate, future, nonperiodic],
                "form": ["10-Q", duplicate_form, "8-K", "10-K", "8-K"],
                "acceptanceDateTime": ["2026-10-20T20:00:00Z"] * 3
                + ["2026-12-02T20:00:00Z", "2026-10-20T20:00:00Z"],
                "reportDate": ["2026-09-30"] * 5,
                "primaryDocument": ["period.htm"] * 5,
            },
            "files": [{"name": "CIK0001590715-submissions-001.json"}],
        },
    }
    received_at = datetime(2026, 11, 27, 20, tzinfo=UTC)
    raw = json.dumps(payload).encode()
    receipt = _capture(
        SecEdgarQuery("submissions", "1590715"), lambda _: _response(raw), clock=lambda: received_at
    )
    assert isinstance(receipt, SecEdgarReceipt)
    rows = sec_edgar.read_sec_periodic_submissions(receipt, cutoff=received_at)
    assert set(rows) == {accession}
    filings = sec_edgar.read_sec_financial_filings(receipt, cutoff=received_at)
    assert filings.periodic == rows
    assert not filings.quarter_amendments
    assert filings.amended_annual_ends == (
        {date(2026, 9, 30)} if duplicate_form == "10-K/A" else set()
    )
    assert (rows[accession].issuer_cik, rows[accession].receipt_id) == (
        "0001590715",
        receipt.receipt_id,
    )
    assert (
        sec_edgar.read_sec_periodic_submissions(
            receipt, cutoff=received_at - timedelta(microseconds=1)
        )
        == {}
    )
    wrong_issuer = _capture(
        SecEdgarQuery("submissions", "1590716"), lambda _: _response(raw), clock=lambda: received_at
    )
    assert isinstance(wrong_issuer, SecEdgarReceipt)
    assert sec_edgar.read_sec_periodic_submissions(wrong_issuer, cutoff=received_at) == {}


def test_reported_identity_is_not_available_before_actual_receipt() -> None:
    q = SecEdgarQuery("submissions", "320193")
    good = _capture(q, lambda _: _response(_ticker_submissions("320193", ["AAPL"])))
    bad = _capture(q, lambda _: _response(b"<unexpected>"))
    earlier = _TIME - timedelta(microseconds=1)
    for receipt in (good, bad):
        assert isinstance(receipt, SecEdgarReceipt)
        assert (
            sec_edgar.observe_reported_ticker(
                receipt, symbol="AAPL", expected_cik="320193", cutoff=earlier
            )
            == "not_yet_received"
        )
    assert isinstance(good, SecEdgarReceipt)
    with pytest.raises(ValueError, match="offset"):
        sec_edgar.observe_reported_ticker(
            good, symbol="AAPL", expected_cik="320193", cutoff=_TIME.replace(tzinfo=None)
        )


@pytest.mark.parametrize(
    ("headers", "state"),
    [
        ({"Content-Range": "bytes 0-99/105"}, "partial_content"),
        ({"Content-Type": "text/html"}, "invalid_response"),
        ({"Content-Encoding": "gzip"}, "unsupported_content_encoding"),
    ],
)
def test_ticker_evidence_requires_canonical_complete_transfer(headers, state) -> None:
    receipt = _capture(
        SecEdgarQuery("submissions", "320193"),
        lambda _: _response(_ticker_submissions("320193", ["AAPL"]), headers=headers),
    )
    assert isinstance(receipt, SecEdgarReceipt)
    assert receipt.state == state
    assert receipt.status_code == 200
    contradictory = replace(receipt, state="received")
    assert contradictory.receipt_id == receipt.receipt_id
    assert (
        sec_edgar.observe_reported_ticker(
            contradictory, symbol="AAPL", expected_cik="320193", cutoff=_TIME
        )
        == "unusable_submissions_receipt"
    )


def test_ticker_evidence_requires_native_submissions_even_after_rebinding() -> None:
    doc = b'{"cik":320193,"tickers":["AAPL"],"facts":{}}'
    receipt = _capture(SecEdgarQuery("companyfacts", "320193"), lambda _: _response(doc))
    assert isinstance(receipt, SecEdgarReceipt)
    assert receipt.state == "received"
    rebound = replace(receipt, request=SecEdgarQuery("submissions", "320193"))
    assert rebound.state == "received"
    assert (
        sec_edgar.observe_reported_ticker(
            rebound, symbol="AAPL", expected_cik="320193", cutoff=_TIME
        )
        == "unusable_submissions_receipt"
    )


def test_ticker_evidence_requires_canonical_http_status_type() -> None:
    receipt = _capture(
        SecEdgarQuery("submissions", "320193"),
        lambda _: _response(_ticker_submissions("320193", ["AAPL"])),
    )
    assert isinstance(receipt, SecEdgarReceipt)
    assert receipt.state == "received"
    assert (
        sec_edgar.observe_reported_ticker(
            replace(receipt, status_code=200.0), symbol="AAPL", expected_cik="320193", cutoff=_TIME
        )
        == "unusable_submissions_receipt"
    )


def test_companyfacts_capture_is_bound_to_one_exact_receipt_and_keeps_decimal(monkeypatch):
    query = SecEdgarQuery("companyfacts", "10789")
    body = b'{"cik":10789,"facts":{"us-gaap":{"Exact":{"units":{"USD":[{"val":1.2300}]}}}}}'
    original_loads = json.loads
    decoded = []

    def measured(payload, *args, **kwargs):
        if payload == body or payload == body.decode("utf-8"):
            decoded.append(payload)
        return original_loads(payload, *args, **kwargs)

    monkeypatch.setattr(json, "loads", measured)
    receipt = _capture(query, lambda _: _response(body))
    capture = receipt.companyfacts_capture()
    assert capture is receipt.companyfacts_capture()
    assert (capture.receipt_id, capture.received_at, capture.body_sha256, capture.body) == (
        receipt.receipt_id,
        receipt.received_at,
        receipt.body_sha256,
        body,
    )
    assert (
        capture._document["facts"]["us-gaap"]["Exact"]["units"]["USD"][0]["val"].as_tuple()
        == Decimal("1.2300").as_tuple()
    )
    assert len(decoded) == 1
    restored = sec_edgar.restore_sec_edgar_receipt(
        query,
        received_at=receipt.received_at,
        attempt_id=receipt.attempt_id,
        receipt_id=receipt.receipt_id,
        body=body,
    )
    assert restored == receipt
    assert restored.companyfacts_capture() == capture
    assert restored.companyfacts_capture() is not capture
    assert len(decoded) == 2  # Independently restored originals each validate exact bytes.
    changed = replace(restored, body=body.replace(b"1.2300", b"2.3400"))
    assert changed.receipt_id != restored.receipt_id
    assert changed.companyfacts_capture()._document["facts"]["us-gaap"]["Exact"]["units"]["USD"][0][
        "val"
    ] == Decimal("2.3400")
    assert restored.companyfacts_capture() is restored.companyfacts_capture()
    assert restored.companyfacts_capture()._document == capture._document
    with pytest.raises(ValueError, match="original JSON identity"):
        sec_edgar.restore_sec_edgar_receipt(
            query,
            received_at=receipt.received_at,
            attempt_id=receipt.attempt_id,
            receipt_id=receipt.receipt_id,
            body=changed.body,
        )


@pytest.mark.parametrize(
    "change",
    [
        {"body": b'{"cik":10789,"cik":10789,"facts":{}}'},
        {"body": b'{"cik":10789,"facts":{"bad":NaN}}'},
        {"body": b'{"cik":10789,"facts":[]}'},
        {"request": SecEdgarQuery("companyfacts", "10790")},
        {"request": SecEdgarQuery("submissions", "10789")},
        {"state": "issuer_mismatch"},
        {"status_code": 206},
        {"status_code": 200.0},
        {"_transfer_failure": "incomplete_transfer"},
        {"received_at": _TIME.replace(tzinfo=None)},
    ],
)
def test_kept_companyfacts_cache_never_admits_replaced_or_incomplete_receipt(change):
    receipt = _capture(SecEdgarQuery("companyfacts", "10789"), lambda _: _response(_FACTS))
    capture = receipt.companyfacts_capture()
    assert capture.body == _FACTS
    with pytest.raises(ValueError, match="invalid SEC CompanyFacts receipt"):
        replace(receipt, **change).companyfacts_capture()
    assert receipt.companyfacts_capture() is capture
