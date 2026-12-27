"""市場・経済取得と共通統合の実行欠落を、対象日とrun結果から通知する。

各jobの通知だけでは起動しなかった実行を検出できないため、gh APIの履歴を読む。
確認範囲に対象日の成功も進行中runもなければ同じ#batch-runsへ通知する。
dailyの既知対象日で長時間queuedのままなら、起動欠落とは別に待機遅延を通知する。
成功と進行中は区別し、遅延・欠落の原因や通知配送の成功を推定しない。
取得・再実行・公開は行わず、healthy/in_flight時は重複した正常通知を送らない。

runnerのsystem python3でuvなしに動くよう、標準libraryだけで3.13+構文を使わない。
"""

from __future__ import annotations

import argparse
import json
import os

# fixed read-only gh API command
import subprocess  # nosec B404
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from baibai_jobs.observability.discord import (
    DEFAULT_TIMEOUT_SECONDS,
    WEBHOOK_ENV_VAR,
    Transport,
    _urllib_transport,
    deliver,
    render_run_notice,
    run_url,
    sanitize_one_line,
)
from baibai_jobs.schedule import (
    MARKET_SCOPE_TIMES,
    acquisition_target_date,
    batch_target_date,
    integration_target_date,
)

WATCHED_WORKFLOW = "cloud-daily-batch-current.yml"
RUNS_SHOWN = 5

# The watchdog's own cron, in UTC. `--check-date` evaluates the window a scheduled
# firing on that date would have used, which is what makes a past day reproducible.
SCHEDULED_FIRE_TIME = time(16, 0, tzinfo=UTC)
ACQUISITION_WATCHDOG_FIRE_TIME = time(12, 0, tzinfo=UTC)

# Bound the run-history window; a matching reported target date, not recency
# alone, decides whether a successful run answers the scheduled day.
DEFAULT_WINDOW_HOURS = 20
# Queue age, not execution time: a long wait can precede a healthy full-length job.
# Use the daily job's existing 210-minute budget without adding a new grace period.
DAILY_QUEUED_ALERT_AFTER = timedelta(minutes=210)

# In-flight runs use explicit recovery inputs or the original run clock.
# Success is bound to the notice as-of carried by the actual terminal step result.
RESULT_STEP_PREFIX = "Notify Discord #batch-runs for "
_PORTFOLIO_STEP = "Publish retained portfolio views"
_MACHINE_PUBLICATION_STEPS = (
    "Generate models and candidates, then publish one current Machine and Lake release",
    "Seal canonical market handoffs",
    "Release publication lease",
)
US_ONLY_RUN_TITLE = "us-market-only"
# Retained run history still includes the retired one-time storage operation.
RECEIPT_STORAGE_CUTOVER_TITLE = "receipt-storage-cutover"


class WatchdogInputError(ValueError):
    """The run listing does not satisfy the shape this adapter reads."""


def run_target_date(*, event: str, display_title: str, created_at: datetime) -> date | None:
    """Infer the intended date from the title and original run clock, not the result."""

    if event == "workflow_dispatch":
        match display_title.split():
            case ["daily", day] | ["economic", _, _, day] | ["market-acquisition", _, day]:
                try:
                    return date.fromisoformat(day)
                except ValueError:
                    return None
            case ["daily"] | ["economic", _, _] | ["market-acquisition", _]:
                return created_at.astimezone(ZoneInfo("Asia/Tokyo")).date()
        return None
    if event == "schedule":
        match display_title.split():
            case ["daily"] | ["cloud-daily-batch"]:
                return integration_target_date(created_at, scheduled=True)
            case ["economic", "all", "all"]:
                return acquisition_target_date(created_at)
            case ["market-acquisition", scope] if scope in MARKET_SCOPE_TIMES:
                return acquisition_target_date(created_at, MARKET_SCOPE_TIMES[scope])
    return None


@dataclass(frozen=True, slots=True)
class WorkflowRun:
    """One watched workflow run, with its reported target separate from its title."""

    run_number: int
    event: str
    status: str
    conclusion: str
    created_at: datetime
    updated_at: datetime
    target_date: date | None
    run_id: int
    run_attempt: int
    display_title: str = ""
    published_with_portfolio_failure: bool = False

    @property
    def succeeded(self) -> bool:
        return self.status == "completed" and self.conclusion == "success"

    @property
    def in_flight(self) -> bool:
        return self.status != "completed"

    @property
    def notice_target_date(self) -> date | None:
        # The intended date may identify a failed launch but is not a verified as-of.
        return self.target_date or run_target_date(
            event=self.event, display_title=self.display_title, created_at=self.created_at
        )

    def describe(self) -> str:
        state = self.conclusion or self.status
        target = self.target_date.isoformat() if self.target_date is not None else "unnamed day"
        return (
            f"#{self.run_number} {sanitize_one_line(self.event)} "
            f"{sanitize_one_line(state)} {self.updated_at.isoformat()} for {target}"
        )


STATE_HEALTHY = "healthy"
STATE_IN_FLIGHT = "in_flight"
STATE_MISSING = "missing"
STATE_DELAYED = "delayed"


@dataclass(frozen=True, slots=True)
class Verdict:
    """What the window holds, and therefore whether the batch is missing.

    ``in_flight`` is separate from ``missing``: a late-started batch is not absent.
    This observation does not prove eventual completion or notification delivery;
    cancellation, timeout or transport failure can prevent a terminal notice.
    Treating every running batch as missing would create false alarms whenever
    the schedule queue delays integration past the watchdog.
    """

    state: str
    check_date: date
    window_start: datetime
    window_end: datetime
    runs_in_window: tuple[WorkflowRun, ...]
    delayed_runs: tuple[WorkflowRun, ...] = ()

    @property
    def alerting(self) -> bool:
        return self.state in {STATE_MISSING, STATE_DELAYED}


def _parse_instant(value: object, *, field: str) -> datetime:
    if not isinstance(value, str):
        raise WatchdogInputError(f"run {field} must be a string")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise WatchdogInputError(f"run {field} is not an ISO instant") from exc
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def parse_runs(payload: object, *, jp_daily: bool = False) -> tuple[WorkflowRun, ...]:
    """Read the ``workflow_runs`` array of a ``gh api`` listing.

    A malformed listing raises rather than returning an empty tuple: "no runs" is
    the alert condition, so a parse that silently degrades to it would turn every
    API shape change into a false alarm.
    """
    if not isinstance(payload, Mapping):
        raise WatchdogInputError("run listing must be a JSON object")
    raw_runs = payload.get("workflow_runs")
    if not isinstance(raw_runs, Sequence) or isinstance(raw_runs, (str, bytes)):
        raise WatchdogInputError("run listing must carry a workflow_runs array")
    runs: list[WorkflowRun] = []
    for entry in raw_runs:
        if not isinstance(entry, Mapping):
            raise WatchdogInputError("each workflow run must be a JSON object")
        run_number = entry.get("run_number")
        if not isinstance(run_number, int) or isinstance(run_number, bool):
            raise WatchdogInputError("run run_number must be an integer")
        event = str(entry.get("event", "unknown"))
        # These explicit dispatches never run ordinary JP daily, even before jobs appear.
        if (
            jp_daily
            and event == "workflow_dispatch"
            and entry.get("display_title") in (US_ONLY_RUN_TITLE, RECEIPT_STORAGE_CUTOVER_TITLE)
        ):
            continue
        created_at = _parse_instant(entry.get("created_at"), field="created_at")
        updated_at = _parse_instant(entry.get("updated_at"), field="updated_at")
        status = str(entry.get("status", "unknown"))
        display_title = str(entry.get("display_title") or "")
        target = None
        actual = entry.get("batch_asof")
        if actual is not None:
            if not isinstance(actual, str):
                raise WatchdogInputError("batch as-of must be a YYYY-MM-DD string")
            try:
                target = date.fromisoformat(actual)
                if target.isoformat() != actual:
                    raise ValueError
            except ValueError as exc:
                raise WatchdogInputError("batch as-of must be a YYYY-MM-DD string") from exc
        elif status != "completed":
            target = run_target_date(
                event=event,
                display_title=display_title,
                created_at=created_at,
            )
        run_id, attempt = entry.get("id"), entry.get("run_attempt")
        if type(run_id) is not int or run_id <= 0 or type(attempt) is not int or attempt <= 0:
            raise WatchdogInputError("run id and attempt must be positive integers")
        runs.append(
            WorkflowRun(
                run_number=run_number,
                event=event,
                status=status,
                conclusion=str(entry.get("conclusion") or ""),
                created_at=created_at,
                updated_at=updated_at,
                target_date=target,
                run_id=run_id,
                run_attempt=attempt,
                display_title=display_title,
            )
        )
    return tuple(runs)


JobsReader = Callable[[str, int, int], object]


def _read_attempt_jobs(repository: str, run_id: int, attempt: int) -> object:
    """Read step results from the listed attempt, never from another rerun."""
    try:
        # fixed gh read with validated integer ids
        result = subprocess.run(  # nosec B603 B607
            [
                "gh",
                "api",
                f"repos/{repository}/actions/runs/{run_id}/attempts/{attempt}/jobs?per_page=100",
            ],
            capture_output=True,
            text=True,
            check=True,
            timeout=30,
        )
        return json.loads(result.stdout)
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        raise WatchdogInputError("cannot read daily attempt results") from exc


def _result_jobs(
    run: WorkflowRun, *, repository: str, read_jobs: JobsReader, result_job: str | None
) -> list[Mapping[str, object]]:
    for attempt in range(run.run_attempt, 0, -1):
        payload = read_jobs(repository, run.run_id, attempt)
        if not isinstance(payload, Mapping) or not isinstance(jobs := payload.get("jobs"), list):
            raise WatchdogInputError("attempt results must carry a jobs array")
        if not all(isinstance(job, Mapping) for job in jobs):
            raise WatchdogInputError("attempt job must be an object")
        if result_job is None:
            return jobs
        matches = [job for job in jobs if job.get("name") == result_job]
        if len(matches) > 1:
            raise WatchdogInputError("attempt contains more than one matching result job")
        if matches:
            return matches
        # Re-run failed jobs may run only US. An active attempt with no jobs yet
        # or its JP prerequisite present might still start a new JP daily.
        if (
            run.in_flight
            and attempt == run.run_attempt
            and (not jobs or any(job.get("name") != "us-market" for job in jobs))
        ):
            break
    return []


def _only_portfolio_failed(steps: object) -> bool:
    """Prove the core was published without making the workflow successful."""
    if not isinstance(steps, list):
        return False
    conclusions: dict[str, object] = {}
    for step in steps:
        if not isinstance(step, Mapping):
            return False
        name, conclusion = step.get("name"), step.get("conclusion")
        if (
            not isinstance(name, str)
            or name in conclusions
            or step.get("status") != "completed"
            or conclusion not in ("success", "failure", "skipped")
        ):
            return False
        conclusions[name] = conclusion
    return {name for name, conclusion in conclusions.items() if conclusion == "failure"} == {
        _PORTFOLIO_STEP
    } and all(conclusions.get(name) == "success" for name in _MACHINE_PUBLICATION_STEPS)


def resolve_run_results(
    runs: Sequence[WorkflowRun],
    *,
    repository: str,
    window_end: datetime,
    window_hours: int,
    read_jobs: JobsReader,
    result_prefix: str = RESULT_STEP_PREFIX,
    repeated_source_results: bool = False,
    result_job: str | None = None,
) -> tuple[WorkflowRun, ...]:
    """Use the named job's own result, or the aggregate for acquisition workflows."""
    window_start = window_end - timedelta(hours=window_hours)
    resolved: list[WorkflowRun] = []
    for run in runs:
        # A sibling can update the workflow after the check without changing JP completion.
        if (
            run.updated_at < window_start
            or (result_job is None and (not run.succeeded or run.updated_at > window_end))
            or (result_job is not None and run.created_at > window_end)
        ):
            resolved.append(run)
            continue
        jobs = _result_jobs(run, repository=repository, read_jobs=read_jobs, result_job=result_job)
        portfolio_only = False
        if result_job is not None:
            job = jobs[0] if jobs else {}
            status = str(job.get("status") or run.status)
            finished = job.get("completed_at")
            if status != "completed" or (run.in_flight and finished is None):
                status = run.status if status == "completed" else status
                resolved.append(replace(run, status=status, conclusion=""))
                continue
            updated = (
                run.updated_at
                if finished is None
                else _parse_instant(finished, field="finished at")
            )
            # Looking at a past check must not borrow a JP result completed afterwards.
            if updated > window_end:
                resolved.append(replace(run, conclusion=""))
                continue
            run = replace(
                run, status=status, conclusion=str(job.get("conclusion") or ""), updated_at=updated
            )
            portfolio_only = (
                result_job == "daily"
                and finished is not None
                and run.conclusion == "failure"
                and _only_portfolio_failed(job.get("steps"))
            )
            if not (run.succeeded or portfolio_only) or run.updated_at < window_start:
                resolved.append(run)
                continue
        targets: list[date] = []
        unexecuted_receipt = False
        for job in jobs:
            if not isinstance(steps := job.get("steps"), list):
                raise WatchdogInputError("attempt job must carry a steps array")
            for step in steps:
                if not isinstance(step, Mapping):
                    raise WatchdogInputError("attempt step must be an object")
                name = str(step.get("name") or "")
                if (
                    name.startswith(result_prefix)
                    and step.get("status") == "completed"
                    and (not portfolio_only or step.get("conclusion") == "success")
                ):
                    value = name[len(result_prefix) :]
                    try:
                        target = date.fromisoformat(value)
                        if target.isoformat() != value:
                            raise ValueError
                        if repeated_source_results and step.get("conclusion") in (
                            "skipped",
                            "cancelled",
                        ):
                            unexecuted_receipt = True
                        else:
                            targets.append(target)
                    except ValueError:
                        pass
        if repeated_source_results:
            if unexecuted_receipt and not targets:
                resolved.append(replace(run, target_date=None))
                continue
            targets = sorted(set(targets))
        if len(targets) != 1:
            if portfolio_only:
                resolved.append(run)
                continue
            raise WatchdogInputError("successful daily attempt has no unique reported as-of")
        resolved.append(
            replace(run, target_date=targets[0], published_with_portfolio_failure=portfolio_only)
        )
    return tuple(resolved)


def evaluate(
    runs: Sequence[WorkflowRun],
    *,
    window_end: datetime,
    window_hours: int,
    target_date: date | None = None,
    queued_delay_after: timedelta | None = None,
) -> Verdict:
    """Decide whether the window holds a completed, successful run."""
    if window_hours <= 0:
        raise WatchdogInputError("window hours must be positive")
    window_start = window_end - timedelta(hours=window_hours)
    in_window = tuple(
        sorted(
            (run for run in runs if window_start <= run.updated_at <= window_end),
            key=lambda run: run.updated_at,
        )
    )
    check_date = target_date or batch_target_date(window_end)
    # A recovery dispatch for an earlier day says nothing about this one. Reading the
    # window as a set of runs rather than as a set of answered days is what let a
    # past-dated success — the shape that actually occurred on 2026-08-18 — cover a
    # missing batch. The same filter applies to a run still in flight for the same
    # reason: it will report an outcome about its own day, not about this one.
    answering = tuple(run for run in in_window if run.target_date == check_date)
    delayed = tuple(
        run
        for run in answering
        if queued_delay_after is not None
        and run.status == "queued"
        # Reruns keep the original run clock, not this attempt's queue start.
        and run.run_attempt == 1
        and window_end - run.created_at > queued_delay_after
    )
    if any(run.succeeded or run.published_with_portfolio_failure for run in answering):
        state = STATE_HEALTHY
    elif delayed:
        state = STATE_DELAYED
    elif any(run.in_flight and run.target_date in {None, check_date} for run in in_window):
        state = STATE_IN_FLIGHT
    else:
        state = STATE_MISSING
    return Verdict(
        state=state,
        check_date=check_date,
        window_start=window_start,
        window_end=window_end,
        runs_in_window=in_window,
        delayed_runs=delayed if state == STATE_DELAYED else (),
    )


def render_alert(
    verdict: Verdict,
    *,
    repository: str,
    watchdog_run_url: str,
    workflow: str = WATCHED_WORKFLOW,
    missing_market_slots: tuple[tuple[str, date], ...] = (),
) -> str:
    """Render the bounded alert message for a window with no successful run."""
    repo = sanitize_one_line(repository)
    if missing_market_slots:
        slots = ", ".join(f"{scope} ({day.isoformat()})" for scope, day in missing_market_slots)
        summary = f"未確認の取得枠: {slots}"
    else:
        window_hours = int((verdict.window_end - verdict.window_start).total_seconds() // 3600)
        summary = f"直近{window_hours}時間の確認範囲に対象日の成功runなし"
    lines = [
        f"監視対象: <https://github.com/{repo}/actions/workflows/{sanitize_one_line(workflow)}>",
        summary,
        f"window: {verdict.window_start.isoformat()} .. {verdict.window_end.isoformat()}",
    ]
    if verdict.state == STATE_DELAYED:
        lines.append("queuedの待機が210分を超過。実行停止や遅延原因は未確認")
        for run in verdict.delayed_runs[:RUNS_SHOWN]:
            minutes = int((verdict.window_end - run.created_at).total_seconds() // 60)
            lines.append(
                f"#{run.run_number} queued age={minutes}min: "
                f"https://github.com/{repo}/actions/runs/{run.run_id}"
            )
    if verdict.state == STATE_MISSING and not missing_market_slots:
        # Point to the launch that did happen, without inferring source freshness.
        terminal = next(
            (
                run
                for run in reversed(verdict.runs_in_window)
                if run.status == "completed"
                and run.conclusion in {"failure", "cancelled", "timed_out"}
                and run.notice_target_date == verdict.check_date
            ),
            None,
        )
        if terminal is not None:
            lines.append(
                "対象日向けの不成功run: "
                f"<https://github.com/{repo}/actions/runs/{terminal.run_id}> "
                f"({terminal.conclusion})"
            )
    if verdict.runs_in_window:
        lines.append("runs in window:")
        lines.extend(run.describe() for run in verdict.runs_in_window[:RUNS_SHOWN])
        if len(verdict.runs_in_window) > RUNS_SHOWN:
            lines.append(f"+{len(verdict.runs_in_window) - RUNS_SHOWN} more")
    else:
        lines.append("runs in window: none")
    return render_run_notice(
        label="[DELAYED]" if verdict.state == STATE_DELAYED else "[MISSING]",
        batch="実行監視（cloud-batch-watchdog）",
        asof=verdict.check_date.isoformat(),
        details=lines,
        url=watchdog_run_url,
    )


def resolve_window_end(
    check_date: str, *, now: datetime, fire_time: time = SCHEDULED_FIRE_TIME
) -> datetime:
    """Return the instant the window closes at.

    Without ``--check-date`` the window closes now, so a delayed firing still sees
    the run it was waiting for. With one, it closes at the scheduled firing time on
    that date, which is what makes a past day reproducible from the same listing.
    """
    if not check_date:
        return now
    try:
        parsed = date.fromisoformat(check_date)
    except ValueError as exc:
        raise WatchdogInputError("check date must use YYYY-MM-DD") from exc
    if parsed.isoformat() != check_date:
        raise WatchdogInputError("check date must use YYYY-MM-DD")
    return datetime.combine(parsed, fire_time)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="batch_watchdog",
        description=("alert Discord #batch-runs when no cloud-daily-batch run succeeded recently"),
    )
    parser.add_argument("--runs-json", type=Path, required=True)
    parser.add_argument("--check-date", type=str, default="")
    parser.add_argument("--window-hours", type=int, default=DEFAULT_WINDOW_HOURS)
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT_SECONDS)
    parser.add_argument("--read-run-results", action="store_true")
    parser.add_argument("--economic", action="store_true")
    parser.add_argument("--market", action="store_true")
    return parser


def _require_historical_window(payload: object, *, window_start: datetime) -> None:
    """A truncated first page cannot establish absence beyond its history."""
    if not isinstance(payload, Mapping):
        return  # The normal parser reports malformed listings.
    entries, total = payload.get("workflow_runs"), payload.get("total_count")
    if not isinstance(entries, list) or type(total) is not int or total <= len(entries):
        return
    runs = parse_runs(payload)
    if not runs or min(run.created_at for run in runs) > window_start:
        raise WatchdogInputError(
            "insufficient run history for the requested window; "
            "the truncated listing does not reach its start"
        )


def main(
    argv: list[str] | None = None,
    *,
    transport: Transport = _urllib_transport,
    read_jobs: JobsReader = _read_attempt_jobs,
) -> int:
    args = build_parser().parse_args(argv)
    env = os.environ
    try:
        payload = json.loads(args.runs_json.read_text(encoding="utf-8"))
        history = payload.copy() if isinstance(payload, dict) else payload
        window_end = resolve_window_end(
            args.check_date,
            now=datetime.now(UTC),
            fire_time=ACQUISITION_WATCHDOG_FIRE_TIME
            if args.economic or args.market
            else SCHEDULED_FIRE_TIME,
        )
        if args.economic:
            if not isinstance(payload, dict) or not isinstance(payload.get("workflow_runs"), list):
                raise WatchdogInputError("run listing must carry a workflow_runs array")
            # A limited successful rerun cannot stand in for all scheduled providers.
            payload["workflow_runs"] = [
                row
                for row in payload["workflow_runs"]
                if isinstance(row, dict)
                and str(row.get("display_title", "")).startswith("economic all all")
            ]
        scopes = {}
        if args.market:
            if not isinstance(payload, dict) or not isinstance(payload.get("workflow_runs"), list):
                raise WatchdogInputError("market run listing is missing")
            retained = []
            for row in payload["workflow_runs"]:
                title = str(row.get("display_title", ""))
                for scope in (*MARKET_SCOPE_TIMES, "all"):
                    if title.startswith("market-acquisition " + scope):
                        scopes[row["id"]] = scope
                        retained.append(row)
                        break
            payload["workflow_runs"] = retained
        runs = parse_runs(payload, jp_daily=not (args.economic or args.market))
        if args.read_run_results:
            runs = resolve_run_results(
                runs,
                repository=env["GITHUB_REPOSITORY"],
                window_end=window_end,
                window_hours=args.window_hours,
                read_jobs=read_jobs,
                result_prefix="Economic result for "
                if args.economic
                else "Market source result for "
                if args.market
                else RESULT_STEP_PREFIX,
                repeated_source_results=args.economic or args.market,
                result_job=None if args.economic or args.market else "daily",
            )
        verdict = evaluate(
            runs,
            window_end=window_end,
            window_hours=args.window_hours,
            target_date=acquisition_target_date(window_end)
            if args.economic or args.market
            else None,
            queued_delay_after=None if args.economic or args.market else DAILY_QUEUED_ALERT_AFTER,
        )
        missing_market_slots: tuple[tuple[str, date], ...] = ()
        if args.market:
            verdicts = {
                scope: evaluate(
                    tuple(run for run in runs if scopes.get(run.run_id) in {scope, "all"}),
                    window_end=window_end,
                    window_hours=args.window_hours,
                    target_date=acquisition_target_date(window_end, fire_time),
                )
                for scope, fire_time in MARKET_SCOPE_TIMES.items()
            }
            missing_market_slots = tuple(
                (scope, item.check_date) for scope, item in verdicts.items() if item.alerting
            )
            verdict = replace(
                verdict,
                state=STATE_MISSING
                if missing_market_slots
                else STATE_IN_FLIGHT
                if any(item.state == STATE_IN_FLIGHT for item in verdicts.values())
                else STATE_HEALTHY,
            )
        if args.check_date and verdict.alerting:
            # Use the unfiltered page: source selection is not history coverage.
            _require_historical_window(history, window_start=verdict.window_start)
    except (OSError, json.JSONDecodeError, WatchdogInputError) as exc:
        print(f"error: cannot evaluate the batch window: {exc}", file=sys.stderr)
        return 1
    window = f"{verdict.window_start.isoformat()}..{verdict.window_end.isoformat()}"
    if not verdict.alerting:
        # Silence is the product on a healthy day: a second daily [OK] would train
        # the reader to skip the channel the alert has to reach.
        print(
            f"watchdog: {verdict.state} for {verdict.check_date.isoformat()}; "
            f"no gap to report inside {window}"
        )
        return 0
    message = render_alert(
        verdict,
        repository=env.get("GITHUB_REPOSITORY", "local/local"),
        watchdog_run_url=run_url(env),
        workflow="cloud-economic-sources-current.yml"
        if args.economic
        else "cloud-market-sources.yml"
        if args.market
        else WATCHED_WORKFLOW,
        missing_market_slots=missing_market_slots,
    )
    failure = deliver(
        env.get(WEBHOOK_ENV_VAR, ""), message, timeout=args.timeout, transport=transport
    )
    if failure is not None:
        print(f"error: watchdog alert failed: {failure}", file=sys.stderr)
        return 1
    print(
        f"watchdog: {verdict.state} alert delivered for {verdict.check_date.isoformat()} "
        f"inside {window}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
