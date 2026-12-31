from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from tests.helpers.workflow_schedule import declared_schedule

from baibai_jobs.integration.workflow_inputs import WorkflowInputError, validate_watchdog_input
from baibai_jobs.observability.watchdog import (
    DAILY_QUEUED_ALERT_AFTER,
    DEFAULT_WINDOW_HOURS,
    RESULT_STEP_PREFIX,
    STATE_DELAYED,
    STATE_HEALTHY,
    STATE_IN_FLIGHT,
    STATE_MISSING,
    US_ONLY_RUN_TITLE,
    WatchdogInputError,
    evaluate,
    main,
    parse_runs,
    render_alert,
    resolve_run_results,
    resolve_window_end,
)
from baibai_jobs.schedule import (
    BATCH_SCHEDULED_FIRE_TIME,
    MARKET_SCHEDULE_SCOPES,
    batch_target_date,
)

ROOT = Path(__file__).resolve().parents[3]
WATCHDOG_WORKFLOW = ROOT / ".github/workflows/cloud-batch-watchdog.yml"

# The instant a scheduled watchdog firing on 2026-08-03 evaluates.
FIRED_AT = datetime(2026, 8, 3, 16, 0, tzinfo=UTC)
ACQUISITION_CHECK = datetime(2026, 8, 3, 12, 0, tzinfo=UTC)
WEBHOOK = "https://discord.com/api/webhooks/111/token-value"


class FakeTransport:
    def __init__(self, status: int = 204) -> None:
        self.status = status
        self.calls: list[tuple[str, bytes, float]] = []

    def __call__(self, url: str, body: bytes, timeout: float) -> int:
        self.calls.append((url, body, timeout))
        return self.status


def _run(
    *,
    number: int = 1,
    created_at: datetime,
    status: str = "completed",
    conclusion: str = "success",
    event: str = "schedule",
    display_title: str | None = None,
    batch_asof: str | None = "2026-08-03",
    updated_at: datetime | None = None,
    attempt: int = 1,
) -> dict[str, object]:
    entry: dict[str, object] = {
        "run_number": number,
        "event": event,
        "status": status,
        "conclusion": conclusion,
        "created_at": created_at.isoformat(),
        "updated_at": (updated_at or created_at).isoformat(),
        "id": number,
        "run_attempt": attempt,
    }
    if status == "completed" and batch_asof is not None:
        entry["batch_asof"] = batch_asof
    if display_title is not None:
        entry["display_title"] = display_title
    return entry


def _listing(*runs: dict[str, object]) -> dict[str, object]:
    return {"total_count": len(runs), "workflow_runs": list(runs)}


def _write_listing(tmp_path: Path, payload: object) -> Path:
    path = tmp_path / "runs.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _delivered_message(transport: FakeTransport) -> str:
    assert len(transport.calls) == 1
    body = json.loads(transport.calls[0][1].decode("utf-8"))
    content = body["content"]
    assert isinstance(content, str)
    return content


def _run_main(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    payload: object,
    *,
    argv: list[str] | None = None,
    webhook: str = WEBHOOK,
    transport: FakeTransport | None = None,
) -> tuple[int, FakeTransport]:
    monkeypatch.setenv("DISCORD_WEBHOOK_URL", webhook)
    monkeypatch.setenv("GITHUB_REPOSITORY", "koumatsumoto/baibai-loop")
    monkeypatch.setenv("GITHUB_RUN_ID", "42")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "2")
    used = transport if transport is not None else FakeTransport()
    runs_json = _write_listing(tmp_path, payload)
    exit_code = main(
        ["--runs-json", str(runs_json), *(argv or [])],
        transport=used,
    )
    return exit_code, used


# --- verdict ---------------------------------------------------------------


def test_a_successful_run_inside_the_window_is_healthy() -> None:
    runs = parse_runs(_listing(_run(created_at=FIRED_AT - timedelta(hours=2))))

    verdict = evaluate(runs, window_end=FIRED_AT, window_hours=DEFAULT_WINDOW_HOURS)

    assert verdict.state == STATE_HEALTHY
    assert verdict.alerting is False


def test_only_failed_runs_inside_the_window_is_a_gap() -> None:
    runs = parse_runs(
        _listing(
            _run(number=7, created_at=FIRED_AT - timedelta(hours=2), conclusion="failure"),
            _run(number=8, created_at=FIRED_AT - timedelta(hours=1), conclusion="cancelled"),
        )
    )

    verdict = evaluate(runs, window_end=FIRED_AT, window_hours=DEFAULT_WINDOW_HOURS)

    assert verdict.state == STATE_MISSING
    assert [run.run_number for run in verdict.runs_in_window] == [7, 8]


def test_a_batch_still_running_when_the_watchdog_fires_is_not_a_gap() -> None:
    """A late start is not a missing run, and alerting on it would be the false alarm.

    The schedule queue can push integration past the watchdog's firing.
    This test does not prove
    that a later timeout or cancellation notification will be delivered.
    """
    runs = parse_runs(
        _listing(
            _run(
                number=9,
                created_at=FIRED_AT - timedelta(minutes=20),
                status="in_progress",
                conclusion="",
            )
        )
    )

    verdict = evaluate(runs, window_end=FIRED_AT, window_hours=DEFAULT_WINDOW_HOURS)

    assert verdict.state == STATE_IN_FLIGHT
    assert verdict.alerting is False


def test_a_queued_run_is_also_treated_as_in_flight() -> None:
    runs = parse_runs(
        _listing(
            _run(
                number=10,
                created_at=FIRED_AT - timedelta(minutes=5),
                status="queued",
                conclusion="",
            )
        )
    )

    assert evaluate(runs, window_end=FIRED_AT, window_hours=DEFAULT_WINDOW_HOURS).alerting is False


@pytest.mark.parametrize(
    ("status", "title", "minutes", "state"),
    [
        ("queued", "daily 2026-08-03", 210, STATE_IN_FLIGHT),
        ("queued", "daily 2026-08-03", 211, STATE_DELAYED),
        ("in_progress", "daily 2026-08-03", 720, STATE_IN_FLIGHT),
        ("queued", "cloud-daily-batch", 720, STATE_IN_FLIGHT),
        ("queued", "daily not-a-date", 720, STATE_IN_FLIGHT),
        ("queued", "daily 2026-08-02", 211, STATE_MISSING),
    ],
)
def test_daily_queue_age_never_becomes_an_execution_timeout_or_an_inferred_target(
    status, title, minutes, state
):
    runs = parse_runs(
        _listing(
            _run(
                created_at=FIRED_AT - timedelta(minutes=minutes),
                status=status,
                conclusion="",
                event="workflow_dispatch",
                display_title=title,
            )
        )
    )
    verdict = evaluate(
        runs,
        window_end=FIRED_AT,
        window_hours=DEFAULT_WINDOW_HOURS,
        queued_delay_after=DAILY_QUEUED_ALERT_AFTER,
    )
    assert verdict.state == state
    assert verdict.alerting is (state in {STATE_MISSING, STATE_DELAYED})


def test_observed_scheduled_default_title_keeps_the_original_cron_day():
    created = datetime(2026, 11, 11, 20, 37, 29, tzinfo=UTC)
    runs = parse_runs(
        _listing(
            _run(
                created_at=created,
                status="queued",
                conclusion="",
                display_title="cloud-daily-batch",
            )
        )
    )
    assert runs[0].target_date == date(2026, 11, 11)
    verdict = evaluate(
        runs,
        window_end=datetime(2026, 11, 12, 8, 35, tzinfo=UTC),
        window_hours=DEFAULT_WINDOW_HOURS,
        queued_delay_after=DAILY_QUEUED_ALERT_AFTER,
    )
    assert verdict.state == STATE_DELAYED
    assert verdict.delayed_runs == runs
    message = render_alert(verdict, repository="owner/repo", watchdog_run_url="https://run")
    assert "[DELAYED]" in message
    assert "[MISSING]" not in message
    assert "queued age=717min" in message
    assert "実行停止や遅延原因は未確認" in message
    # The same old queued run cannot cover the next scheduled target day.
    assert (
        evaluate(
            runs,
            window_end=datetime(2026, 11, 12, 16, 0, tzinfo=UTC),
            window_hours=DEFAULT_WINDOW_HOURS,
            queued_delay_after=DAILY_QUEUED_ALERT_AFTER,
        ).state
        == STATE_MISSING
    )


@pytest.mark.parametrize("attempt", [2, 3])
def test_queued_rerun_does_not_reuse_original_run_age_for_this_attempt(
    tmp_path, monkeypatch, attempt
):
    payload = _listing(
        _run(
            created_at=FIRED_AT - timedelta(hours=4),
            updated_at=FIRED_AT - timedelta(minutes=1),
            status="queued",
            conclusion="",
            event="workflow_dispatch",
            display_title="daily 2026-08-03",
            attempt=attempt,
        )
    )
    runs = parse_runs(payload)
    assert runs[0].target_date == date(2026, 8, 3)
    verdict = evaluate(
        runs,
        window_end=FIRED_AT,
        window_hours=DEFAULT_WINDOW_HOURS,
        queued_delay_after=DAILY_QUEUED_ALERT_AFTER,
    )
    assert verdict.state == STATE_IN_FLIGHT
    assert verdict.delayed_runs == ()
    code, transport = _run_main(tmp_path, monkeypatch, payload, argv=["--check-date", "2026-08-03"])
    assert code == 0
    assert transport.calls == []


@pytest.mark.parametrize("success", [False, True])
def test_main_uses_the_existing_notice_path_for_only_unanswered_queued_delay(
    tmp_path, monkeypatch, success
):
    rows = [
        _run(
            created_at=FIRED_AT - timedelta(minutes=211),
            status="queued",
            conclusion="",
            event="workflow_dispatch",
            display_title="daily 2026-08-03",
        )
    ]
    if success:
        rows.append(_run(number=2, created_at=FIRED_AT - timedelta(hours=1)))
    code, transport = _run_main(
        tmp_path, monkeypatch, _listing(*rows), argv=["--check-date", "2026-08-03"]
    )
    assert code == 0
    if success:
        assert transport.calls == []
    else:
        assert "[DELAYED]" in _delivered_message(transport)


@pytest.mark.parametrize(
    ("mode", "title"),
    [("--economic", "economic all all"), ("--market", "market-acquisition all")],
)
def test_daily_queue_age_policy_does_not_expand_to_acquisition_workflows(
    tmp_path, monkeypatch, mode, title
):
    payload = _listing(
        _run(
            created_at=ACQUISITION_CHECK - timedelta(hours=4),
            status="queued",
            conclusion="",
            display_title=title,
            event="workflow_dispatch",
        )
    )
    code, transport = _run_main(
        tmp_path, monkeypatch, payload, argv=[mode, "--check-date", "2026-08-03"]
    )
    assert code == 0
    assert transport.calls == []


def _jobs(asof: str) -> dict[str, object]:
    return {
        "jobs": [
            {
                "steps": [
                    {
                        "name": RESULT_STEP_PREFIX + asof,
                        "status": "completed",
                        "conclusion": "success",
                    }
                ]
            }
        ]
    }


@pytest.mark.parametrize("actual", ["2026-08-03", "2026-08-04"])
def test_rerun_uses_the_latest_attempt_result_and_completion_window(actual: str) -> None:
    check = FIRED_AT + timedelta(days=1)
    runs = parse_runs(
        _listing(
            _run(
                created_at=FIRED_AT - timedelta(days=2),
                updated_at=check - timedelta(hours=1),
                attempt=2,
                batch_asof=None,
            )
        )
    )
    calls = []

    def read_jobs(repository, run_id, attempt):
        calls.append((repository, run_id, attempt))
        return _jobs(actual)

    resolved = resolve_run_results(
        runs, repository="owner/repo", window_end=check, window_hours=20, read_jobs=read_jobs
    )
    assert calls == [("owner/repo", 1, 2)]
    assert resolved[0].target_date == date.fromisoformat(actual)
    assert evaluate(resolved, window_end=check, window_hours=20).state == (
        STATE_HEALTHY if actual == "2026-08-04" else STATE_MISSING
    )
    # A later rerun is never retrospective proof of the original day's success.
    assert evaluate(resolved, window_end=FIRED_AT, window_hours=20).state == STATE_MISSING


def test_manual_default_before_cron_counts_the_reported_jst_day() -> None:
    runs = parse_runs(
        _listing(
            _run(
                created_at=FIRED_AT.replace(hour=6),
                event="workflow_dispatch",
                display_title="daily",
                batch_asof=None,
            )
        )
    )
    resolved = resolve_run_results(
        runs,
        repository="owner/repo",
        window_end=FIRED_AT,
        window_hours=20,
        read_jobs=lambda *_: _jobs("2026-08-03"),
    )
    assert evaluate(resolved, window_end=FIRED_AT, window_hours=20).state == STATE_HEALTHY


@pytest.mark.parametrize("jobs", [{"jobs": []}, _jobs("unknown"), _jobs("2026-13-40")])
def test_unverifiable_success_is_not_assigned_a_day_from_metadata(jobs) -> None:
    runs = parse_runs(
        _listing(
            _run(
                created_at=FIRED_AT - timedelta(hours=2),
                display_title="daily 2026-08-03",
                batch_asof=None,
            )
        )
    )
    assert runs[0].target_date is None
    with pytest.raises(WatchdogInputError, match="reported as-of"):
        resolve_run_results(
            runs,
            repository="owner/repo",
            window_end=FIRED_AT,
            window_hours=20,
            read_jobs=lambda *_: jobs,
        )


def test_in_flight_and_failed_attempts_do_not_fetch_success_results() -> None:
    runs = parse_runs(
        _listing(
            _run(
                number=1,
                created_at=FIRED_AT - timedelta(hours=2),
                status="in_progress",
                conclusion="",
                batch_asof=None,
            ),
            _run(
                number=2,
                created_at=FIRED_AT - timedelta(hours=1),
                conclusion="failure",
                batch_asof=None,
            ),
        )
    )
    resolved = resolve_run_results(
        runs,
        repository="owner/repo",
        window_end=FIRED_AT,
        window_hours=20,
        read_jobs=lambda *_: pytest.fail("no completed success to resolve"),
    )
    assert evaluate(resolved, window_end=FIRED_AT, window_hours=20).state == STATE_IN_FLIGHT


def test_result_read_failure_is_a_watchdog_failure_without_a_missing_alert(
    tmp_path, monkeypatch, capsys
) -> None:
    monkeypatch.setenv("GITHUB_REPOSITORY", "owner/repo")
    path = _write_listing(
        tmp_path, _listing(_run(created_at=FIRED_AT - timedelta(hours=1), batch_asof=None))
    )
    transport = FakeTransport()

    def read_jobs(*_):
        raise WatchdogInputError("fixture result API unavailable")

    assert (
        main(
            ["--runs-json", str(path), "--check-date", "2026-08-03", "--read-run-results"],
            transport=transport,
            read_jobs=read_jobs,
        )
        == 1
    )
    assert transport.calls == []
    assert "result API unavailable" in capsys.readouterr().err


def test_api_reader_selects_the_listed_attempt(monkeypatch) -> None:
    import subprocess

    from baibai_jobs.observability.watchdog import _read_attempt_jobs

    calls = []

    def command(argv, **kwargs):
        calls.append((argv, kwargs))
        return subprocess.CompletedProcess(argv, 0, json.dumps(_jobs("2026-08-03")), "")

    monkeypatch.setattr(subprocess, "run", command)
    assert _read_attempt_jobs("owner/repo", 123, 2) == _jobs("2026-08-03")
    assert calls[0][0] == [
        "gh",
        "api",
        "repos/owner/repo/actions/runs/123/attempts/2/jobs?per_page=100",
    ]


def test_yesterdays_successful_run_falls_outside_the_window() -> None:
    """The back edge is what stops yesterday's success from masking today's gap.

    The previous scheduled integration is outside the current watchdog window.
    """
    scheduled = FIRED_AT.replace(
        hour=BATCH_SCHEDULED_FIRE_TIME.hour, minute=BATCH_SCHEDULED_FIRE_TIME.minute
    )
    yesterday = scheduled - timedelta(days=1)
    runs = parse_runs(_listing(_run(created_at=yesterday)))

    verdict = evaluate(runs, window_end=FIRED_AT, window_hours=DEFAULT_WINDOW_HOURS)

    assert verdict.state == STATE_MISSING
    assert verdict.runs_in_window == ()


def test_a_late_watchdog_firing_still_sees_the_days_batch() -> None:
    """The front edge absorbs the watchdog's own schedule delay.

    The schedule queue can delay execution; the window has to hold the day's
    scheduled integration even when the watchdog fires far later than due,
    otherwise the delay itself becomes the false alarm.
    """
    batch = FIRED_AT.replace(
        hour=BATCH_SCHEDULED_FIRE_TIME.hour, minute=BATCH_SCHEDULED_FIRE_TIME.minute
    )
    runs = parse_runs(_listing(_run(created_at=batch)))

    late = evaluate(
        runs,
        window_end=batch + timedelta(hours=DEFAULT_WINDOW_HOURS),
        window_hours=DEFAULT_WINDOW_HOURS,
    )

    assert late.state == STATE_HEALTHY


def test_a_manual_recovery_dispatch_for_today_counts_as_the_days_run() -> None:
    runs = parse_runs(
        _listing(
            _run(created_at=FIRED_AT - timedelta(hours=3), conclusion="failure"),
            _run(
                number=2,
                created_at=FIRED_AT - timedelta(hours=1),
                event="workflow_dispatch",
                display_title="daily",
            ),
        )
    )

    assert evaluate(runs, window_end=FIRED_AT, window_hours=DEFAULT_WINDOW_HOURS).alerting is False


def test_a_recovery_dispatch_for_an_earlier_day_does_not_cover_this_one() -> None:
    """The shape that actually occurred: 2026-08-17's batch failed three times and the
    recovery ran the next morning. Had 08-18's own schedule also gone missing, a window
    holding that success would have read healthy."""

    runs = parse_runs(
        _listing(
            _run(
                created_at=FIRED_AT - timedelta(hours=4),
                event="workflow_dispatch",
                display_title="daily 2026-08-02",
                batch_asof="2026-08-02",
            ),
        )
    )

    verdict = evaluate(runs, window_end=FIRED_AT, window_hours=DEFAULT_WINDOW_HOURS)

    assert verdict.check_date == date(2026, 8, 3)
    assert verdict.state == STATE_MISSING
    assert verdict.runs_in_window[0].target_date == date(2026, 8, 2)


@pytest.mark.parametrize(
    "display_title",
    ["daily 2026-08-02", "economic all all 2026-08-02", "market-acquisition all 2026-08-02"],
)
def test_a_recovery_dispatch_for_an_earlier_day_is_not_in_flight_cover_either(
    display_title: str,
) -> None:
    runs = parse_runs(
        _listing(
            _run(
                created_at=FIRED_AT - timedelta(minutes=20),
                status="in_progress",
                conclusion="",
                event="workflow_dispatch",
                display_title=display_title,
            ),
        )
    )

    assert evaluate(runs, window_end=FIRED_AT, window_hours=DEFAULT_WINDOW_HOURS).state == (
        STATE_MISSING
    )


@pytest.mark.parametrize("status", ["queued", "in_progress"])
@pytest.mark.parametrize("original_day", [2, 3])
@pytest.mark.parametrize(
    ("mode", "title", "hour", "minute"),
    [
        (None, "daily", 15, 40),  # Queue delay across JST midnight keeps the cron day.
        ("--economic", "economic all all", 7, 43),
        ("--market", "market-acquisition inputs", 7, 43),
        ("--market", "market-acquisition edinet-metrics", 8, 43),
        ("--market", "market-acquisition financial-edinet-facts", 9, 13),
    ],
)
def test_scheduled_reruns_cover_only_the_original_day(
    tmp_path, monkeypatch, mode, title, hour, minute, original_day, status
) -> None:
    check = ACQUISITION_CHECK if mode else FIRED_AT
    row = _run(
        created_at=datetime(2026, 8, original_day, hour, minute, tzinfo=UTC),
        updated_at=check - timedelta(minutes=20),
        display_title=title,
        status=status,
        conclusion="",
        attempt=2,
    )
    assert parse_runs(_listing(row))[0].target_date == date(2026, 8, original_day)
    rows = [row]
    if mode == "--market":
        # Every other slot succeeded today; this slot alone must still be missing.
        rows.extend(
            _run(
                number=index,
                created_at=ACQUISITION_CHECK - timedelta(hours=1),
                display_title="market-acquisition " + scope,
            )
            for index, scope in enumerate(("inputs", "edinet-metrics", "financial-edinet-facts"), 2)
            if title != "market-acquisition " + scope
        )
    code, transport = _run_main(
        tmp_path,
        monkeypatch,
        _listing(*rows),
        argv=["--check-date", "2026-08-03", *([mode] if mode else [])],
    )
    assert code == 0
    if original_day == 2:
        message = _delivered_message(transport)
        assert "[MISSING]" in message
        if mode == "--market":
            scope = title.removeprefix("market-acquisition ")
            assert f"未確認の取得枠: {scope} (2026-08-03)\n" in message
        else:
            assert "未確認の取得枠" not in message
    else:
        assert transport.calls == []


@pytest.mark.parametrize("title", ["daily", "economic all all", "market-acquisition all"])
def test_blank_dispatch_rerun_keeps_the_original_jst_creation_day(title: str) -> None:
    check = FIRED_AT + timedelta(days=1)
    runs = parse_runs(
        _listing(
            _run(
                created_at=FIRED_AT - timedelta(days=1),  # 08-03 01:00 JST
                updated_at=check - timedelta(minutes=20),
                event="workflow_dispatch",
                display_title=title,
                status="in_progress",
                conclusion="",
                attempt=2,
            )
        )
    )
    assert runs[0].target_date == date(2026, 8, 3)
    assert evaluate(runs, window_end=check, window_hours=20).state == STATE_MISSING


@pytest.mark.parametrize(
    ("event", "title"),
    [
        ("schedule", "unknown"),
        ("schedule", "market-acquisition all"),
        ("workflow_dispatch", "unknown"),
        ("workflow_dispatch", "daily not-a-date"),
        ("push", "daily"),
    ],
)
def test_unknown_in_flight_runs_are_not_assigned_a_creation_day(event, title) -> None:
    runs = parse_runs(
        _listing(
            _run(
                created_at=FIRED_AT - timedelta(days=1),
                updated_at=FIRED_AT - timedelta(minutes=20),
                event=event,
                display_title=title,
                status="in_progress",
                conclusion="",
            )
        )
    )
    assert runs[0].target_date is None


def test_a_success_without_a_reported_target_cannot_be_assigned_to_its_creation_day() -> None:

    runs = parse_runs(
        _listing(
            _run(
                created_at=FIRED_AT - timedelta(hours=3),
                display_title="Merge pull request #1",
                batch_asof=None,
            ),
        )
    )

    assert (
        evaluate(runs, window_end=FIRED_AT, window_hours=DEFAULT_WINDOW_HOURS).state
        == STATE_MISSING
    )


def test_a_dispatch_whose_run_name_cannot_be_read_answers_for_no_day() -> None:
    for title in (None, "cloud-daily-batch", "daily not-a-date", "daily 2026-13-40"):
        runs = parse_runs(
            _listing(
                _run(
                    created_at=FIRED_AT - timedelta(hours=1),
                    event="workflow_dispatch",
                    display_title=title,
                    batch_asof=None,
                ),
            )
        )

        assert runs[0].target_date is None, title
        assert evaluate(runs, window_end=FIRED_AT, window_hours=DEFAULT_WINDOW_HOURS).state == (
            STATE_MISSING
        )


def test_the_day_a_run_answers_for_is_anchored_on_the_batch_cron_not_on_midnight() -> None:
    """Both workflows can be delayed by GitHub's queue.

    A firing that slips past midnight JST must keep asking about
    the same day rather than about one whose batch is not due yet."""

    # 15:30 UTC on 2026-08-03 is 00:30 JST on 08-04, past JST midnight.
    late = datetime(2026, 8, 3, 15, 30, tzinfo=UTC)

    assert batch_target_date(late) == date(2026, 8, 3)
    # 07:00 UTC is before the integration cron, so the day in question is
    # still the previous one.
    assert batch_target_date(datetime(2026, 8, 3, 7, 0, tzinfo=UTC)) == date(2026, 8, 2)
    assert batch_target_date(datetime(2026, 8, 3, 13, 43, tzinfo=UTC)) == date(2026, 8, 3)


def test_the_observed_cross_midnight_failure_stays_on_its_cron_day() -> None:
    delayed_start = datetime(2026, 8, 27, 18, 24, 14, tzinfo=UTC)

    assert batch_target_date(delayed_start) == date(2026, 8, 27)


def test_the_batch_cron_this_anchors_on_is_the_one_the_workflow_declares() -> None:
    raw = (ROOT / ".github/workflows/cloud-daily-batch-current.yml").read_text(encoding="utf-8")
    crons = [entry["cron"] for entry in declared_schedule(raw)]

    assert len(crons) == 1
    minute, hour, *_rest = crons[0].split()
    assert (int(hour), int(minute)) == (
        BATCH_SCHEDULED_FIRE_TIME.hour,
        BATCH_SCHEDULED_FIRE_TIME.minute,
    )


def test_the_batch_run_name_is_the_one_the_watchdog_parses() -> None:
    workflow = yaml.safe_load(
        (ROOT / ".github/workflows/cloud-daily-batch-current.yml").read_text(encoding="utf-8")
    )
    run_name = workflow["run-name"]

    assert run_name == "daily"
    assert "receipt-storage-cutover" not in workflow["jobs"]


def test_market_scopes_match_the_workflow_run_name() -> None:
    workflow = yaml.safe_load(
        (ROOT / ".github/workflows/cloud-market-sources.yml").read_text(encoding="utf-8")
    )
    for cron, scope in MARKET_SCHEDULE_SCOPES.items():
        assert f"'{cron}' && '{scope}'" in workflow["run-name"]


def test_daily_queue_age_reference_matches_the_existing_job_budget():
    workflow = yaml.safe_load(
        (ROOT / ".github/workflows/cloud-daily-batch-current.yml").read_text(encoding="utf-8")
    )
    assert (
        timedelta(minutes=workflow["jobs"]["daily"]["timeout-minutes"]) == DAILY_QUEUED_ALERT_AFTER
    )


# --- input handling (fail closed) ------------------------------------------


@pytest.mark.parametrize(
    "payload",
    [
        [],
        {"total_count": 0},
        {"workflow_runs": {"run_number": 1}},
        {"workflow_runs": ["not-an-object"]},
        {"workflow_runs": [{"event": "schedule", "created_at": "2026-08-03T09:00:00Z"}]},
        {"workflow_runs": [{"run_number": 1, "created_at": "yesterday"}]},
        {"workflow_runs": [{"run_number": 1}]},
    ],
)
def test_a_listing_that_is_not_the_expected_shape_is_rejected(payload: object) -> None:
    """A parse that degraded to "no runs" would make every API change a false alarm."""
    with pytest.raises(WatchdogInputError):
        parse_runs(payload)


def test_a_run_timestamp_without_a_zone_is_read_as_utc() -> None:
    runs = parse_runs(
        {
            "workflow_runs": [
                {
                    "id": 1,
                    "run_attempt": 1,
                    "run_number": 1,
                    "created_at": "2026-08-03T10:00:00",
                    "updated_at": "2026-08-03T10:00:00",
                    "status": "completed",
                }
            ]
        }
    )

    assert runs[0].created_at == datetime(2026, 8, 3, 10, 0, tzinfo=UTC)


def test_an_empty_check_date_closes_the_window_at_the_current_instant() -> None:
    now = datetime(2026, 8, 3, 14, 31, tzinfo=UTC)

    assert resolve_window_end("", now=now) == now


def test_a_check_date_closes_the_window_at_the_scheduled_firing() -> None:
    assert resolve_window_end("2026-08-01", now=FIRED_AT) == datetime(2026, 8, 1, 16, 0, tzinfo=UTC)


@pytest.mark.parametrize("value", ["2026-8-1", "2026/08/01", "01-08-2026", "today", "2026-13-01"])
def test_a_check_date_that_is_not_an_exact_iso_date_is_rejected(value: str) -> None:
    with pytest.raises(WatchdogInputError):
        resolve_window_end(value, now=FIRED_AT)


@pytest.mark.parametrize("value", ["2026-8-1", "2026/08/01", "bogus"])
def test_the_dispatch_validator_rejects_a_malformed_check_date(value: str) -> None:
    with pytest.raises(WorkflowInputError):
        validate_watchdog_input(check_date=value)


def test_the_dispatch_validator_accepts_the_scheduled_empty_value() -> None:
    validate_watchdog_input(check_date="")
    validate_watchdog_input(check_date="2026-08-01")


def test_a_non_positive_window_is_rejected() -> None:
    with pytest.raises(WatchdogInputError):
        evaluate((), window_end=FIRED_AT, window_hours=0)


# --- message ---------------------------------------------------------------


def test_the_alert_names_the_empty_window_without_guessing_why() -> None:
    verdict = evaluate((), window_end=FIRED_AT, window_hours=DEFAULT_WINDOW_HOURS)

    message = render_alert(verdict, repository="owner/repo", watchdog_run_url="https://run")

    assert "[MISSING]" in message
    assert "runs in window: none" in message
    assert "schedule did not fire" not in message
    assert "**[MISSING] 実行監視（cloud-batch-watchdog）**" in message
    assert (
        "- 監視対象: <https://github.com/owner/repo/actions/workflows/cloud-daily-batch-current.yml>"
        in message.splitlines()
    )
    assert "対象日:" in message
    assert message.endswith("Run: <https://run>")


def test_the_alert_lists_the_runs_that_did_happen_but_did_not_succeed() -> None:
    runs = parse_runs(
        _listing(_run(number=91, created_at=FIRED_AT - timedelta(hours=2), conclusion="failure"))
    )
    verdict = evaluate(runs, window_end=FIRED_AT, window_hours=DEFAULT_WINDOW_HOURS)

    message = render_alert(verdict, repository="owner/repo", watchdog_run_url="https://run")

    assert "#91 schedule failure" in message


@pytest.mark.parametrize("include_target", [True, False])
def test_economic_alert_links_an_observed_incomplete_run_for_its_own_day(include_target) -> None:
    from baibai_jobs.schedule import acquisition_target_date

    # Original economic run #49708119961: 13/15 providers succeeded, so the
    # overall red workflow is evidence of an incomplete run, not no acquisition.
    relevant = {
        **_run(
            number=25,
            created_at=datetime(2026, 12, 16, 3, 13, 9, tzinfo=UTC),
            updated_at=datetime(2026, 12, 16, 3, 22, 6, tzinfo=UTC),
            display_title="economic all all ",
            batch_asof=None,
            conclusion="failure",
        ),
        "id": 49708119961,
    }
    other_day = _run(
        number=26,
        created_at=datetime(2026, 12, 16, 4, 0, tzinfo=UTC),
        display_title="economic all all 2026-12-14",
        event="workflow_dispatch",
        batch_asof=None,
        conclusion="failure",
    )
    instant = datetime(2026, 12, 16, 5, 47, 39, tzinfo=UTC)
    target = acquisition_target_date(instant)
    assert target == date(2026, 12, 15)
    listing = _listing(other_day, relevant) if include_target else _listing(other_day)
    runs = parse_runs(listing, jp_daily=False)
    # Expected-date inference for display must not become a verified as-of.
    assert all(run.target_date is None for run in runs)
    verdict = evaluate(
        runs,
        window_end=instant,
        window_hours=20,
        target_date=target,
    )
    assert verdict.state == STATE_MISSING
    message = render_alert(
        verdict,
        repository="owner/repo",
        watchdog_run_url="https://run",
        workflow="cloud-economic-sources-current.yml",
    )
    assert "[MISSING]" in message
    assert "対象日の成功runなし" in message
    link = "<https://github.com/owner/repo/actions/runs/49708119961>"
    if include_target:
        assert f"対象日向けの不成功run: {link} (failure)" in message
    else:
        assert "対象日向けの不成功run" not in message
    assert "<https://github.com/owner/repo/actions/runs/26>" not in message


# --- CLI -------------------------------------------------------------------


def test_main_sends_nothing_when_the_window_holds_a_successful_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Both instants come from `--check-date`, because the geometry needs both.

    An empty check date closes the window at the wall clock, and the day a run answers
    for is anchored on the batch cron — so a run placed at an offset from `now` lands on
    the wrong side of that anchor for part of every day. Pinning the firing keeps the one
    explicit test window independent of the machine's current clock.
    """
    payload = _listing(_run(created_at=FIRED_AT - timedelta(hours=2)))

    exit_code, transport = _run_main(
        tmp_path, monkeypatch, payload, argv=["--check-date", "2026-08-03"]
    )

    assert exit_code == 0
    assert transport.calls == []
    assert "watchdog: healthy" in capsys.readouterr().out


def test_main_sends_nothing_while_the_days_batch_is_still_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    payload = _listing(
        _run(
            created_at=FIRED_AT - timedelta(minutes=15),
            status="in_progress",
            conclusion="",
        )
    )

    exit_code, transport = _run_main(
        tmp_path, monkeypatch, payload, argv=["--check-date", "2026-08-03"]
    )

    assert exit_code == 0
    assert transport.calls == []
    assert "watchdog: in_flight" in capsys.readouterr().out


@pytest.mark.parametrize("day", ["2026-08-01", "2026-08-02"])
@pytest.mark.parametrize("mode", [None, "--economic", "--market"])
def test_main_alerts_once_on_weekends_when_no_run_succeeded_in_the_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], day, mode
) -> None:
    payload = _listing(_run(created_at=datetime(2026, 7, 30, 9, 0, tzinfo=UTC)))

    exit_code, transport = _run_main(
        tmp_path, monkeypatch, payload, argv=["--check-date", day, *([mode] if mode else [])]
    )

    assert exit_code == 0
    message = _delivered_message(transport)
    assert "[MISSING]" in message
    assert "https://github.com/koumatsumoto/baibai-loop/actions/runs/42/attempts/2" in message
    assert "alert delivered" in capsys.readouterr().out


@pytest.mark.parametrize("mode", [None, "--economic", "--market"])
def test_main_valid_empty_history_still_alerts(tmp_path, monkeypatch, mode):
    code, transport = _run_main(
        tmp_path,
        monkeypatch,
        _listing(),
        argv=["--check-date", "2026-08-03", *([mode] if mode else [])],
    )
    assert code == 0
    assert "[MISSING]" in _delivered_message(transport)


def test_main_fails_when_the_alert_cannot_be_delivered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    exit_code, transport = _run_main(
        tmp_path, monkeypatch, _listing(), webhook="https://example.invalid/hook"
    )

    assert exit_code == 1
    assert transport.calls == []


def test_main_fails_without_alerting_when_the_listing_is_unreadable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    exit_code, transport = _run_main(tmp_path, monkeypatch, {"total_count": 0})

    assert exit_code == 1
    assert transport.calls == []


@pytest.mark.parametrize(
    ("mode", "title"),
    [(None, "daily"), ("--economic", "economic all all"), ("--market", "market-acquisition all")],
)
@pytest.mark.parametrize("malformed", [None, {"display_title": "unselected", "run_number": 2}])
def test_main_rejects_malformed_history_before_filtering(
    tmp_path, monkeypatch, capsys, mode, title, malformed
):
    check = ACQUISITION_CHECK if mode else FIRED_AT
    selected = _run(created_at=check - timedelta(hours=1), display_title=title)
    path = _write_listing(tmp_path, {"workflow_runs": [selected, malformed]})
    transport = FakeTransport()
    monkeypatch.setenv("GITHUB_REPOSITORY", "owner/repo")
    monkeypatch.setenv("DISCORD_WEBHOOK_URL", WEBHOOK)
    code = main(
        [
            "--runs-json",
            str(path),
            "--check-date",
            "2026-08-03",
            "--read-run-results",
            *([mode] if mode else []),
        ],
        transport=transport,
        read_jobs=lambda *_: pytest.fail("invalid history must not reach the result reader"),
    )
    assert code == 1
    assert transport.calls == []
    assert "cannot evaluate the batch window" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("mode", "title"),
    [(None, "daily"), ("--economic", "economic all all"), ("--market", "market-acquisition all")],
)
@pytest.mark.parametrize("status", [None, {}, "  ", "missing"])
def test_main_rejects_invalid_run_status(tmp_path, monkeypatch, capsys, mode, title, status):
    check = ACQUISITION_CHECK if mode else FIRED_AT
    row = _run(created_at=check - timedelta(hours=1), display_title=title, batch_asof=None)
    if status == "missing":
        del row["status"]
    else:
        row["status"] = status
    code, transport = _run_main(
        tmp_path,
        monkeypatch,
        _listing(row),
        argv=["--check-date", "2026-08-03", *([mode] if mode else [])],
    )
    assert code == 1
    assert transport.calls == []
    assert "run status must be a nonempty string" in capsys.readouterr().err


def test_main_preserves_nonempty_future_run_status(tmp_path, monkeypatch, capsys):
    row = _run(
        created_at=ACQUISITION_CHECK - timedelta(hours=1),
        display_title="economic all all",
        status="future_status",
        conclusion="",
        batch_asof=None,
    )
    code, transport = _run_main(
        tmp_path, monkeypatch, _listing(row), argv=["--economic", "--check-date", "2026-08-03"]
    )
    assert code == 0
    assert transport.calls == []
    assert "watchdog: in_flight" in capsys.readouterr().out


def test_main_fails_without_alerting_when_the_listing_file_is_missing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("DISCORD_WEBHOOK_URL", WEBHOOK)
    transport = FakeTransport()

    exit_code = main(["--runs-json", str(tmp_path / "absent.json")], transport=transport)

    assert exit_code == 1
    assert transport.calls == []


# --- workflow contract -----------------------------------------------------


def _watchdog_job() -> dict[str, object]:
    workflow = yaml.load(WATCHDOG_WORKFLOW.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    assert isinstance(workflow, dict)
    jobs = workflow["jobs"]
    assert isinstance(jobs, dict)
    job = jobs["watchdog"]
    assert isinstance(job, dict)
    return job


def test_the_watchdog_reads_run_history_without_write_permission() -> None:
    workflow = yaml.load(WATCHDOG_WORKFLOW.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    assert isinstance(workflow, dict)

    assert workflow["permissions"] == {"contents": "read", "actions": "read"}


def test_the_watchdog_stays_out_of_the_publish_queue_it_watches() -> None:
    """Sharing `cloud-publish` would queue the watchdog behind the run it reports on."""
    workflow = yaml.load(WATCHDOG_WORKFLOW.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    assert isinstance(workflow, dict)

    assert workflow["concurrency"]["group"] == "cloud-batch-watchdog"


def test_the_watchdog_uses_only_checkout_as_an_external_action() -> None:
    steps = _watchdog_job()["steps"]
    assert isinstance(steps, list)

    uses = [str(step.get("uses", "")) for step in steps if isinstance(step, dict)]

    assert [reference for reference in uses if reference] == [
        "actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1"
    ]


def test_the_watchdog_covers_daily_integration_and_acquisition_schedules() -> None:
    workflow = yaml.load(WATCHDOG_WORKFLOW.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    assert isinstance(workflow, dict)
    daily_raw = (ROOT / ".github/workflows/cloud-daily-batch-current.yml").read_text(
        encoding="utf-8"
    )
    daily = yaml.load(daily_raw, Loader=yaml.BaseLoader)
    assert isinstance(daily, dict)

    watchdog_cron = workflow["on"]["schedule"][1]["cron"]
    batch_cron = declared_schedule(daily_raw)[0]["cron"]
    watchdog_minute, watchdog_hour, _, _, watchdog_days = watchdog_cron.split()
    batch_minute, batch_hour, _, _, batch_days = batch_cron.split()

    assert watchdog_days == "*"
    assert batch_days == "*"
    assert "--market" in str(workflow["jobs"]["market"])
    assert "--economic" in str(workflow["jobs"]["economic"])
    assert (int(watchdog_hour), int(watchdog_minute)) > (int(batch_hour), int(batch_minute))


def test_limited_economic_success_cannot_cover_the_all_source_schedule(tmp_path, monkeypatch):
    code, transport = _run_main(
        tmp_path,
        monkeypatch,
        _listing(
            _run(
                created_at=ACQUISITION_CHECK - timedelta(hours=2),
                display_title="economic fred_csv fred-payems",
            )
        ),
        argv=["--economic", "--check-date", "2026-08-03"],
    )
    assert code == 0
    assert (
        "- 監視対象: <https://github.com/koumatsumoto/baibai-loop/actions/workflows/"
        "cloud-economic-sources-current.yml>"
    ) in _delivered_message(transport).splitlines()


@pytest.mark.parametrize(
    ("first", "second_day", "second", "expected"),
    [
        ("success", "2026-08-03", "success", STATE_HEALTHY),
        ("success", "2026-08-02", "skipped", STATE_HEALTHY),
        ("skipped", "2026-08-03", "cancelled", STATE_MISSING),
    ],
)
def test_only_executed_acquisition_receipts_answer_the_day(first, second_day, second, expected):
    runs = parse_runs(
        _listing(_run(created_at=ACQUISITION_CHECK - timedelta(hours=2), batch_asof=None))
    )

    def jobs(*args):
        return {
            "jobs": [
                {
                    "steps": [
                        {
                            "name": "Economic result for " + day,
                            "status": "completed",
                            "conclusion": conclusion,
                        }
                        for day, conclusion in [("2026-08-03", first), (second_day, second)]
                    ]
                }
            ]
        }

    resolved = resolve_run_results(
        runs,
        repository="owner/repo",
        window_end=ACQUISITION_CHECK,
        window_hours=20,
        read_jobs=jobs,
        result_prefix="Economic result for ",
        repeated_source_results=True,
    )
    assert (
        evaluate(
            resolved, window_end=ACQUISITION_CHECK, window_hours=20, target_date=date(2026, 8, 3)
        ).state
        == expected
    )


def test_economic_acquisition_clock_is_independent_of_the_late_integration(tmp_path, monkeypatch):
    from baibai_jobs.schedule import acquisition_target_date

    instant = datetime(2026, 8, 3, 12, tzinfo=UTC)
    assert acquisition_target_date(instant) == date(2026, 8, 3)
    assert batch_target_date(instant) == date(2026, 8, 2)
    code, transport = _run_main(
        tmp_path,
        monkeypatch,
        _listing(
            _run(
                created_at=instant - timedelta(hours=1),
                display_title="economic all all",
            )
        ),
        argv=["--economic", "--check-date", "2026-08-03"],
    )
    assert code == 0
    assert transport.calls == []
    source = yaml.load(
        (ROOT / ".github/workflows/cloud-economic-source-current.yml").read_text(),
        Loader=yaml.BaseLoader,
    )
    assert "publish" not in source["jobs"]
    assert any(
        str(step.get("name", "")).startswith("Economic result for ")
        for step in source["jobs"]["acquire"]["steps"]
    )


def test_market_watchdog_does_not_let_later_edinet_slots_mask_a_missing_market_input_run(
    tmp_path, monkeypatch, capsys
):
    rows = [
        _run(
            number=index,
            created_at=ACQUISITION_CHECK - timedelta(hours=1),
            display_title="market-acquisition " + scope,
            batch_asof=None,
        )
        for index, scope in enumerate(("edinet-metrics", "financial-edinet-facts"), 1)
    ]
    monkeypatch.setenv("DISCORD_WEBHOOK_URL", WEBHOOK)
    monkeypatch.setenv("GITHUB_REPOSITORY", "owner/repo")

    def read_jobs(repo: str, run_id: int, attempt: int) -> object:
        assert (repo, run_id, attempt) in {("owner/repo", index, 1) for index in (1, 2, 3)}
        return {
            "jobs": [
                {"steps": [{"name": "Market source result for 2026-08-03", "status": "completed"}]}
            ]
        }

    args = ["--market", "--read-run-results", "--check-date", "2026-08-03"]

    def run_check() -> tuple[int, FakeTransport]:
        transport = FakeTransport()
        runs_path = _write_listing(tmp_path, _listing(*rows))
        return main(
            ["--runs-json", str(runs_path), *args], transport=transport, read_jobs=read_jobs
        ), transport

    code, transport = run_check()
    assert code == 0
    message = _delivered_message(transport)
    assert (
        "- 監視対象: <https://github.com/owner/repo/actions/workflows/cloud-market-sources.yml>"
        in message.splitlines()
    )
    assert "未確認の取得枠: inputs (2026-08-03)\n" in message
    assert "対象日の成功runなし" not in message
    log = capsys.readouterr().out
    assert "missing alert delivered" in log
    assert "no successful run" not in log
    rows.append(
        _run(
            number=3,
            created_at=ACQUISITION_CHECK - timedelta(hours=2),
            display_title="market-acquisition inputs",
            batch_asof=None,
        )
    )
    code, transport = run_check()
    assert code == 0
    assert transport.calls == []


@pytest.mark.parametrize(
    ("mode", "title"),
    [(None, "daily"), ("--economic", "economic all all"), ("--market", "market-acquisition all")],
)
@pytest.mark.parametrize("offset", [timedelta(days=1), timedelta(hours=-19)])
def test_truncated_historical_window_is_unverified_not_missing(
    tmp_path, monkeypatch, capsys, mode, title, offset
):
    check = ACQUISITION_CHECK if mode else FIRED_AT
    # A first page may be entirely newer than the requested day, or may cut
    # through its window. Neither case proves the omitted part had no success.
    rows = [
        _run(
            number=index + 1,
            created_at=check + offset + timedelta(days=index),
            display_title=title,
            conclusion="success" if offset > timedelta(0) else "failure",
        )
        for index in range(100)
    ]
    payload = {**_listing(*rows), "total_count": 101}
    code, transport = _run_main(
        tmp_path,
        monkeypatch,
        payload,
        argv=["--check-date", "2026-08-03", *([mode] if mode else [])],
    )
    assert code == 1
    assert transport.calls == []
    captured = capsys.readouterr()
    assert "insufficient run history for the requested window" in captured.err
    assert "[MISSING]" not in captured.out


@pytest.mark.parametrize(
    ("mode", "title"),
    [(None, "daily"), ("--economic", "economic all all"), ("--market", "market-acquisition all")],
)
@pytest.mark.parametrize("status", ["completed", "in_progress"])
def test_truncated_history_keeps_confirmed_success_or_in_flight(
    tmp_path, monkeypatch, capsys, mode, title, status
):
    check = ACQUISITION_CHECK if mode else FIRED_AT
    payload = _listing(
        _run(
            created_at=check - timedelta(hours=1),
            display_title=title,
            status=status,
            conclusion="success" if status == "completed" else "",
        )
    )
    payload["total_count"] = 101
    code, transport = _run_main(
        tmp_path,
        monkeypatch,
        payload,
        argv=["--check-date", "2026-08-03", *([mode] if mode else [])],
    )
    assert code == 0
    assert transport.calls == []
    expected = "healthy" if status == "completed" else "in_flight"
    assert f"watchdog: {expected}" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("mode", "title"),
    [
        (None, "daily"),
        ("--economic", "economic fred_csv fred-payems"),
        ("--market", "market-acquisition jpx-earnings"),
    ],
)
def test_history_window_uses_all_listed_runs_before_source_selection(
    tmp_path, monkeypatch, mode, title
):
    check = ACQUISITION_CHECK if mode else FIRED_AT
    payload = _listing(
        _run(
            created_at=check - timedelta(hours=20),
            display_title=title,
            conclusion="failure",
        )
    )
    payload["total_count"] = 101
    code, transport = _run_main(
        tmp_path,
        monkeypatch,
        payload,
        argv=["--check-date", "2026-08-03", *([mode] if mode else [])],
    )
    assert code == 0
    assert "[MISSING]" in _delivered_message(transport)


def test_scheduled_check_keeps_its_existing_missing_notice_with_truncated_history(
    tmp_path, monkeypatch
):
    from baibai_jobs.observability import watchdog

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return FIRED_AT.astimezone(tz)

    monkeypatch.setattr(watchdog, "datetime", Clock)
    payload = _listing(_run(created_at=FIRED_AT - timedelta(hours=1), conclusion="failure"))
    payload["total_count"] = 101
    code, transport = _run_main(tmp_path, monkeypatch, payload)
    assert code == 0
    assert "[MISSING]" in _delivered_message(transport)


@pytest.mark.parametrize("status", ["queued", "in_progress", "completed"])
@pytest.mark.parametrize("title", [US_ONLY_RUN_TITLE, "receipt-storage-cutover"])
def test_non_daily_dispatch_cannot_cover_a_missing_jp_day(tmp_path, monkeypatch, status, title):
    def unexpected_jobs(*args, **kwargs):
        pytest.fail("non-daily dispatch is not a JP attempt")

    monkeypatch.setattr("baibai_jobs.observability.watchdog.subprocess.run", unexpected_jobs)
    row = _run(
        created_at=FIRED_AT - timedelta(hours=1),
        event="workflow_dispatch",
        display_title=title,
        status=status,
        batch_asof=None,
    )
    code, transport = _run_main(
        tmp_path,
        monkeypatch,
        _listing(row),
        argv=["--check-date", "2026-08-03", "--read-run-results"],
    )
    assert code == 0
    assert "[MISSING]" in _delivered_message(transport)


def test_historical_window_can_use_an_old_us_only_run_to_bound_the_unfiltered_page(
    tmp_path, monkeypatch
):
    row = _run(
        created_at=FIRED_AT - timedelta(hours=DEFAULT_WINDOW_HOURS + 1),
        event="workflow_dispatch",
        display_title=US_ONLY_RUN_TITLE,
        batch_asof=None,
    )
    history = _listing(row)
    history["total_count"] = 101
    code, transport = _run_main(tmp_path, monkeypatch, history, argv=["--check-date", "2026-08-03"])
    assert code == 0
    assert "[MISSING]" in _delivered_message(transport)


def test_failed_jp_daily_job_still_alerts_after_reading_the_attempt(tmp_path, monkeypatch):
    calls = []

    def attempt_jobs(argv, **_options):
        calls.append(argv)
        return SimpleNamespace(
            stdout=json.dumps(
                {
                    "jobs": [
                        {
                            "name": "daily",
                            "status": "completed",
                            "conclusion": "failure",
                            "steps": [],
                        }
                    ]
                }
            )
        )

    monkeypatch.setattr("baibai_jobs.observability.watchdog.subprocess.run", attempt_jobs)
    payload = _listing(
        _run(
            number=71,
            attempt=2,
            created_at=FIRED_AT - timedelta(hours=1),
            conclusion="failure",
            batch_asof=None,
        )
    )
    code, transport = _run_main(
        tmp_path, monkeypatch, payload, argv=["--check-date", "2026-08-03", "--read-run-results"]
    )
    assert code == 0
    assert calls == [
        [
            "gh",
            "api",
            "repos/koumatsumoto/baibai-loop/actions/runs/71/attempts/2/jobs?per_page=100",
        ]
    ]
    message = _delivered_message(transport)
    assert "[MISSING]" in message
    assert "2026-08-03" in message
    assert "#71" in message


@pytest.mark.parametrize(
    ("case", "expected"),
    [
        ("portfolio-only", STATE_HEALTHY),
        ("machine-failed", STATE_MISSING),
        ("seal-skipped", STATE_MISSING),
        ("lease-failed", STATE_MISSING),
        ("notice-failed", STATE_MISSING),
        ("notice-skipped", STATE_MISSING),
        ("wrong-day", STATE_MISSING),
        ("duplicate-notice", STATE_MISSING),
        ("unrelated-failure", STATE_MISSING),
        ("duplicated-machine-step", STATE_MISSING),
        ("outside-window", STATE_MISSING),
        ("no-daily-completion-time", STATE_MISSING),
    ],
)
def test_watchdog_distinguishes_published_machine_from_portfolio_only_failure(case, expected):
    # 50659776593: the 12/20 release was visible, but the subsequent
    # watchdog sent a missing alert after the independent portfolio step failed.
    opened = datetime(2026, 12, 20, 17, 56, 22, tzinfo=UTC)
    finished = datetime(2026, 12, 20, 18, 59, 20, tzinfo=UTC)
    check = datetime(2026, 12, 20, 19, 46, 46, tzinfo=UTC)
    machine = "Generate models and candidates, then publish one current Machine and Lake release"
    seal = "Seal canonical market handoffs"
    portfolio = "Publish retained portfolio views"
    lease = "Release publication lease"
    notice = RESULT_STEP_PREFIX + ("2026-12-19" if case == "wrong-day" else "2026-12-20")
    if case == "portfolio-only":
        workflow = yaml.safe_load(
            (ROOT / ".github/workflows/cloud-daily-batch-current.yml").read_text()
        )
        names = {step.get("name") for step in workflow["jobs"]["daily"]["steps"]}
        assert {machine, seal, portfolio, lease} <= names
        assert any(isinstance(name, str) and name.startswith(RESULT_STEP_PREFIX) for name in names)
    results = {
        machine: "failure" if case == "machine-failed" else "success",
        seal: "skipped" if case == "seal-skipped" else "success",
        portfolio: "failure",
        lease: "failure" if case == "lease-failed" else "success",
        notice: {"notice-failed": "failure", "notice-skipped": "skipped"}.get(case, "success"),
        "Verify explicitly requested EDINET metric acceptance before core publication": "skipped",
        "Post Run actions/checkout": "success",
    }
    if case == "unrelated-failure":
        results["Other failure"] = "failure"
    steps = [
        {"name": name, "status": "completed", "conclusion": result}
        for name, result in results.items()
    ]
    if case == "duplicate-notice":
        steps.append(
            {
                "name": RESULT_STEP_PREFIX + "2026-12-19",
                "status": "completed",
                "conclusion": "success",
            }
        )
    if case == "duplicated-machine-step":
        steps.append(steps[0].copy())
    job = {
        "name": "daily",
        "status": "completed",
        "conclusion": "failure",
        "completed_at": (
            None
            if case == "no-daily-completion-time"
            else (
                check + timedelta(seconds=1) if case == "outside-window" else finished
            ).isoformat()
        ),
        "steps": steps,
    }
    failed_run = _run(
        number=50659776593,
        created_at=opened,
        updated_at=finished,
        conclusion="failure",
        batch_asof=None,
        display_title="daily",
    )
    runs = resolve_run_results(
        parse_runs(_listing(failed_run)),
        repository="owner/repo",
        window_end=check,
        window_hours=20,
        read_jobs=lambda *_: {"jobs": [job]},
        result_job="daily",
    )
    verdict = evaluate(runs, window_end=check, window_hours=20)
    assert verdict.state == expected
    assert runs[0].succeeded is False


@pytest.mark.parametrize(
    ("attempt2_result", "verdict", "read_attempts"),
    [
        ("success", STATE_HEALTHY, [2]),
        ("failure", STATE_MISSING, [2]),
        (None, STATE_HEALTHY, [2, 1]),
    ],
)
def test_jp_job_verdict_is_independent_of_us_failure_and_selective_retry(
    attempt2_result, verdict, read_attempts
):
    runs = parse_runs(
        _listing(
            _run(
                created_at=FIRED_AT - timedelta(hours=2),
                conclusion="failure",
                attempt=2,
                batch_asof=None,
            ),
        )
    )
    called = []

    def read_jobs(_repository, _run_id, attempt):
        called.append(attempt)
        us = {
            "name": "us-market",
            "status": "completed",
            "conclusion": "failure",
            "steps": [
                {"name": RESULT_STEP_PREFIX + "2026-08-01", "status": "completed"},
            ],
        }
        result = "success" if attempt == 1 else attempt2_result
        if result is None:
            return {"jobs": [us]}
        jp = {
            "name": "daily",
            "status": "completed",
            "conclusion": result,
            "steps": _jobs("2026-08-03")["jobs"][0]["steps"],
        }
        return {"jobs": [jp, us]}

    resolved = resolve_run_results(
        runs,
        repository="owner/repo",
        window_end=FIRED_AT,
        window_hours=20,
        read_jobs=read_jobs,
        result_job="daily",
    )
    assert evaluate(resolved, window_end=FIRED_AT, window_hours=20).state == verdict
    assert called == read_attempts


def test_watchdog_command_checks_jp_terminal_job_not_workflow_conclusion(tmp_path, monkeypatch):
    monkeypatch.setenv("GITHUB_REPOSITORY", "owner/repo")
    path = _write_listing(
        tmp_path,
        _listing(
            _run(
                created_at=FIRED_AT - timedelta(hours=1),
                conclusion="failure",
                batch_asof=None,
            )
        ),
    )
    transport = FakeTransport()
    payload = _jobs("2026-08-03")
    payload["jobs"][0].update(name="daily", status="completed", conclusion="success")
    payload["jobs"].append(
        {"name": "us-market", "status": "completed", "conclusion": "failure", "steps": []}
    )
    assert (
        main(
            ["--runs-json", str(path), "--check-date", "2026-08-03", "--read-run-results"],
            transport=transport,
            read_jobs=lambda *_: payload,
        )
        == 0
    )
    assert transport.calls == []


@pytest.mark.parametrize(
    ("jp_asof", "jp_finished", "alerting"),
    [
        ("2026-08-03", FIRED_AT - timedelta(minutes=15), False),
        ("2026-08-03", FIRED_AT + timedelta(minutes=10), True),
        ("2026-08-02", FIRED_AT - timedelta(minutes=15), True),
    ],
)
def test_watchdog_historical_jp_completion_is_independent_of_later_us_finish(
    tmp_path, monkeypatch, jp_asof, jp_finished, alerting
):
    monkeypatch.setenv("GITHUB_REPOSITORY", "owner/repo")
    monkeypatch.setenv("DISCORD_WEBHOOK_URL", WEBHOOK)
    path = _write_listing(
        tmp_path,
        _listing(
            _run(
                created_at=FIRED_AT - timedelta(hours=1),
                updated_at=FIRED_AT + timedelta(minutes=15),
                conclusion="failure",
                batch_asof=None,
            )
        ),
    )
    transport = FakeTransport()
    payload = _jobs(jp_asof)
    payload["jobs"][0].update(
        name="daily", status="completed", conclusion="success", completed_at=jp_finished.isoformat()
    )
    payload["jobs"].append(
        {
            "name": "us-market",
            "status": "completed",
            "conclusion": "failure",
            "completed_at": (FIRED_AT + timedelta(minutes=15)).isoformat(),
            "steps": [],
        }
    )
    assert (
        main(
            ["--runs-json", str(path), "--check-date", "2026-08-03", "--read-run-results"],
            transport=transport,
            read_jobs=lambda *_: payload,
        )
        == 0
    )
    if alerting:
        assert "[MISSING]" in _delivered_message(transport)
    else:
        assert transport.calls == []


@pytest.mark.parametrize(
    ("job_status", "jp_conclusion", "finish_offset", "verdict"),
    [
        ("completed", "success", -1, STATE_HEALTHY),
        ("completed", "failure", -1, STATE_MISSING),
        ("in_progress", None, None, STATE_IN_FLIGHT),
        ("completed", "success", 1, STATE_IN_FLIGHT),
    ],
)
def test_us_still_running_does_not_mask_jp_terminal_result_at_the_check_time(
    job_status, jp_conclusion, finish_offset, verdict
):
    runs = parse_runs(
        _listing(
            _run(
                created_at=FIRED_AT - timedelta(hours=2),
                updated_at=FIRED_AT - timedelta(minutes=30),
                status="in_progress",
                conclusion=None,
                batch_asof=None,
            ),
        )
    )
    job = {
        "name": "daily",
        "status": job_status,
        "conclusion": jp_conclusion,
        "completed_at": None
        if finish_offset is None
        else (FIRED_AT + timedelta(minutes=finish_offset)).isoformat(),
        "steps": _jobs("2026-08-03")["jobs"][0]["steps"],
    }
    us = {"name": "us-market", "status": "in_progress", "conclusion": None, "steps": []}
    resolved = resolve_run_results(
        runs,
        repository="owner/repo",
        window_end=FIRED_AT,
        window_hours=20,
        read_jobs=lambda *_: {"jobs": [job, us]},
        result_job="daily",
    )
    assert evaluate(resolved, window_end=FIRED_AT, window_hours=20).state == verdict


@pytest.mark.parametrize(
    ("active_jobs", "verdict", "calls"),
    [
        ([], STATE_IN_FLIGHT, [2]),
        (["us-market"], STATE_HEALTHY, [2, 1]),
        (["us-market", "retirement / check"], STATE_IN_FLIGHT, [2]),
    ],
)
def test_in_progress_us_only_retry_preserves_the_previous_jp_job(active_jobs, verdict, calls):
    runs = parse_runs(
        _listing(
            _run(
                created_at=FIRED_AT - timedelta(hours=2),
                updated_at=FIRED_AT - timedelta(minutes=30),
                status="in_progress",
                conclusion=None,
                attempt=2,
                batch_asof=None,
            ),
        )
    )
    attempts = []

    def read_jobs(_repo, _id, attempt):
        attempts.append(attempt)
        if attempt == 2:
            return {"jobs": [{"name": name, "status": "in_progress"} for name in active_jobs]}
        return {
            "jobs": [
                {
                    "name": "daily",
                    "status": "completed",
                    "conclusion": "success",
                    "completed_at": (FIRED_AT - timedelta(hours=1)).isoformat(),
                    "steps": _jobs("2026-08-03")["jobs"][0]["steps"],
                }
            ]
        }

    resolved = resolve_run_results(
        runs,
        repository="owner/repo",
        window_end=FIRED_AT,
        window_hours=20,
        read_jobs=read_jobs,
        result_job="daily",
    )
    assert evaluate(resolved, window_end=FIRED_AT, window_hours=20).state == verdict
    assert attempts == calls
