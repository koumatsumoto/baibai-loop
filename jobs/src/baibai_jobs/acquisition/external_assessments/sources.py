"""Source-isolated acquisition and immutable handoff to common integration."""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from collections import Counter
from datetime import UTC, date, datetime
from pathlib import Path
from typing import cast, get_args

import requests

import baibai_jobs.acquisition.external_assessments.daily as daily
from baibai_engine.data_collection.receipts.public_pages.models import (
    Source as ExternalAssessmentSource,
)
from baibai_engine.data_collection.transport.public_pages import (
    HostRateLimiter as ExternalAssessmentHostRateLimiter,
)
from baibai_engine.storage.objects.r2 import (
    Boto3R2Store,
    LakeCASConflict,
    LakePublishError,
    ObjectStore,
    R2Error,
    R2PinnedObjectMismatch,
)
from baibai_jobs.acquisition.external_assessments.cohorts import RunPlan, summarize
from baibai_jobs.acquisition.external_assessments.collection import SOURCES
from baibai_jobs.acquisition.external_assessments.identity import SCHEDULED_BATCH_PREFIX
from baibai_jobs.acquisition.external_assessments.staging import (
    prefix,
    read_plan,
    read_stages,
    read_terminal,
    terminal_result,
)
from baibai_jobs.acquisition.receipts import ReceiptStore
from baibai_jobs.integration.external_assessment_ready import (
    PreparedPlan,
    prepare_saved_stages,
    reuse_complete_ready,
)
from baibai_jobs.schedule import external_assessment_cycle_end, external_assessment_target_date

_PUBLISHED_STATUSES = ("already_published", "already_partially_published")


def require_source(plan: RunPlan, source: str) -> None:
    if plan.sources != (source,):
        raise ValueError(
            "source mismatch; old multi-source plans require explicit disposition, never conversion"
        )


def selection(
    *,
    source: str,
    batch_id: str | None,
    created_at: datetime | None,
    manual_current_cycle: bool = False,
) -> tuple[list[dict[str, str]], date | None]:
    if source not in (*SOURCES, "all"):
        raise ValueError("unknown source")
    observation_date = None
    if manual_current_cycle:
        if created_at is None or not batch_id:
            raise ValueError("manual current cycle needs an explicit date and original run clock")
        observation_date = date.fromisoformat(batch_id)
        if (
            observation_date.isoformat() != batch_id
            or external_assessment_target_date(created_at, created_at) != observation_date
            or external_assessment_target_date(created_at, datetime.now(UTC)) != observation_date
        ):
            raise ValueError("manual current cycle is no longer or not yet collectible")
    elif created_at is not None:
        if batch_id:
            raise ValueError("scheduled identity cannot override the acquisition cycle")
        observation_date = external_assessment_target_date(created_at, datetime.now(UTC))
    elif not batch_id:
        raise ValueError("manual source acquisition requires a stable batch label")
    exact_scheduled_id = bool(batch_id and batch_id.startswith(SCHEDULED_BATCH_PREFIX))
    if exact_scheduled_id:
        expected = f"{SCHEDULED_BATCH_PREFIX}{source}-"
        if source == "all" or not cast("str", batch_id).startswith(expected):
            raise ValueError("existing scheduled identity requires its one exact source")
        suffix = cast("str", batch_id)[len(expected) :]
        if date.fromisoformat(suffix).isoformat() != suffix:
            raise ValueError("existing scheduled identity requires a canonical date")
    selected = SOURCES if source == "all" else (cast("ExternalAssessmentSource", source),)
    result = []
    for name in selected:
        run_id = (
            f"{SCHEDULED_BATCH_PREFIX}{name}-{observation_date.isoformat()}"
            if observation_date
            else cast("str", batch_id)
            if exact_scheduled_id
            else f"{name}-{batch_id}"
        )
        prefix(run_id)  # Validate the whole namespaced ID before any credential use.
        result.append({"source": name, "run_id": run_id})
    return result, observation_date


def read_selection(payload: str) -> list[dict[str, str]]:
    value = json.loads(payload)
    if not isinstance(value, list) or not 1 <= len(value) <= len(
        get_args(ExternalAssessmentSource.__value__)
    ):
        raise ValueError("invalid exact source selection")
    result: list[dict[str, str]] = []
    for entry in value:
        if (
            not isinstance(entry, dict)
            or set(entry) != {"source", "run_id"}
            or any(type(v) is not str for v in entry.values())
        ):
            raise ValueError("invalid source selection entry")
        name, run_id = entry["source"], entry["run_id"]
        if name not in get_args(ExternalAssessmentSource.__value__) or not (
            run_id.startswith((f"{name}-", f"{SCHEDULED_BATCH_PREFIX}{name}-"))
        ):
            raise ValueError("source identity is not namespaced")
        prefix(run_id)
        if any(item["source"] == name or item["run_id"] == run_id for item in result):
            raise ValueError("duplicate source selection")
        result.append({"source": name, "run_id": run_id})
    return result


def resolve_queued_selection(
    *,
    source: str,
    run_id: str,
    observation_date: date | None,
    now: datetime,
    manual_current_cycle: bool = False,
) -> tuple[str, date | None]:
    """Recheck a scheduled work identity after the shared-host queue.

    Manual exact-plan operations retain their identity. Scheduled wake-ups name
    the currently collectible cycle, and the handoff must receive that same ID.
    No old plan or receipt is rewritten when a queue crosses the next daily due.
    """
    read_selection(json.dumps([{"source": source, "run_id": run_id}]))
    if manual_current_cycle:
        return run_id, daily.require_manual_current_cycle(
            source=source, run_id=run_id, observation_date=observation_date, now=now
        )
    if observation_date is None:
        return run_id, None
    if run_id != f"{SCHEDULED_BATCH_PREFIX}{source}-{observation_date.isoformat()}":
        raise ValueError("scheduled source identity differs from its cycle")
    day = external_assessment_target_date(now, now)
    if day < observation_date:
        raise ValueError("scheduled source cycle is in the future")
    return f"{SCHEDULED_BATCH_PREFIX}{source}-{day.isoformat()}", day


def acquire_source(
    store: ReceiptStore,
    plan: RunPlan,
    *,
    source: str,
    budget: float = daily.SOFT_BUDGET_SECONDS,
    collect_before: datetime | None = None,
) -> dict[str, object]:
    require_source(plan, source)
    if not 0 < budget <= daily.SOFT_BUDGET_SECONDS:
        raise ValueError("invalid source acquisition budget")
    terminal = read_terminal(store, plan)
    if terminal is not None:
        return {**terminal_result(terminal), "source": source, "provider_requests": 0}
    daily.require_binding(plan)
    started = time.monotonic()
    saved = read_stages(store, plan)
    requests_made = 0
    stop_reason = None
    pending = [
        cohort.index
        for cohort in plan.cohorts
        if (previous := saved.get(cohort.index)) is None or not previous[0].result.complete
    ]
    limiter = ExternalAssessmentHostRateLimiter()
    with requests.Session() as session:
        for index in pending:
            remaining = budget - (time.monotonic() - started)
            if remaining <= daily.PAIR_AND_STAGE_RESERVE_SECONDS:
                stop_reason = "soft_budget"
                break
            report = daily.acquire_cohort(
                store,
                plan,
                index,
                soft_budget_seconds=remaining,
                session=session,
                rate_limiter=limiter,
                collect_before=collect_before,
            )
            requests_made += cast("int", report["provider_requests"])
            if report.get("status") in _PUBLISHED_STATUSES:
                # Integration may seal the plan between cohorts. Its receipt supersedes stages.
                del report["http_requests"]  # Only counts the skipped cohort.
                return {**report, "source": source, "provider_requests": requests_made}
            if report.get("stop_reason") or report.get("cohort_complete") is not True:
                stop_reason = cast("str", report.get("stop_reason") or "incomplete")
                break
    if pending:
        saved = read_stages(store, plan)
    results = [stage.result for stage, _ in saved.values()]
    accounting = summarize(plan, results)
    blocked = any(
        entry.http_status in {401, 403, 429} for result in results for entry in result.entries
    )
    # Completion of all attempts includes parse/HTTP failures. Keep their raw
    # receipts available to handoff, but do not report that as successful data.
    failures = [
        (result.cohort_index, entry)
        for result in results
        for entry in result.entries
        if entry.state == "failure"
    ]
    # Reuse the exact same stage set for the already-complete handoff proof.
    # Missing/partial/different ACKs still go through the separate handoff job.
    handoff_acknowledged = False
    if not pending and accounting["success_completeness"]:
        try:
            if reuse_complete_ready(store, prepare_saved_stages(plan, saved, cumulative=True)):
                terminal = read_terminal(store, plan)
                if terminal is not None:
                    return {
                        **terminal_result(terminal),
                        "source": source,
                        "provider_requests": requests_made,
                        "handoff_acknowledged": True,
                    }
                handoff_acknowledged = True
        except R2Error as error:
            if isinstance(error, R2PinnedObjectMismatch) or not (
                error.transport_uncertain or error.http_status in {408, 500, 502, 503, 504}
            ):
                raise
            # This optional read gets no in-process retry. The ordinary handoff
            # still runs; the already completed acquisition has not failed.
        except LakeCASConflict:
            raise
        except (LakePublishError, ValueError, KeyError, TypeError):
            # Keep the normal source result; the separate owner still verifies
            # and reports any invalid handoff.
            pass
    return {
        **accounting,
        **({"handoff_acknowledged": True} if handoff_acknowledged else {}),
        "source": source,
        "status": "blocked"
        if blocked
        else "acquired_with_failures"
        if failures and accounting["attempted_completeness"]
        else "acquired"
        if accounting["attempted_completeness"]
        else "incomplete",
        "failure_examples": [
            {"cohort_index": index, "ticker": entry.ticker, "reason": entry.reason}
            for index, entry in failures[:5]
        ],
        "failed_http_status_counts": dict(
            Counter(
                str(entry.http_status)
                for _, entry in failures
                if entry.http_status not in {None, 200}
            )
        ),
        "stop_reason": stop_reason,
        "provider_requests": requests_made,
        "elapsed_seconds": round(time.monotonic() - started, 3),
    }


def inspect_ready(
    store: ObjectStore,
    selected: list[dict[str, str]],
    *,
    confirmed_partial: bool = False,
    cumulative: bool = False,
) -> tuple[list[PreparedPlan], dict[str, dict[str, object]]]:
    """Read only exact handoffs; all-sealed resume needs no lease or hydrate."""
    if confirmed_partial and len(selected) != 1:
        raise ValueError("explicit partial publication requires one exact source plan")
    prepared: list[PreparedPlan] = []
    reports: dict[str, dict[str, object]] = {}
    for entry in selected:
        source, run_id = entry["source"], entry["run_id"]
        plan = read_plan(store, run_id)
        if plan is None:
            if confirmed_partial:
                raise ValueError("explicit partial publication requires an existing source plan")
            reports[source] = {"source": source, "status": "not_started"}
            continue
        require_source(plan, source)
        terminal = read_terminal(store, plan)
        if terminal is not None:
            reports[source] = {**terminal_result(terminal), "source": source}
            continue
        saved = read_stages(store, plan)
        results = [stage.result for stage, _ in saved.values()]
        if cumulative and not any(
            entry.state != "unattempted" for result in results for entry in result.entries
        ):
            reports[source] = {
                **summarize(plan, results),
                "source": source,
                "status": "not_started",
            }
            continue
        if not (confirmed_partial or cumulative):
            accounting = summarize(plan, results)
            blocked = any(
                item.http_status in {401, 403, 429} for result in results for item in result.entries
            )
            if blocked or not accounting["attempted_completeness"]:
                reports[source] = {
                    **accounting,
                    "source": source,
                    "status": "blocked" if blocked else "incomplete",
                }
                continue
        # Validate the exact stages before freezing a handoff; do not integrate here.
        handoff = prepare_saved_stages(
            plan, saved, confirmed_partial=confirmed_partial, cumulative=cumulative
        )
        prepared.append(handoff)
        reports[source] = {
            **handoff.accounting,
            "source": source,
            "status": "publication_unconfirmed",
        }
    return prepared, reports


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("prepare", "resolve", "acquire", "inspect", "ready"))
    parser.add_argument("--source", choices=(*SOURCES, "all"), default="all")
    parser.add_argument("--batch-id")
    parser.add_argument("--run-created-at", type=datetime.fromisoformat)
    parser.add_argument("--run-id")
    parser.add_argument("--selection-json")
    parser.add_argument("--observation-date", type=date.fromisoformat)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--confirmed-partial", action="store_true")
    mode.add_argument("--cumulative", action="store_true")
    mode.add_argument("--manual-current-cycle", action="store_true")
    parser.add_argument("--report-output", type=Path)
    args = parser.parse_args(argv)
    try:
        report: dict[str, object]
        success = True
        if args.manual_current_cycle and args.command not in {"prepare", "resolve", "acquire"}:
            raise ValueError("manual current cycle is only an acquisition mode")
        if args.command == "prepare":
            selected, day = selection(
                source=args.source,
                batch_id=args.batch_id,
                created_at=args.run_created_at,
                manual_current_cycle=args.manual_current_cycle,
            )
            if args.confirmed_partial and (len(selected) != 1 or args.run_created_at is not None):
                raise ValueError("partial publication is an explicit single-source operation")
            report = {
                "source_runs": json.dumps(selected),
                "observation_date": day.isoformat() if day else "",
            }
            if output := os.environ.get("GITHUB_OUTPUT"):
                with Path(output).open("a", encoding="utf-8") as stream:
                    for key, value in report.items():
                        print(f"{key}={value}", file=stream)
        elif args.command == "resolve":
            run_id, day = resolve_queued_selection(
                source=args.source,
                run_id=args.run_id,
                observation_date=args.observation_date,
                now=datetime.now(UTC),
                manual_current_cycle=args.manual_current_cycle,
            )
            report = {"run_id": run_id, "observation_date": day.isoformat() if day else ""}
            if output := os.environ.get("GITHUB_OUTPUT"):
                with Path(output).open("a", encoding="utf-8") as stream:
                    for key, value in report.items():
                        print(f"{key}={value}", file=stream)
        else:
            selected = (
                read_selection(args.selection_json)
                if args.command in {"inspect", "ready"}
                else read_selection(json.dumps([{"source": args.source, "run_id": args.run_id}]))
            )
            if args.manual_current_cycle:
                daily.require_manual_current_cycle(
                    source=args.source,
                    run_id=args.run_id,
                    observation_date=args.observation_date,
                    now=datetime.now(UTC),
                )
            store = Boto3R2Store(
                bucket=os.environ.get("R2_STORES_BUCKET") or "baibai-stores",
                verify_put_with_head=args.command != "acquire",
            )
            if args.command in {"inspect", "ready"}:
                ready, states = inspect_ready(
                    store,
                    selected,
                    confirmed_partial=args.confirmed_partial,
                    cumulative=args.cumulative,
                )
                references = []
                if args.command == "ready":
                    from baibai_jobs.integration.external_assessment_ready import save_ready

                    for item in ready:
                        references.append(save_ready(store, item))
                        states[item.plan.sources[0]]["status"] = "ready_for_integration"
                report = {
                    "sources": [states[entry["source"]] for entry in selected],
                    "ready_handoffs": references,
                }
                if output := os.environ.get("GITHUB_OUTPUT"):
                    with Path(output).open("a", encoding="utf-8") as stream:
                        print(f"ready={str(bool(ready)).lower()}", file=stream)
                        if args.command == "ready" and len(selected) == 1:
                            source_name = selected[0]["source"]
                            state = states[source_name]
                            receipt = {"source": source_name, "status": state["status"]}
                            if ready:
                                receipt["state_counts"] = state["state_counts"]
                            print(f"receipt={json.dumps(receipt)}", file=stream)
                success = bool(ready) or all(
                    row["status"] in _PUBLISHED_STATUSES for row in states.values()
                )
            else:
                source = cast("ExternalAssessmentSource", args.source)
                run_id = selected[0]["run_id"]
                scheduled_prefix = f"{SCHEDULED_BATCH_PREFIX}{source}-"
                cycle = args.observation_date
                require_existing = cycle is None and run_id.startswith(scheduled_prefix)
                if require_existing:
                    cycle = date.fromisoformat(run_id.removeprefix(scheduled_prefix))
                if cycle is not None and run_id != f"{scheduled_prefix}{cycle.isoformat()}":
                    raise ValueError("scheduled source identity differs from its cycle")
                if args.manual_current_cycle:
                    plan = daily.initialize(store, run_id=run_id, source=source, manual_cycle=cycle)
                    daily.require_binding(plan)
                    daily.require_manual_current_cycle(
                        source=source, run_id=run_id, observation_date=cycle, now=datetime.now(UTC)
                    )
                    # Only an exact, initialized current plan can enable this mode's handoff.
                    # Partial acquisition after this point keeps the usual handoff behavior.
                    if output := os.environ.get("GITHUB_OUTPUT"):
                        with Path(output).open("a", encoding="utf-8") as stream:
                            print("manual_cycle_started=true", file=stream)
                else:
                    plan = daily.initialize(
                        store, run_id=run_id, source=source, require_existing=require_existing
                    )
                report = acquire_source(
                    store,
                    plan,
                    source=source,
                    collect_before=external_assessment_cycle_end(cycle) if cycle else None,
                )
                success = report["status"] in ("acquired", *_PUBLISHED_STATUSES)
                if (
                    success
                    and report.get("handoff_acknowledged") is True
                    and (output := os.environ.get("GITHUB_OUTPUT"))
                ):
                    with Path(output).open("a", encoding="utf-8") as stream:
                        print("handoff_acknowledged=true", file=stream)
        if args.report_output is not None:
            from baibai_engine.storage.json import write_json_atomic

            write_json_atomic(args.report_output, report)
        print(json.dumps(report, sort_keys=True))
        return 0 if success else 1
    except Exception as error:
        print(
            f"External assessment source operation failed; type={type(error).__name__}",
            file=sys.stderr,
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
