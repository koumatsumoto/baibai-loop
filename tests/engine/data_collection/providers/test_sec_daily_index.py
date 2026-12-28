"""Daily SEC master-index receipts: replay the native pipe-delimited format, without network."""

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from uuid import UUID

import pytest
from httpx2 import ByteStream, MockTransport, Request, Response

from baibai_engine.data_collection.providers import sec_edgar
from baibai_engine.data_collection.providers.sec_daily_index import (
    SecDailyIndex,
    SecDailyIndexReceipt,
    capture_sec_daily_index,
    read_sec_daily_index,
    sec_daily_index_url,
)

_DAY = date(2026, 11, 27)
_TIME = datetime.fromisoformat("2026-11-27T23:02:01.123456-05:00")
_ATTEMPT = UUID(int=1206)
_CONTACT = "team@baibai.test"
_URL = "https://www.sec.gov/Archives/edgar/daily-index/2026/QTR4/master.20261127.idx"
_HEADER = (
    "Description:           Master Index of EDGAR Dissemination Feed\n"
    "Last Data Received:    November 27, 2026\n"
    "Comments:              webmaster@sec.gov\n"
    "Anonymous FTP:         ftp.sec.gov\n"
    "\n"
    "CIK|Company Name|Form Type|Date Filed|Filename\n"
    "--------------------------------------------------------------------------------\n"
)
_QUARTER = "320193|Issuer A|10-Q|2026-11-27|edgar/data/320193/0000000042-26-000001.txt"
_ANNUAL = "1000|Issuer B|10-K|20261126|edgar/data/1000/0001000000-26-000005.txt"
_AMENDED = "3021|Issuer C|10-Q/A|2026-11-27|edgar/data/3021/0000003021-26-000003.txt"
_EVENT = "21010|Late Event|8-K|2026-11-27|edgar/data/21010/0000021010-26-000007.txt"
_ANNUAL_AMENDMENT = (
    "1590715|American Resources Corp|10-K/A|2026-11-27|edgar/data/1590715/0001477932-26-007323.txt"
)


def _body(*rows):
    return (_HEADER + "".join(f"{row}\n" for row in rows)).encode()


def _capture(
    body, *, status=200, headers=None, at=_TIME, attempt=_ATTEMPT, request=None, seen=None
):
    def get(native_request):
        if seen is not None:
            seen.append(native_request)
        return Response(
            status,
            request=native_request if request is None else request,
            stream=ByteStream(body),
            headers=(
                {"Content-Type": "text/plain; charset=UTF-8", "Content-Length": str(len(body))}
                if headers is None
                else headers
            ),
        )

    result = capture_sec_daily_index(
        _DAY,
        transport=MockTransport(get),
        contact_email=_CONTACT,
        attempt_id=attempt,
        clock=lambda: at,
    )
    assert isinstance(result, SecDailyIndexReceipt)
    return result


def test_literal_sec_url_uses_the_correct_quarter_and_never_accepts_a_time():
    assert sec_daily_index_url(_DAY) == _URL
    assert sec_daily_index_url(date(2027, 1, 4)).endswith("/2027/QTR1/master.20270104.idx")
    assert sec_daily_index_url(date(2026, 4, 1)).endswith("/2026/QTR2/master.20260401.idx")
    assert sec_daily_index_url(date(2026, 7, 1)).endswith("/2026/QTR3/master.20260701.idx")
    with pytest.raises(ValueError, match="explicit calendar date"):
        sec_daily_index_url(_TIME)


def test_complete_original_receipt_keeps_the_dated_keys_and_actual_receipt_clock():
    data = _body(
        _QUARTER, _EVENT, _ANNUAL, _QUARTER, _AMENDED, _ANNUAL_AMENDMENT, _ANNUAL_AMENDMENT
    )
    seen = []
    receipt = _capture(data, seen=seen)
    assert len(seen) == 1
    (request,) = seen
    assert (request.method, str(request.url)) == ("GET", _URL)
    assert request.headers["Accept"] == "text/plain"
    assert request.headers["Accept-Encoding"] == "identity"
    assert request.headers["User-Agent"] == f"Baibai Loop {_CONTACT}"
    assert "Authorization" not in request.headers
    assert receipt.status_code == 200
    assert receipt.body == data
    assert receipt.body_sha256 == sha256(data).hexdigest()
    assert dict(receipt.headers)["content-length"] == str(len(data))
    observed = read_sec_daily_index(receipt, cutoff=_TIME)
    assert isinstance(observed, SecDailyIndex)
    assert observed.day == _DAY
    assert observed.received_at.tzinfo is UTC
    assert observed.received_at == _TIME
    assert observed.received_at.date() != observed.day
    assert (observed.receipt_id, observed.body_sha256) == (receipt.receipt_id, receipt.body_sha256)
    assert observed.keys == (
        ("0000001000", "0001000000-26-000005"),
        ("0000003021", "0000003021-26-000003"),
        ("0000320193", "0000000042-26-000001"),
        ("0001590715", "0001477932-26-007323"),
    )
    assert [row.form for row in observed.filings] == ["10-K", "10-Q/A", "10-Q", "10-K/A"]
    assert observed.filings[0].date_filed == date(2026, 11, 26)
    assert observed.filings[-1].original_path == _ANNUAL_AMENDMENT.split("|")[-1]


def test_public_daily_master_reads_hpq_with_spaced_file_name_column():
    # The December 4 EDGAR master index, reduced to its native header and one filing.
    body = (
        b"Last Data Received:    Dec 4, 2026\n"
        b"CIK|Company Name|Form Type|Date Filed|File Name\n"
        b"----------------\n"
        b"47217|HP INC|10-K|20261204|edgar/data/47217/0000047217-26-000057.txt\n"
    )
    day = date(2026, 12, 4)
    seen = datetime(2026, 12, 5, 5, tzinfo=UTC)
    receipt = SecDailyIndexReceipt(day, _ATTEMPT, seen, 200, body, None)
    observed = read_sec_daily_index(receipt, cutoff=seen)
    assert isinstance(observed, SecDailyIndex)
    assert observed.keys == (("0000047217", "0000047217-26-000057"),)


def test_same_bytes_still_have_distinct_receipt_identity_and_future_does_not_supply_an_index():
    receipt = _capture(_body(_QUARTER))
    other_attempt = _capture(receipt.body, attempt=UUID(int=1207))
    later = _capture(receipt.body, at=_TIME + timedelta(seconds=1))
    assert receipt.body_sha256 == other_attempt.body_sha256 == later.body_sha256
    assert len({receipt.receipt_id, other_attempt.receipt_id, later.receipt_id}) == 3
    assert read_sec_daily_index(later, cutoff=_TIME) == "not_yet_received"


def test_verified_index_with_no_supported_periodic_rows_is_not_an_unavailable_day():
    empty = read_sec_daily_index(_capture(_body(_EVENT)), cutoff=_TIME)
    assert isinstance(empty, SecDailyIndex)
    assert empty.keys == ()
    assert read_sec_daily_index(_capture(_body(), status=404), cutoff=_TIME) == "unusable_receipt"


@pytest.mark.parametrize(
    "damaged",
    [
        _body(_QUARTER).replace(b"November 27, 2026", b"November 26, 2026"),
        _body(_QUARTER).replace(b"Last Data Received:", b"Unconfirmed date:"),
        _body(_QUARTER).replace(b"--------", b"++++++++"),
        _body(_QUARTER).replace(b"Filename", b"File Path"),
        _body(_QUARTER.replace("edgar/data/320193/", "edgar/data/42/")),
        _body(_QUARTER.replace("edgar/data/320193/", "https://not-sec.test/")),
        _body(_QUARTER.replace("2026-11-27", "2026-11-28")),
        _body(_QUARTER.replace("2026-11-27", "2026-W48-5")),
        _body(_QUARTER, _QUARTER.replace("|10-Q|", "|10-K|")),
        _body(_QUARTER, "incomplete line"),
    ],
)
def test_wrong_day_or_conflicting_native_identity_does_not_advance_intake(damaged):
    assert read_sec_daily_index(_capture(damaged), cutoff=_TIME) == "invalid_index"


@pytest.mark.parametrize(
    ("response", "reason"),
    [
        ({"status": 206}, "partial_content"),
        ({"status": 302}, "http_status"),
        ({"headers": {"Content-Range": "bytes 0-5/6"}}, "partial_content"),
        ({"headers": {"Content-Length": "1"}}, "partial_content"),
        ({"headers": {"Content-Encoding": "gzip"}}, "unsupported_content_encoding"),
        ({"headers": {"Content-Type": "text/html"}}, "invalid_response"),
        (
            {"request": Request("GET", _URL.replace("20261127", "20261126"))},
            "unexpected_response_scope",
        ),
    ],
)
def test_sec_wire_never_admits_partial_encoded_html_or_other_scope(response, reason):
    receipt = _capture(_body(_QUARTER), **response)
    assert receipt.transfer_failure == reason
    assert read_sec_daily_index(receipt, cutoff=_TIME) == "unusable_receipt"


def test_declared_source_may_be_octet_stream_and_old_company_names_may_be_latin1():
    data = _body(_QUARTER).decode().replace("Issuer A", "Société").encode("latin-1")
    receipt = _capture(data, headers={"Content-Type": "application/octet-stream"})
    observed = read_sec_daily_index(receipt, cutoff=_TIME)
    assert isinstance(observed, SecDailyIndex)
    assert observed.keys == (("0000320193", "0000000042-26-000001"),)


def test_unbounded_or_unreceived_bytes_are_not_a_complete_empty_index(monkeypatch):
    monkeypatch.setattr(sec_edgar, "SEC_ORIGINAL_MAX_BYTES", 24)
    receipt = _capture(_body(_QUARTER))
    assert receipt.transfer_failure == "body_limit"
    assert read_sec_daily_index(receipt, cutoff=_TIME) == "unusable_receipt"
    assert (
        read_sec_daily_index(
            replace(receipt, received_at=_TIME + timedelta(microseconds=1)), cutoff=_TIME
        )
        == "not_yet_received"
    )
