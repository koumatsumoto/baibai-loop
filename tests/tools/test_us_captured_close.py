"""The fixed price reader emits only the exact raw SIP observation available at cutoff."""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from decimal import Decimal
from hashlib import sha256

import pytest
from tests.helpers.us_research_admission import write_calendar_capture
from tools.experiments import us_research_report
from tools.experiments.us_research_report import main

from baibai_engine.data_collection.providers.alpaca import DailyBarsQuery

DAY = "2025-11-28"  # 13:00 ET shortened Friday.
PREVIOUS = "2025-11-26"
RECEIVED = "2025-11-28T18:34:00Z"
_SHORT = date.fromisoformat(DAY)
_NEXT = _SHORT + timedelta(days=3)
_CUTOFF = datetime.fromisoformat("2025-11-29T14:00:00Z")
_NOW = datetime.fromisoformat("2025-11-29T15:10:00Z")


def _input(tmp_path, ticker, *, fault=None, price="120.0100"):
    observed_symbol = "GOOG" if fault == "wrong-class" else ticker
    observation_day = PREVIOUS if fault == "wrong-day" else DAY
    observed_at = (
        "2025-11-28T17:59:59Z"
        if fault == "before-close"
        else "2025-11-29T14:00:00.000001Z"
        if fault == "after-cutoff"
        else RECEIVED
    )
    query = DailyBarsQuery(
        tuple(sorted({"GOOG", ticker})),
        datetime.fromisoformat(PREVIOUS).date(),
        datetime.fromisoformat(DAY).date(),
        "-" if fault != "alias" else datetime.fromisoformat(DAY).date(),
        "split" if fault == "split" else "raw",
        feed="iex" if fault == "iex" else "sip",
    )
    cursor = '"next"' if fault == "missing-page" else "null"
    low = min(Decimal("110"), Decimal(price))
    high = max(Decimal("127"), Decimal(price))
    body = (
        f'{{"bars":{{"{observed_symbol}":[{{"t":"{observation_day}T05:00:00Z",'
        f'"o":115,"h":{high},"l":{low},"c":{price},"v":120002}}]}},"next_page_token":'
        f"{cursor}" + "}"
    ).encode()
    if fault == "zero-volume":
        body = body.replace(b'"v":120002', b'"v":0')
    body_path = tmp_path / "bars.json"
    body_path.write_bytes(body)
    url = (
        "https://data.alpaca.markets/v2/stocks/GOOGL/trades/latest?feed=sip"
        if fault == "latest"
        else query.url()
    )
    digest = sha256(body).hexdigest()
    manifest = tmp_path / "capture.json"
    manifest.write_text(
        json.dumps(
            {
                "request_id": "synthetic-sip-daily",
                "start": PREVIOUS,
                "end": DAY,
                "symbols": list(query.symbols),
                "pages": [
                    {
                        "file": body_path.name,
                        "sha256": "1" * 64 if fault == "sha" else digest,
                        "status": 200,
                        "received_at": observed_at,
                        "request_url": url,
                        "response_url": url,
                        "complete": fault != "incomplete",
                        "redirected": False,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    return manifest, body_path


def _calendar(path, *, end=_NEXT, received_at=_CUTOFF, close="13:00"):
    return write_calendar_capture(
        path,
        start=_SHORT,
        end=end,
        sessions={
            _SHORT: close,
            **({_NEXT: "16:00"} if end >= _NEXT else {}),
        },
        received_at=received_at,
    )


def _args(manifest, calendar, ticker):
    return [
        "captured-close",
        "--capture",
        str(manifest),
        "--calendar-proof",
        str(calendar),
        "--session",
        DAY,
        "--venue",
        "XNYS" if ticker == "BRK.B" else "XNAS",
        "--ticker",
        ticker,
        "--cutoff",
        _CUTOFF.isoformat(),
    ]


@pytest.mark.parametrize(
    ("ticker", "native_price"),
    [
        ("GOOGL", "120.0100"),
        ("BRK.B", "120.0100"),
        ("GOOGL", "1.2E+2"),
        ("GOOGL", "1E-12"),
    ],
)
def test_captured_close_emits_exact_price_and_original_pointer(
    ticker, native_price, tmp_path, capsys
):
    manifest, body_path = _input(tmp_path, ticker, price=native_price)
    calendar = _calendar(tmp_path / "calendar.json")
    before = {p: p.read_bytes() for p in (manifest, body_path, calendar)}
    assert main(_args(manifest, calendar, ticker), now=_NOW) == 0
    output = capsys.readouterr()
    assert output.err == ""
    assert json.loads(output.out) == {
        "origin": "alpaca_sip_daily_close",
        "basis": "vendor_daily_aggregate_unadjusted",
        "symbol": ticker,
        "session_et": DAY,
        "price_usd": native_price,
        "observed_at": RECEIVED,
        "native_response_sha256": sha256(before[body_path]).hexdigest(),
        "source_json_pointer": f"/bars/{ticker}/0",
    }
    assert {p: p.read_bytes() for p in before} == before


@pytest.mark.parametrize(
    "fault",
    [
        "iex",
        "split",
        "alias",
        "wrong-class",
        "wrong-day",
        "before-close",
        "after-cutoff",
        "latest",
        "missing-page",
        "incomplete",
        "sha",
        "zero-volume",
        "price-digits",
    ],
)
def test_nonmatching_capture_cannot_supply_a_price(tmp_path, capsys, fault):
    price = "12345.678901234567" if fault == "price-digits" else "120.0100"
    manifest, body = _input(tmp_path, "GOOGL", fault=fault, price=price)
    calendar = _calendar(tmp_path / "calendar.json")
    before = {p: p.read_bytes() for p in (manifest, body, calendar)}
    assert main(_args(manifest, calendar, "GOOGL"), now=_NOW) == 2
    assert capsys.readouterr() == ("", "FAIL US captured daily close\n")
    assert {p: p.read_bytes() for p in before} == before


@pytest.mark.parametrize(
    "fault",
    [
        "bad_cal_digest",
        "late_calendar",
        "rounded_late_calendar",
        "wrong_calendar_url",
        "missing_calendar_end",
        "normal_close_not_short",
        "future_cutoff",
        "newer_completed",
    ],
)
def test_captured_close_never_uses_a_stale_or_unconfirmed_calendar(tmp_path, capsys, fault):
    manifest, _ = _input(tmp_path, "BRK.B")
    calendar = _calendar(tmp_path / "calendar.json")
    now = _NOW
    if fault in {"late_calendar", "rounded_late_calendar", "wrong_calendar_url", "bad_cal_digest"}:
        packet = json.loads(calendar.read_text())
        if fault == "late_calendar":
            packet["received_at"] = (_CUTOFF + timedelta(seconds=1)).isoformat()
        elif fault == "rounded_late_calendar":
            packet["received_at"] = "2025-11-29T14:00:00.000000001Z"
        elif fault == "wrong_calendar_url":
            packet["response_url"] += "&ambiguous=1"
        else:
            packet["sha256"] = "9" * 64
        calendar.write_text(json.dumps(packet), encoding="utf-8")
    elif fault == "missing_calendar_end":
        _calendar(calendar, end=_SHORT)
    elif fault == "normal_close_not_short":
        _calendar(calendar, close="16:00")
    elif fault == "future_cutoff":
        now = _CUTOFF - timedelta(microseconds=1)
    elif fault == "newer_completed":
        now = datetime.fromisoformat("2025-12-01T22:00:00Z")
    assert main(_args(manifest, calendar, "BRK.B"), now=now) == 2
    assert capsys.readouterr() == ("", "FAIL US captured daily close\n")


def test_next_open_session_does_not_supersede_latest_close_and_later_calendar_is_separate(
    tmp_path, capsys, monkeypatch
):
    manifest, _ = _input(tmp_path, "BRK.B")
    # The earlier receipt covered the cutoff Saturday, not Monday's check.
    original = _calendar(tmp_path / "calendar.json", end=_SHORT + timedelta(days=1))
    now = datetime.fromisoformat("2025-12-01T15:00:00Z")
    args = _args(manifest, original, "BRK.B")
    assert main(args, now=now) == 2
    assert capsys.readouterr() == ("", "FAIL US captured daily close\n")
    checked = _calendar(tmp_path / "checked.json", received_at=now)
    assert main([*args, "--checked-calendar-proof", str(checked)], now=now) == 0
    assert json.loads(capsys.readouterr().out)["session_et"] == DAY
    # A later receipt cannot replace the calendar that was available at cutoff.
    assert main(_args(manifest, checked, "BRK.B"), now=now) == 2
    assert capsys.readouterr() == ("", "FAIL US captured daily close\n")
    # This check begins before Monday's close, but the fixed capture read
    # completes after it. The previously latest close is no longer current.
    check_clock = now
    after_close = datetime.fromisoformat("2025-12-01T22:00:00Z")
    original_read = us_research_report._daily_close_proof

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return check_clock.astimezone(tz)

    def read_and_cross_close(*args, **kwargs):
        nonlocal check_clock
        proof = original_read(*args, **kwargs)
        check_clock = after_close
        return proof

    monkeypatch.setattr(us_research_report, "datetime", Clock)
    monkeypatch.setattr(us_research_report, "_daily_close_proof", read_and_cross_close)
    assert main([*args, "--checked-calendar-proof", str(checked)]) == 2
    assert capsys.readouterr() == ("", "FAIL US captured daily close\n")
