"""Run the formal CLI using real local proof codecs and an isolated App."""

from __future__ import annotations

import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Event
from zoneinfo import ZoneInfo

import pytest
from tests.helpers.us_research_admission import (
    calendar_flags,
    write_calendar_capture,
)
from tests.tools.test_us_research_admission import (
    _NEXT,
    _SHORT,
    _inputs,
    _write,
)
from tools.experiments import us_research_report as cli

from baibai_engine.investment_judgment import us_proposal as owner
from baibai_engine.storage.sqlite.application.write import initialize_database

_REPORT_CUTOFF = datetime(2025, 11, 28, 20, 45, tzinfo=UTC)
_REPORT_PREPARED = datetime(2025, 11, 28, 21, tzinfo=UTC)
_DIGEST_AT = datetime(2025, 11, 28, 21, 5, tzinfo=UTC)
_REFRESH_AT = datetime(2025, 11, 28, 21, 6, tzinfo=UTC)
_SAVE_AT = datetime(2025, 11, 28, 21, 10, tzinfo=UTC)
_LATE = datetime(2025, 12, 1, 22, tzinfo=UTC)


def _refresh(calendar, *, at=_REFRESH_AT):
    write_calendar_capture(
        calendar,
        start=_SHORT,
        end=_NEXT,
        sessions={_SHORT: "13:00", _NEXT: "16:00"},
        received_at=at,
    )


def _prepare(tmp_path, capsys, *, action="no_action"):
    raw, draft, calendar, price = _inputs(tmp_path)
    raw.update(cutoff_at=_REPORT_CUTOFF.isoformat(), prepared_at=_REPORT_PREPARED.isoformat())
    if action == "defer":
        raw.update(comparison=None, unresolved=["Synthetic issuer outlook not yet disclosed."])
    else:
        raw["comparison"]["horizon_et"] = "2026-11-27"
    _write(tmp_path / "source.json", raw)
    _refresh(calendar, at=_REPORT_CUTOFF)
    flags = [*price, *calendar_flags(calendar)]
    reviewed = tmp_path / "analysis.json"
    assert cli.main(["draft-digest", draft, *flags], now=_REPORT_PREPARED) == 0
    report_binding = json.loads(capsys.readouterr().out)
    report_review = {
        **report_binding,
        "reviewer_identity": "synthetic independent analysis peer",
        "reviewed_at": _REPORT_PREPARED.isoformat(),
        "conclusion": "pass",
        "notes": "Synthetic analysis review.",
    }
    proof = _write(tmp_path / "analysis-review.json", report_review)
    assert (
        cli.main(["save", draft, proof, "--output", str(reviewed), *flags], now=_REPORT_PREPARED)
        == 0
    )
    decision_raw = {
        "proposal_id": "us-proposal-current-admission",
        "author_identity": "synthetic formal author",
        "prepared_at": _DIGEST_AT.isoformat(),
        "action": action,
        "reason": "Synthetic decision justified by its separate analysis.",
        "revisit_when": "Upon new relevant issuer information.",
    }
    if action == "buy":
        source = json.loads(reviewed.read_bytes())["draft"]
        decision_raw["action_basis"] = {
            "kind": "price_conditional_entry",
            "position": {
                "source": "owner_confirmation",
                **{key: source[key] for key in ("venue", "ticker", "share_class")},
                "confirmed_at": _REPORT_PREPARED.isoformat(),
                "state": "not_held",
            },
            "valuation_ceiling_usd_per_share": "125",
        }
    decision = _write(tmp_path / "decision.json", decision_raw)
    digest = ["proposal-digest", str(reviewed), decision, *flags]
    assert cli.main(digest, now=_DIGEST_AT) == 0
    expected = json.loads(capsys.readouterr().out)
    decision_review_data = {
        **expected,
        "reviewer_identity": "synthetic independent formal peer",
        "reviewed_at": _DIGEST_AT.isoformat(),
        "conclusion": "pass",
        "notes": "Synthetic separate formal review.",
    }
    review = _write(tmp_path / "proposal-review.json", decision_review_data)
    app = tmp_path / "app #isolated.sqlite"
    initialize_database(app)
    publish = ["proposal-save", str(reviewed), decision, review, "--db", str(app), *flags]
    return digest, publish, app, calendar, expected


@pytest.mark.parametrize("action", ["no_action", "defer", "buy"])
def test_same_completed_session_preserves_the_review_and_saved_read(tmp_path, capsys, action):
    digest, publish, app, calendar, expected = _prepare(tmp_path, capsys, action=action)
    _refresh(calendar)
    # Latest receipts intentionally postdate the signed analysis's cutoff.
    assert cli.main(digest, now=_SAVE_AT) == 0
    assert json.loads(capsys.readouterr().out) == expected
    review_path = Path(publish[3])
    review = json.loads(review_path.read_bytes())
    tokyo = ZoneInfo("Asia/Tokyo")
    future = (_SAVE_AT + timedelta(microseconds=1)).astimezone(tokyo)
    _write(review_path, {**review, "reviewed_at": future.isoformat()})
    before = app.read_bytes()
    assert cli.main(publish, now=_SAVE_AT) == 2
    assert capsys.readouterr().err == "FAIL US proposal save\n"
    assert app.read_bytes() == before
    _write(review_path, {**review, "reviewed_at": _SAVE_AT.astimezone(tokyo).isoformat()})
    assert cli.main(publish, now=_SAVE_AT) == 0
    assert json.loads(capsys.readouterr().out) == expected
    before = app.read_bytes()
    for path in (calendar, tmp_path / "bars.json"):
        path.unlink()
    for select in ([], ["--proposal-id", expected["proposal_id"]]):
        assert (
            cli.main(
                ["proposal-show", "--db", str(app), *select],
                now=datetime(2027, 12, 8, tzinfo=UTC),
            )
            == 0
        )
        saved = json.loads(capsys.readouterr().out)
        assert saved["decision"]["action"] == action
        assert saved["analysis"]["draft"]["expected_session_et"] == str(_SHORT)
        assert saved["review"]["draft_sha256"] == expected["draft_sha256"]
        assert saved["published_at"] == _SAVE_AT.isoformat().replace("+00:00", "Z")
    assert app.read_bytes() == before
    with closing(sqlite3.connect(app)) as connection:
        for table in ("investment_proposal", "operation_session", "ledger_event"):
            assert connection.execute(f"SELECT count(*) FROM {table}").fetchone() == (0,)


@pytest.mark.parametrize(
    "fault",
    [
        "next_completed",
        "missing_calendar",
        "no_flags",
        "future_receipt",
    ],
)
def test_review_from_an_earlier_input_cannot_authorize_new_decision(tmp_path, capsys, fault):
    digest, publish, app, calendar, _ = _prepare(tmp_path, capsys)
    at = _SAVE_AT
    if fault == "next_completed":
        at = _LATE
    elif fault == "missing_calendar":
        calendar.unlink()
    elif fault == "no_flags":
        digest, publish = digest[:-2], publish[:-2]
    elif fault == "future_receipt":
        _refresh(calendar, at=datetime(2025, 11, 28, 21, 11, tzinfo=UTC))
    before = app.read_bytes()
    for command, phase in ((digest, "draft"), (publish, "save")):
        assert cli.main(command, now=at) == 2
        assert capsys.readouterr().err == f"FAIL US proposal {phase}\n"
    assert app.read_bytes() == before
    with closing(sqlite3.connect(app)) as connection:
        assert connection.execute("SELECT count(*) FROM us_equity_proposal").fetchone() == (0,)


@pytest.mark.parametrize("action", ["no_action", "buy"])
def test_new_decision_rechecks_actual_close_before_next_close(tmp_path, capsys, action):
    digest, publish, app, _, expected = _prepare(tmp_path, capsys, action=action)
    checked_at = datetime(2025, 12, 1, 17, tzinfo=UTC)
    assert cli.main(digest, now=checked_at) == 0
    assert json.loads(capsys.readouterr().out) == expected
    assert cli.main(publish, now=checked_at) == 0
    assert json.loads(capsys.readouterr().out) == expected
    assert cli.main(["proposal-show", "--db", str(app)]) == 0
    saved = json.loads(capsys.readouterr().out)
    assert saved["analysis"]["draft"]["expected_session_et"] == str(_SHORT)
    assert saved["analysis"]["draft"]["daily_close"]["symbol"] == "BRK.B"


@pytest.mark.parametrize("during_wait", ["clock", "missing_calendar"])
@pytest.mark.parametrize("action", ["no_action", "buy"])
def test_save_checks_after_a_real_app_write_lock_wait(
    tmp_path, capsys, monkeypatch, during_wait, action
):
    _, publish, app, calendar, _ = _prepare(tmp_path, capsys, action=action)
    original_connect, original_read = owner.connect_existing, cli._current_calendar
    waiting = Event()
    active_clock = [_SAVE_AT]
    pin_reads = []

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return active_clock[0].astimezone(tz)

    def trace_connect(path):
        connection = original_connect(path)
        connection.set_trace_callback(
            lambda sql: waiting.set() if sql == "BEGIN IMMEDIATE" else None
        )
        return connection

    def trace_pin(args):
        pin_reads.append(active_clock[0])
        return original_read(args)

    monkeypatch.setattr(owner, "connect_existing", trace_connect)
    monkeypatch.setattr(cli, "_current_calendar", trace_pin)
    monkeypatch.setattr(cli, "datetime", Clock)
    before = app.read_bytes()
    with (
        closing(sqlite3.connect(app, autocommit=True)) as blocker,
        ThreadPoolExecutor(max_workers=1) as pool,
    ):
        blocker.execute("BEGIN IMMEDIATE")
        pending = pool.submit(cli.main, publish)
        try:
            assert waiting.wait(timeout=5)
            assert pin_reads == []
            if during_wait == "clock":
                active_clock[0] = _LATE  # Actual NY close moved while waiting.
            else:
                calendar.unlink()
        finally:
            blocker.execute("ROLLBACK")
        assert pending.result(timeout=5) == 2
    assert pin_reads == active_clock
    assert capsys.readouterr().err == "FAIL US proposal save\n"
    assert app.read_bytes() == before
    assert cli.main(["proposal-show", "--db", str(app)]) == 1
    assert capsys.readouterr().out == "null\n"
