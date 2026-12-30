"""固定native calendarから全銘柄信用残を取得し、L2と独立して原本を確定する。"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from collections.abc import Callable
from contextlib import closing
from dataclasses import replace
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from baibai_engine.data_collection.providers.jquants.calendar_native import (
    CalendarL1,
    FixedCalendarL1,
)
from baibai_engine.data_collection.providers.jquants.http import JQuantsHTTP
from baibai_engine.data_collection.providers.jquants.margin_interest_native import (
    MarginInterestAttempt,
    MarginInterestL1,
    plan_margin_interest_days,
)
from baibai_engine.data_collection.providers.jquants.native_index import MarginAcquisitionPlan
from baibai_engine.storage.json import write_json_atomic
from baibai_engine.storage.objects.r2 import Boto3R2Store
from baibai_jobs.acquisition.jquants_full_day_native import acquire_full_day_native, native_main


def _plan_report(plan: MarginAcquisitionPlan) -> dict[str, Any]:
    return {
        "days": [day.isoformat() for day in plan.days],
        "unknown_calendar_days": [day.isoformat() for day in plan.unknown_calendar_days],
        "unknown_incomplete_requests": list(plan.unknown_incomplete_requests),
    }


def _include_unattempted(plan: MarginAcquisitionPlan, days: set[date]) -> MarginAcquisitionPlan:
    return replace(plan, days=tuple(sorted(set(plan.days) | days)))


def acquire_margin_interest_native(
    owner: MarginInterestL1,
    calendar: FixedCalendarL1,
    *,
    asof: date,
    client: JQuantsHTTP,
    start: date | None = None,
    end: date | None = None,
    force: bool = False,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    calendar_index = calendar.index()
    plan = plan_margin_interest_days(
        owner.resume(), calendar_index, asof=asof, start=start, end=end, force=force
    )
    if any(owner.directory.glob("attempt-*.json")):
        raise ValueError("use a fresh work directory or commit-work for saved attempts")
    write_json_atomic(
        owner.directory / "plan.json",
        {
            "asof": asof.isoformat(),
            "start": start.isoformat() if start else None,
            "end": end.isoformat() if end else None,
            "force": force,
            "calendar_sha256": calendar.content_id,
            **_plan_report(plan),
        },
    )
    (owner.directory / "calendar-fixed.json").write_bytes(calendar.payload)
    outcomes = acquire_full_day_native(
        owner,
        start=start or asof,
        end=end or asof,
        revision_overlap_days=0,
        planned_days=plan.days,
        client=client,
        clock=clock,
        sleep=sleep,
    )
    remaining = plan_margin_interest_days(
        owner.fixed(), calendar_index, asof=asof, start=start, end=end
    )
    if force:
        # Acquisition walks the plan in order and tallies each attempted day once.
        # A different run's head update does not count as this run's observation.
        attempted_count = sum(
            outcomes[key] for key in ("changed", "equal", "failed", "held", "retried")
        )
        remaining = _include_unattempted(remaining, set(plan.days[attempted_count:]))
    report = {
        **outcomes,
        "calendar_sha256": calendar.content_id,
        "incomplete": len(remaining.days),
        "remaining": _plan_report(remaining),
    }
    write_json_atomic(owner.directory / "result.json", report)
    return report


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="baibai-jobs jquants-margin-interest-native", description=__doc__
    )
    parser.add_argument(
        "command", choices=("initialize", "plan", "acquire", "resume", "commit-work", "read")
    )
    parser.add_argument("--directory", type=Path, required=True)
    parser.add_argument("--asof", type=date.fromisoformat)
    parser.add_argument("--start", type=date.fromisoformat)
    parser.add_argument("--end", type=date.fromisoformat)
    parser.add_argument("--code", help="read: 原本の5文字銘柄コード")
    parser.add_argument("--balance-date", type=date.fromisoformat, help="read: 指定残高日")
    parser.add_argument(
        "--force", action="store_true", help="明示した有限区間の充足済み日も再取得する"
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "read":
        if args.code is None or args.balance_date is None:
            parser.error("read requires --code and --balance-date")
        if args.asof is not None or args.start is not None or args.end is not None or args.force:
            parser.error("read does not use acquisition options")
    elif args.code is not None or args.balance_date is not None:
        parser.error("--code and --balance-date are only for read")
    if args.command in {"initialize", "resume"}:
        return native_main(
            argv,
            parser=parser,
            owner_type=MarginInterestL1,
            attempt_type=MarginInterestAttempt,
            store_factory=Boto3R2Store,
            client_factory=JQuantsHTTP,
        )
    try:
        with closing(
            Boto3R2Store(
                bucket=os.environ.get("R2_STORES_BUCKET") or "baibai-stores",
                verify_put_with_head=False,
            )
        ) as store:
            owner = MarginInterestL1(store, args.directory)
            if args.command == "read":
                assert args.balance_date is not None
                assert args.code is not None
                result = owner.read_code(
                    day=args.balance_date, code=args.code, evaluated_at=datetime.now(UTC)
                )
                print(json.dumps(result, sort_keys=True))
                return int(result["status"] in {"unavailable", "unresolved"})
            if args.command == "commit-work":
                # Reuse the acquisition's exact calendar and requested scope. Replaying
                # identities is not evidence that a daily empty or an unattempted day is fulfilled.
                saved_plan = json.loads((args.directory / "plan.json").read_bytes())
                calendar = FixedCalendarL1(
                    (args.directory / "calendar-fixed.json").read_bytes(), "saved"
                )
                if calendar.content_id != saved_plan["calendar_sha256"]:
                    raise ValueError("saved acquisition calendar changed")
                attempts = [
                    MarginInterestAttempt.from_value(json.loads(path.read_bytes()))
                    for path in args.directory.glob("attempt-*.json")
                ]
                attempts.sort(key=lambda item: (item.order_time, item.request_id))
                planned_days = {day: date.fromisoformat(day) for day in saved_plan["days"]}
                attempted_days = {item.day.isoformat() for item in attempts}
                if not attempted_days <= planned_days.keys():
                    raise ValueError("saved attempt is outside its acquisition plan")
                replayed = owner.commit(attempts)
                remaining = plan_margin_interest_days(
                    owner.fixed(),
                    calendar.index(),
                    asof=date.fromisoformat(saved_plan["asof"]),
                    start=date.fromisoformat(saved_plan["start"]) if saved_plan["start"] else None,
                    end=date.fromisoformat(saved_plan["end"]) if saved_plan["end"] else None,
                )
                if saved_plan["force"]:
                    # Previously adopted rows cannot satisfy a requested new observation.
                    remaining = _include_unattempted(
                        remaining,
                        {planned_days[day] for day in planned_days.keys() - attempted_days},
                    )
                print(
                    json.dumps({**replayed, "remaining": _plan_report(remaining)}, sort_keys=True)
                )
                return int(
                    bool(
                        remaining.days
                        or remaining.unknown_calendar_days
                        or remaining.unknown_incomplete_requests
                    )
                )
            if args.asof is None:
                raise ValueError("margin interest requires --asof")
            calendar = CalendarL1(store, args.directory / "calendar").fixed()
            if args.command == "plan":
                plan = plan_margin_interest_days(
                    owner.fixed(),
                    calendar.index(),
                    asof=args.asof,
                    start=args.start,
                    end=args.end,
                    force=args.force,
                )
                print(
                    json.dumps(
                        {"calendar_sha256": calendar.content_id, **_plan_report(plan)},
                        sort_keys=True,
                    )
                )
                return int(bool(plan.unknown_calendar_days or plan.unknown_incomplete_requests))
            with closing(JQuantsHTTP(os.environ.get("JQUANTS_API_KEY", ""))) as client:
                report = acquire_margin_interest_native(
                    owner,
                    calendar,
                    asof=args.asof,
                    start=args.start,
                    end=args.end,
                    force=args.force,
                    client=client,
                )
            print(json.dumps(report, sort_keys=True))
            return int(
                bool(
                    report["failed"]
                    or report["held"]
                    or report["incomplete"]
                    or report["remaining"]["unknown_calendar_days"]
                    or report["remaining"]["unknown_incomplete_requests"]
                )
            )
    except Exception as error:
        print(f"margin interest native L1 failed: {type(error).__name__}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
