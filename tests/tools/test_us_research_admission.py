"""Real authoring CLI: current eligibility, no retrospective rewrite of saved reports."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, time, timedelta
from hashlib import sha256
from zoneinfo import ZoneInfo

import pytest
from tests.helpers.us_research_admission import (
    current_flags,
    make_current_us,
    observe_alpaca_us,
    write_calendar_capture,
)
from tests.tools.test_us_research_report_daily_close import DAY, _input
from tools.experiments.us_research_report import main

from baibai_engine.investment_judgment.us_proposal import (
    ReportDraft,
    ReportReview,
    ReviewedReport,
    draft_digest,
    render,
)
from baibai_engine.machine_analysis.observations.stocks.listing_master_file import (
    encode_current_listing_master,
)

_SHORT = date.fromisoformat(DAY)
_NEXT = _SHORT + timedelta(days=3)
_CUTOFF = datetime.fromisoformat("2025-11-29T14:00:00Z")
_NOW = datetime.fromisoformat("2025-11-29T15:10:00Z")
_NY = ZoneInfo("America/New_York")
_SHORT_CLOSE = datetime(2025, 11, 28, 18, tzinfo=UTC)


def _write(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return str(path)


def _inputs(tmp_path, ticker="BRK.B"):
    draft, capture, _ = _input(tmp_path, ticker)
    path = _write(tmp_path / "source.json", draft)
    listing = tmp_path / "current.json"
    current = _alpaca_listing(venue=draft["venue"], ticker=ticker)
    listing.write_bytes(encode_current_listing_master({"US": current}))
    calendar = write_calendar_capture(
        tmp_path / "calendar.json",
        start=_SHORT,
        end=_NEXT,
        sessions={_SHORT: "13:00", _NEXT: "16:00"},
        received_at=_CUTOFF,
    )
    return draft, path, listing, current, calendar, ["--daily-close-proof", capture]


def _alpaca_listing(
    day=_SHORT,
    *,
    venue="XNYS",
    ticker="BRK.B",
    number=1,
    observed=None,
    received=None,
):
    rows = (((venue, ticker), number),)
    received = received or datetime.combine(day, time.min, tzinfo=_NY)
    prior = None if observed is None else observe_alpaca_us(rows, at=observed)
    return observe_alpaca_us(rows, at=received, previous=prior)


@pytest.mark.parametrize("command", ["draft-digest", "save", "proposal-digest", "proposal-save"])
def test_authoring_help_marks_current_listing_and_calendar_required(command, capsys):
    with pytest.raises(SystemExit) as result:
        main([command, "--help"])
    assert result.value.code == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    help_text = " ".join(captured.out.split())
    assert (
        "--current-listing-master PATH required: pinned local listing master with current Alpaca US scope"
        in help_text
    )
    assert "--calendar-proof RECEIPT required:" in help_text


def test_shortened_friday_remains_eligible_at_confirmed_weekend_and_saved_read_skips_pins(
    tmp_path, capsys
):
    draft, source, listing, current, calendar, price = _inputs(tmp_path)
    original_digest = draft_digest(ReportDraft.model_validate(draft))
    flags = current_flags(listing, calendar)
    assert main(["draft-digest", source, *price, *flags], now=_NOW) == 0
    binding = json.loads(capsys.readouterr().out)
    assert binding["draft_sha256"] != original_digest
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
    assert value.draft.listing_basis is not None
    assert value.draft.listing_basis.listing_session_et == _SHORT
    assert value.draft.listing_basis.instrument_id == current.slice.rows[0].instrument_id
    assert draft_digest(value.draft) == binding["draft_sha256"]
    pin_paths = [listing, calendar, tmp_path / "bars.json"]
    for p in pin_paths:
        p.unlink()
    assert main(["render", str(saved)]) == 0
    rendered = capsys.readouterr().out
    assert sha256(rendered.encode()).hexdigest() == value.rendered_sha256
    assert "現行銘柄区分の対象立会" in rendered


def test_new_report_cannot_be_saved_before_the_independent_review(tmp_path, capsys):
    _, source, listing, _, calendar, price = _inputs(tmp_path)
    flags = current_flags(listing, calendar)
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
        "no_master",
        "no_calendar",
        "other_market",
        "other_class",
        "other_source",
        "duplicate_symbol",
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
    _, source, listing, current, calendar, price = _inputs(tmp_path)
    flags = current_flags(listing, calendar)
    now = _NOW
    if fault in {"no_calendar", "no_master"}:
        flags = flags[2:] if fault == "no_master" else flags[:2]
    elif fault in {"other_market", "other_class"}:
        current = _alpaca_listing(
            venue="XNAS" if fault == "other_market" else "XNYS",
            ticker="BRK.A" if fault == "other_class" else "BRK.B",
        )
    elif fault == "other_source":
        current = make_current_us(venue="XNYS", ticker="BRK.B", day=_SHORT, identity_since=_SHORT)
    elif fault == "duplicate_symbol":
        current = observe_alpaca_us(
            ((("XNYS", "BRK.B"), 1), (("XNAS", "BRK.B"), 2)),
            at=current.received_at,
        )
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
    listing.write_bytes(encode_current_listing_master({"US": current}))
    assert main(["draft-digest", source, *price, *flags], now=now) == 2
    result = capsys.readouterr()
    assert result.out == ""
    assert result.err == "FAIL draft\n"


@pytest.mark.parametrize("fault", [None, "wrong-class"])
def test_draft_checks_the_latest_completed_close_not_the_open_session_date(tmp_path, capsys, fault):
    _, _, listing, _, calendar, _ = _inputs(tmp_path)
    draft, capture, _ = _input(tmp_path, "BRK.B", fault=fault)
    source = _write(tmp_path / "source.json", draft)
    # Monday has opened, but the latest completed session is still the verified short Friday.
    now = datetime(2025, 12, 1, 15, tzinfo=UTC)
    flags = current_flags(listing, calendar)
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


@pytest.mark.parametrize(
    "received", [_SHORT_CLOSE - timedelta(days=3), _CUTOFF + timedelta(minutes=1)]
)
def test_current_report_target_is_not_a_past_listing_proof(tmp_path, capsys, received):
    draft, source, listing, _, calendar, price = _inputs(tmp_path)
    current = _alpaca_listing(received=received)
    listing.write_bytes(encode_current_listing_master({"US": current}))
    assert main(["draft-digest", source, *price, *current_flags(listing, calendar)], now=_NOW) == 0
    assert json.loads(capsys.readouterr().out)["report_id"] == draft["report_id"]


def test_same_day_reused_id_invalidates_existing_review_digest_without_touching_saved(
    tmp_path, capsys
):
    _, source, listing, _, calendar, price = _inputs(tmp_path)
    flags = current_flags(listing, calendar)
    cmd = ["draft-digest", source, *price, *flags]
    assert main(cmd, now=_NOW) == 0
    before = json.loads(capsys.readouterr().out)
    review = _write(
        tmp_path / "review.json",
        {
            **before,
            "reviewer_identity": "other",
            "reviewed_at": _NOW.isoformat(),
            "conclusion": "pass",
            "notes": "Reviewed the old identity only.",
        },
    )
    current = _alpaca_listing(number=2, received=_SHORT_CLOSE - timedelta(minutes=1))
    listing.write_bytes(encode_current_listing_master({"US": current}))
    assert main(cmd, now=_NOW) == 0
    after = json.loads(capsys.readouterr().out)
    assert before["draft_sha256"] != after["draft_sha256"]
    saved = tmp_path / "must-not-exist.json"
    assert main(["save", source, review, "--output", str(saved), *price, *flags], now=_NOW) == 2
    assert not saved.exists()
    assert capsys.readouterr().err == "FAIL review/save\n"


def test_preclose_latest_completed_price_accepts_a_newly_observed_current_target(tmp_path, capsys):
    draft, source, listing, _, calendar, price = _inputs(tmp_path)
    before_close = datetime(2025, 12, 1, 17, tzinfo=UTC)
    draft.update(cutoff_at=before_close.isoformat(), prepared_at=before_close.isoformat())
    _write(tmp_path / "source.json", draft)
    cmd = ["draft-digest", source, *price, *current_flags(listing, calendar)]
    for first_seen in (_SHORT_CLOSE, None):
        current = _alpaca_listing(_NEXT, observed=first_seen)
        listing.write_bytes(encode_current_listing_master({"US": current}))
        assert main(cmd, now=before_close) == 0
        capsys.readouterr()


@pytest.mark.parametrize("offset_us", [-1, 0, 1])
def test_current_target_receipt_is_independent_of_the_shortened_close(tmp_path, offset_us):
    _, source, listing, _, calendar, price = _inputs(tmp_path)
    current = _alpaca_listing(received=_SHORT_CLOSE + timedelta(microseconds=offset_us))
    listing.write_bytes(encode_current_listing_master({"US": current}))
    assert main(["draft-digest", source, *price, *current_flags(listing, calendar)], now=_NOW) == 0


def test_closed_day_recapture_preserves_the_trading_basis_and_signed_digest(tmp_path, capsys):
    _, source, listing, current, calendar, price = _inputs(tmp_path)
    cmd = ["draft-digest", source, *price, *current_flags(listing, calendar)]
    assert main(cmd, now=_NOW) == 0
    digest = capsys.readouterr().out
    weekend = observe_alpaca_us(
        ((("XNYS", "BRK.B"), 1),), at=_CUTOFF - timedelta(minutes=1), previous=current
    )
    assert weekend.slice.session != current.slice.session
    listing.write_bytes(encode_current_listing_master({"US": weekend}))
    assert main(cmd, now=_NOW) == 0
    assert capsys.readouterr().out == digest


def test_preexisting_saved_report_canonical_json_and_render_remain_unbound(tmp_path, capsys):
    draft, _, _, _, _, _ = _inputs(tmp_path)
    flat = ReportDraft.model_validate(draft)
    review = ReportReview(
        report_id=flat.report_id,
        draft_sha256=draft_digest(flat),
        reviewer_identity="prior reviewer",
        reviewed_at=_NOW,
        conclusion="pass",
        notes="Legacy fixture, not a new admission.",
    )
    assert "listing_basis" not in flat.model_dump(mode="json")
    bytes_ = render(flat, review)
    stored = ReviewedReport(draft=flat, review=review, rendered_sha256=sha256(bytes_).hexdigest())
    path = _write(tmp_path / "old.json", stored.model_dump(mode="json"))
    assert main(["render", path]) == 0
    assert capsys.readouterr().out.encode() == bytes_
