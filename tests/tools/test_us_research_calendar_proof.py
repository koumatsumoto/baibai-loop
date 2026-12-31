"""A current Paper calendar is a complete private receipt, independent of SIP prices."""

import json
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from stat import S_IMODE

import pytest
from httpx2 import ByteStream, MockTransport, Response
from tools.experiments import us_research_report as cli

from baibai_engine.data_collection.providers.alpaca_calendar import CALENDAR_URL
from baibai_engine.data_collection.receipts.fixed_us import (
    calendar_proof_from_bytes,
    read_fixed_receipt_clock,
    read_transfer_time,
)

# Sunday in New York; Monday in UTC.
NOW = datetime(2026, 12, 7, 4, 59, tzinfo=UTC)
BODY = b'[ {"date":"2026-12-04","open":"09:30","close":"16:00"} ]'


def _setup(monkeypatch, *, status=200):
    for name in ("APCA_API_KEY_ID", "APCA_API_SECRET_KEY"):
        monkeypatch.setenv(name, f"test-{name}")
    requests = []

    def handle(request):
        requests.append(request)
        assert request.method == "GET"
        assert str(request.url) == (
            f"{CALENDAR_URL}?start=2026-11-29&end=2026-12-06&date_type=TRADING"
        )
        assert request.headers["APCA-API-KEY-ID"] == "test-APCA_API_KEY_ID"
        assert request.headers["APCA-API-SECRET-KEY"] == "test-APCA_API_SECRET_KEY"
        return Response(status, stream=ByteStream(BODY), request=request)

    monkeypatch.setattr(cli, "HTTPTransport", lambda **_: MockTransport(handle))
    return requests


@pytest.mark.parametrize("status", [200, 403])
def test_only_paper_calendar_is_requested_and_only_success_creates_output(
    tmp_path, monkeypatch, capsys, status
):
    requests = _setup(monkeypatch, status=status)
    path = tmp_path / "calendar.json"
    args = ["calendar-proof", "--output", str(path)]
    result = cli.main(args, now=NOW)
    assert len(requests) == 1
    assert capsys.readouterr() == ("", "" if status == 200 else "FAIL US calendar proof\n")
    if status != 200:
        assert result == 2
        assert not path.exists()
        return
    original = path.read_bytes()
    receipt = json.loads(original)
    assert result == 0
    assert S_IMODE(path.stat().st_mode) == 0o600
    assert b"test-APCA" not in original
    assert (
        original
        == (json.dumps(receipt, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode()
    )
    assert receipt["body"].encode() == BODY
    assert receipt["sha256"] == sha256(BODY).hexdigest()
    verified = calendar_proof_from_bytes(original)
    assert verified.received_at == NOW
    assert verified.is_open(date(2026, 12, 6)) is False
    assert cli.main(args, now=NOW) == 2
    assert path.read_bytes() == original
    assert len(requests) == 1


def test_calendar_that_rolled_over_at_receipt_is_not_saved(tmp_path, monkeypatch):
    requests = _setup(monkeypatch)
    path = tmp_path / "calendar.json"
    now = iter((NOW, NOW + timedelta(minutes=1), NOW + timedelta(minutes=1)))
    with pytest.raises(ValueError, match="no current verified"):
        cli._capture_calendar(path, lambda: next(now))
    assert len(requests) == 1
    assert not path.exists()


def test_fixed_calendar_owner_rejects_ambiguous_or_changed_original(tmp_path, monkeypatch, capsys):
    _setup(monkeypatch)
    path = tmp_path / "calendar.json"
    assert cli.main(["calendar-proof", "--output", str(path)], now=NOW) == 0
    original = path.read_bytes()
    assert calendar_proof_from_bytes(original).received_at == NOW
    duplicate = original.replace(b'"complete": true', b'"complete": false, "complete": true')
    corrupt = original.replace(b"09:30", b"10:30")
    assert duplicate != original
    assert corrupt != original
    with pytest.raises(ValueError, match="ambiguous JSON object"):
        calendar_proof_from_bytes(duplicate)
    with pytest.raises(ValueError, match="receipt body differs"):
        calendar_proof_from_bytes(corrupt)
    assert capsys.readouterr() == ("", "")


def test_fixed_clock_precision_contracts_stay_distinct():
    same = "2026-12-07T04:59:00.0000000Z"
    assert read_fixed_receipt_clock(same) == NOW
    with pytest.raises(ValueError, match="exact transfer time"):
        read_transfer_time(same)
    with pytest.raises(ValueError, match="exact microsecond precision"):
        read_fixed_receipt_clock("2026-12-07T04:59:00.0000001Z")
    assert read_transfer_time("2026-12-07T04:59:00Z") == NOW
