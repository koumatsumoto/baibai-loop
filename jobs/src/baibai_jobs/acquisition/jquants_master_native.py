"""Acquire explicit master snapshots independently of L2 and market releases."""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, date, datetime

from baibai_engine.data_collection.providers.jquants.http import JQuantsHTTP
from baibai_engine.data_collection.providers.jquants.master_native import (
    ExactMasterReceipt,
    MasterAttempt,
    MasterL1,
    inspect_master_days,
    master_date_range,
    plan_master_days,
)
from baibai_engine.storage.objects.r2 import Boto3R2Store
from baibai_jobs.acquisition.jquants_full_day_native import (
    acquire_full_day_native,
    native_main,
)
from baibai_jobs.acquisition.jquants_full_day_native import (
    build_parser as build_full_day_parser,
)


@dataclass(frozen=True, slots=True)
class MasterNativeAcquisition:
    report: dict[str, int]
    exact_receipt: ExactMasterReceipt | None = None


def acquire_master_native(
    owner: MasterL1,
    *,
    start: date,
    end: date,
    client: JQuantsHTTP,
    force: bool = False,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    sleep: Callable[[float], None] = time.sleep,
) -> MasterNativeAcquisition:
    """Keep full raw empty receipts, while leaving their requested dates unfulfilled."""
    requested = master_date_range(start, end)
    initial = owner.resume()
    missing, exact = (
        (requested, None) if force else inspect_master_days(owner.store, initial, days=requested)
    )
    result = acquire_full_day_native(
        owner,
        start=start,
        end=end,
        revision_overlap_days=0,
        planned_days=missing,
        client=client,
        clock=clock,
        sleep=sleep,
    )
    latest = owner.fixed()
    if force or latest.payload != initial.payload:
        missing, exact = inspect_master_days(owner.store, latest, days=requested)
    result["incomplete"] = len(missing)
    return MasterNativeAcquisition(result, exact)


def build_parser() -> argparse.ArgumentParser:
    parser = build_full_day_parser(__doc__ or "", prog="baibai-jobs jquants-master-native")
    parser.set_defaults(revision_overlap_days=0)
    parser.add_argument("--force", action="store_true", help="recheck explicitly requested dates")
    return parser


def _object_store() -> Boto3R2Store:
    return Boto3R2Store(
        bucket=os.environ.get("R2_STORES_BUCKET") or "baibai-stores",
        verify_put_with_head=False,
    )


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command not in {"plan", "acquire", "commit-work"}:
        return native_main(
            argv,
            parser=parser,
            owner_type=MasterL1,
            attempt_type=MasterAttempt,
            store_factory=Boto3R2Store,
            client_factory=JQuantsHTTP,
        )
    try:
        if args.command != "commit-work" and (args.start is None or args.end is None):
            raise ValueError("--start and --end are required")
        if args.revision_overlap_days:
            raise ValueError(
                "master snapshots have no automatic revision tail; request explicit dates"
            )
        with closing(_object_store()) as store:
            owner = MasterL1(store, args.directory)
            if args.command == "commit-work":
                attempts = [
                    MasterAttempt.from_value(json.loads(path.read_bytes()))
                    for path in args.directory.glob("attempt-*.json")
                ]
                attempts.sort(
                    key=lambda item: (item.attempted_at or item.order_time, item.request_id)
                )
                replayed = owner.commit(attempts)
                missing, _ = inspect_master_days(
                    store, owner.fixed(), days=(item.day for item in attempts)
                )
                unresolved = {day.isoformat(): ["nonempty_master_required"] for day in missing}
                print(json.dumps({**replayed, "unresolved": unresolved}, sort_keys=True))
                return int(bool(unresolved))
            if args.command == "plan":
                print(
                    json.dumps(
                        [
                            day.isoformat()
                            for day in plan_master_days(
                                store, owner.fixed(), start=args.start, end=args.end
                            )
                        ]
                    )
                )
                return 0
            with closing(JQuantsHTTP(os.environ.get("JQUANTS_API_KEY", ""))) as client:
                report = acquire_master_native(
                    owner, start=args.start, end=args.end, client=client, force=args.force
                ).report
            print(json.dumps(report, sort_keys=True))
            return int(bool(report["failed"] or report["held"] or report["incomplete"]))
    except Exception as error:
        print(f"master native L1 failed: {type(error).__name__}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
