"""Use the SEC's documented JSON archive directory (not an exchange calendar)."""

import json
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from uuid import UUID

import pytest
from httpx2 import ByteStream, MockTransport, Request, Response

from baibai_engine.data_collection.providers.sec_daily_directory import (
    SecDailyDirectory,
    SecIndexQuarter,
    capture_sec_daily_directory,
    read_sec_daily_directory,
)

_QUARTER = SecIndexQuarter(2026, 4)
# This is still November 27 in New York.
_RECEIVED = datetime(2026, 11, 28, 0, 30, tzinfo=UTC)


def _directory(names, *, path=_QUARTER.path):
    return {
        "directory": {
            "name": path,
            "item": [{"name": name, "last-modified": "2026-12-31 23:59:59"} for name in names],
        }
    }


def _receipt(body, *, status=200, seen=_RECEIVED, declared_request=None, extra_headers=None):
    def request(native):
        assert (native.method, str(native.url)) == ("GET", _QUARTER.directory_url)
        assert native.headers["user-agent"] == "Baibai Loop team@baibai.test"
        assert native.headers["accept"] == "application/json"
        assert "authorization" not in native.headers
        headers = {"content-type": "application/json", "content-length": str(len(body))}
        return Response(
            status,
            request=native if declared_request is None else declared_request,
            stream=ByteStream(body),
            headers=headers | (extra_headers or {}),
        )

    receipt = capture_sec_daily_directory(
        _QUARTER,
        transport=MockTransport(request),
        contact_email="team@baibai.test",
        attempt_id=UUID(int=1),
        clock=lambda: seen,
    )
    assert not isinstance(receipt, str)
    return receipt


def test_only_canonical_master_members_are_observed_and_own_receipt_is_preserved():
    body = json.dumps(
        _directory(
            [
                "master.20261125.idx",
                "form.20261126.idx",
                "company.20261126.idx",
                "master.20261127.idx",
                "master.20261125.idx",
                "../master.20261126.idx",
                "master.20261128.idx",
            ]
        )
    ).encode()
    receipt = _receipt(body)
    directory = read_sec_daily_directory(receipt, cutoff=_RECEIVED + timedelta(days=2))
    assert isinstance(directory, SecDailyDirectory)
    assert directory.days == (date(2026, 11, 25), date(2026, 11, 27))
    assert directory.received_at == _RECEIVED
    assert directory.body_sha256 == sha256(body).hexdigest()
    assert directory.receipt_id == receipt.receipt_id


@pytest.mark.parametrize("path", ["daily-index/2026/QTR4/", "daily-index/2026/QTR4"])
def test_public_edgar_relative_catalog_reads_only_the_requested_quarter(path):
    # Shape of the official quarterly index.json, with just two members retained.
    body = json.dumps(
        {
            "directory": {
                "name": path,
                "parent-dir": "../",
                "item": [
                    {"name": "company.20261001.idx", "type": "file"},
                    {"name": "master.20261001.idx", "type": "file"},
                ],
            }
        }
    ).encode()
    result = read_sec_daily_directory(_receipt(body), cutoff=_RECEIVED)
    assert isinstance(result, SecDailyDirectory)
    assert result.days == (date(2026, 10, 1),)


@pytest.mark.parametrize(
    "body",
    [
        b'{"directory":{"name":"wrong","item":[]}}',
        json.dumps(_directory([], path="daily-index/2026/QTR3/")).encode(),
        json.dumps(_directory([], path="other/daily-index/2026/QTR4/")).encode(),
        b'{"directory":{"name":"/Archives/edgar/daily-index/2026/QTR4","item":{"oops":1}}}',
        b'{"directory":{"name":"/Archives/edgar/daily-index/2026/QTR4","item":[],"item":[]}}',
        json.dumps(_directory(["master.20261131.idx"])).encode(),
        json.dumps(_directory(["master.20260930.idx"])).encode(),
        json.dumps(_directory([None])).encode(),
    ],
)
def test_wrong_scope_or_invalid_catalog_never_claims_an_empty_quarter(body):
    assert read_sec_daily_directory(_receipt(body), cutoff=_RECEIVED) == "invalid_directory"


@pytest.mark.parametrize("status", [302, 403, 404, 429])
def test_http_failure_is_unavailable_not_an_empty_catalog(status):
    body = json.dumps(_directory([])).encode()
    receipt = _receipt(body, status=status)
    assert read_sec_daily_directory(receipt, cutoff=_RECEIVED) == "unusable_receipt"


def test_redirect_different_response_incomplete_body_and_future_receipt_are_not_admitted():
    body = json.dumps(_directory(["master.20261125.idx"])).encode()
    wrong = _receipt(body, declared_request=Request("GET", "https://www.sec.gov/"))
    partial = _receipt(body, extra_headers={"content-length": str(len(body) + 1)})
    assert read_sec_daily_directory(wrong, cutoff=_RECEIVED) == "unusable_receipt"
    assert read_sec_daily_directory(partial, cutoff=_RECEIVED) == "unusable_receipt"
    assert (
        read_sec_daily_directory(_receipt(body), cutoff=_RECEIVED - timedelta(microseconds=1))
        == "not_yet_received"
    )


def test_a_verified_empty_catalog_contains_no_observed_dates_not_zero_filings():
    receipt = _receipt(json.dumps(_directory(["README"])).encode())
    assert read_sec_daily_directory(receipt, cutoff=_RECEIVED).days == ()
