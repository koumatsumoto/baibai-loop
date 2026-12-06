"""Real authoring CLI: current eligibility, no retrospective rewrite of saved reports."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from zoneinfo import ZoneInfo

import pytest
from tests.helpers.us_research_admission import (
    calendar_flags,
    write_calendar_capture,
)
from tests.tools.test_us_research_report_daily_close import DAY, _input
from tools.experiments.us_research_report import main

from baibai_engine.investment_judgment.us_proposal import (
    ReportDraft,
    ReviewedReport,
    draft_digest,
)

_SHORT = date.fromisoformat(DAY)
_NEXT = _SHORT + timedelta(days=3)
_CUTOFF = datetime.fromisoformat("2025-11-29T14:00:00Z")
_NOW = datetime.fromisoformat("2025-11-29T15:10:00Z")


def _write(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return str(path)


def _inputs(tmp_path, ticker="BRK.B"):
    draft, capture, _ = _input(tmp_path, ticker)
    path = _write(tmp_path / "source.json", draft)
    calendar = write_calendar_capture(
        tmp_path / "calendar.json",
        start=_SHORT,
        end=_NEXT,
        sessions={_SHORT: "13:00", _NEXT: "16:00"},
        received_at=_CUTOFF,
    )
    return draft, path, calendar, ["--daily-close-proof", capture]


@pytest.mark.parametrize("command", ["draft-digest", "save", "proposal-digest", "proposal-save"])
def test_authoring_requires_calendar_without_a_roster(command, capsys):
    with pytest.raises(SystemExit) as result:
        main([command, "--help"])
    assert result.value.code == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    help_text = " ".join(captured.out.split())
    assert "--current-listing-master" not in help_text
    assert "--calendar-proof RECEIPT required:" in help_text


def test_shortened_friday_remains_eligible_at_confirmed_weekend_and_saved_read_skips_pins(
    tmp_path, capsys
):
    draft, source, calendar, price = _inputs(tmp_path)
    original_digest = draft_digest(ReportDraft.model_validate(draft))
    flags = calendar_flags(calendar)
    assert main(["draft-digest", source, *price, *flags], now=_NOW) == 0
    binding = json.loads(capsys.readouterr().out)
    assert binding["draft_sha256"] == original_digest
    review = _write(
        tmp_path / "review.json",
        {
            **binding,
            "reviewer_identity": "independent synthetic reviewer",
            "reviewed_at": _NOW.isoformat(),
            "conclusion": "pass",
            "notes": "Evidence fixture.",
        },
    )
    saved = tmp_path / "saved.json"
    args = ["save", source, review, "--output", str(saved), *price, *flags]
    assert main(args, now=_NOW) == 0
    value = ReviewedReport.model_validate_json(saved.read_bytes())
    assert value.draft.expected_session_et == _SHORT
    assert draft_digest(value.draft) == binding["draft_sha256"]
    pin_paths = [calendar, tmp_path / "bars.json"]
    for p in pin_paths:
        p.unlink()
    assert main(["render", str(saved)]) == 0
    rendered = capsys.readouterr().out
    assert sha256(rendered.encode()).hexdigest() == value.rendered_sha256
    assert draft["ticker"] in rendered


def test_new_report_cannot_be_saved_before_the_independent_review(tmp_path, capsys):
    _, source, calendar, price = _inputs(tmp_path)
    flags = calendar_flags(calendar)
    assert main(["draft-digest", source, *price, *flags], now=_NOW) == 0
    payload = {
        **json.loads(capsys.readouterr().out),
        "reviewer_identity": "independent synthetic reviewer",
        "conclusion": "pass",
        "notes": "Evidence fixture.",
    }
    review_path = tmp_path / "review.json"
    saved = tmp_path / "reviewed.json"
    args = ["save", source, str(review_path), "--output", str(saved), *price, *flags]
    tokyo = ZoneInfo("Asia/Tokyo")
    pending_stamp = (_NOW + timedelta(microseconds=1)).astimezone(tokyo)
    _write(review_path, {**payload, "reviewed_at": pending_stamp.isoformat()})
    assert main(args, now=_NOW) == 2
    assert capsys.readouterr().err == "FAIL review/save\n"
    assert not saved.exists()

    completed_stamp = _NOW.astimezone(tokyo)
    _write(review_path, {**payload, "reviewed_at": completed_stamp.isoformat()})
    assert main(args, now=_NOW) == 0
    value = ReviewedReport.model_validate_json(saved.read_bytes())
    assert value.review.reviewed_at.isoformat() == completed_stamp.isoformat()


@pytest.mark.parametrize(
    "fault",
    [
        "no_calendar",
        "bad_cal_digest",
        "late_calendar",
        "rounded_late_calendar",
        "wrong_calendar_url",
        "missing_calendar_end",
        "normal_close_not_short",
        "future_draft",
        "newer_completed",
    ],
)
def test_new_report_never_uses_a_stale_or_unconfirmed_record(tmp_path, capsys, fault):
    _, source, calendar, price = _inputs(tmp_path)
    flags = calendar_flags(calendar)
    now = _NOW
    if fault == "no_calendar":
        flags = []
    elif fault in {
        "late_calendar",
        "rounded_late_calendar",
        "wrong_calendar_url",
        "bad_cal_digest",
    }:
        capture = json.loads(calendar.read_text())
        if fault == "late_calendar":
            capture["received_at"] = (_CUTOFF + timedelta(seconds=1)).isoformat()
        elif fault == "rounded_late_calendar":
            capture["received_at"] = "2025-11-29T14:00:00.000000001Z"
        elif fault == "wrong_calendar_url":
            capture["response_url"] += "&ambiguous=1"
        else:
            capture["sha256"] = "9" * 64
        _write(calendar, capture)
    elif fault in {"missing_calendar_end", "normal_close_not_short"}:
        write_calendar_capture(
            calendar,
            start=_SHORT,
            end=_SHORT if fault == "missing_calendar_end" else _NEXT,
            sessions={_SHORT: "16:00" if fault == "normal_close_not_short" else "13:00"},
            received_at=_CUTOFF,
        )
    elif fault == "future_draft":
        now = _CUTOFF + timedelta(seconds=10)
    elif fault == "newer_completed":
        now = datetime(2025, 12, 1, 22, tzinfo=UTC)
    assert main(["draft-digest", source, *price, *flags], now=now) == 2
    result = capsys.readouterr()
    assert result.out == ""
    assert result.err == "FAIL draft\n"


@pytest.mark.parametrize("fault", [None, "wrong-class"])
def test_draft_checks_the_latest_completed_close_not_the_open_session_date(tmp_path, capsys, fault):
    _, _, calendar, _ = _inputs(tmp_path)
    draft, capture, _ = _input(tmp_path, "BRK.B", fault=fault)
    source = _write(tmp_path / "source.json", draft)
    # Monday has opened, but the latest completed session is still the verified short Friday.
    now = datetime(2025, 12, 1, 15, tzinfo=UTC)
    flags = calendar_flags(calendar)
    assert main(["draft-digest", source, "--daily-close-proof", capture, *flags], now=now) == (
        0 if fault is None else 2
    )
    result = capsys.readouterr()
    if fault is None:
        assert json.loads(result.out)["report_id"] == draft["report_id"]
        assert result.err == ""
    else:
        assert result.out == ""
        assert result.err == "FAIL draft\n"
