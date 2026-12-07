"""Acquire explicit full-day originals and commit them without L2 or release state."""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import uuid
from collections.abc import Callable, Sequence
from contextlib import closing
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from baibai_engine.data_collection.providers.jquants.contracts import (
    JQuantsPage,
    JQuantsRateLimitError,
    page_records,
)
from baibai_engine.data_collection.providers.jquants.full_day_native import (
    FullDayAttempt,
    FullDayL1,
)
from baibai_engine.data_collection.providers.jquants.http import JQuantsHTTP
from baibai_engine.data_collection.transport.http import AcquisitionDeadlineExceeded
from baibai_engine.storage.json import write_json_atomic


def log_target_receipt(
    source: str, day: date, status: str, received_raw_rows: int | None = None
) -> None:
    """Report acquisition evidence, not the projected price or publication count."""
    summary: dict[str, str | int] = {
        "asof": day.isoformat(),
        "source": source,
        "target_receipt": status,
    }
    if received_raw_rows is not None:
        summary["received_raw_rows"] = received_raw_rows
    print(json.dumps(summary, sort_keys=True), flush=True)


def acquire_full_day_native(
    owner: FullDayL1[Any, Any],
    *,
    start: date,
    end: date,
    revision_overlap_days: int,
    client: JQuantsHTTP,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    sleep: Callable[[float], None] = time.sleep,
    planned_days: Sequence[date] | None = None,
    current_target_first: bool = False,
) -> dict[str, int]:
    """Commit bounded groups; preserve a partial response and stop on provider failure."""
    fixed = owner.resume()
    days = (
        fixed.plan(start=start, end=end, revision_overlap_days=revision_overlap_days)
        if planned_days is None
        else planned_days
    )
    # A live market cycle must secure its target before spending quota or time
    # on revisions. Explicit ranges and the other sources retain their order.
    if current_target_first and end in days:
        days = (end, *(day for day in days if day != end))
    if any(owner.directory.glob("attempt-*.json")):
        raise ValueError("use a fresh work directory or commit-work for saved attempts")
    totals = dict.fromkeys(("changed", "equal", "failed", "held", "retried"), 0)
    totals["halted"] = 0
    attempts: list[FullDayAttempt] = []

    def commit(target: FullDayAttempt | None = None) -> None:
        report = owner.commit(attempts)
        for key, values in report.items():
            totals[key] += len(values)
        if target is not None:
            receipt_status = next(
                key for key, identities in report.items() if target.request_id in identities
            )
            # Count only the committed target in memory, without a source or store read.
            receipt_rows = (
                sum(len(page_records(page)) for page in target.pages)
                if receipt_status in {"changed", "equal"}
                else None
            )
            log_target_receipt(owner.contract.source, end, receipt_status, receipt_rows)
        attempts.clear()

    for index, day in enumerate(days):
        if index and index % 31 == 0:
            commit()
            sleep(3.0)
        identity, started = uuid.uuid4().hex, clock()
        pages: list[JQuantsPage] = []
        failure = None
        path = owner.directory / ("attempt-" + identity + ".json")
        # Write identity before acquisition; each page is retained before the
        # generator is resumed to request the following page.
        write_json_atomic(path, owner.attempt_type(identity, day, started, ()).value())
        try:
            for page in client.pages(
                owner.contract.source,
                {owner.contract.query_date_key: day.strftime(owner.contract.query_date_format)},
            ):
                pages.append(page)
                write_json_atomic(
                    path, owner.attempt_type(identity, day, started, tuple(pages)).value()
                )
        except Exception as error:
            failure = type(error).__name__
            if isinstance(error, (JQuantsRateLimitError, AcquisitionDeadlineExceeded)):
                totals["halted"] = 1
        item = owner.attempt_type(identity, day, started, tuple(pages), failure)
        write_json_atomic(path, item.value())
        attempts.append(item)
        if current_target_first and day == end:
            # A later failure or runner timeout must not discard today's native receipt.
            commit(item)
        if failure:
            break
    if attempts:
        commit()
    if current_target_first and end not in days:
        log_target_receipt(owner.contract.source, end, "unattempted")
    return totals


def build_parser(
    description: str, *, prog: str, directory_required: bool = True
) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog=prog, description=description)
    parser.add_argument(
        "command", choices=("initialize", "plan", "acquire", "resume", "commit-work")
    )
    parser.add_argument("--directory", type=Path, required=directory_required)
    parser.add_argument("--start", type=date.fromisoformat)
    parser.add_argument("--end", type=date.fromisoformat)
    parser.add_argument("--revision-overlap-days", type=int, default=7)
    return parser


def native_main(
    argv: list[str] | None,
    *,
    parser: argparse.ArgumentParser,
    owner_type: Callable[[Any, Path], FullDayL1[Any, Any]],
    attempt_type: type[FullDayAttempt],
    store_factory: Callable[..., Any],
    client_factory: Callable[..., JQuantsHTTP],
) -> int:
    args = parser.parse_args(argv)
    try:
        # Native writers read back bytes and ETag themselves after every PUT.
        with closing(
            store_factory(
                bucket=os.environ.get("R2_STORES_BUCKET") or "baibai-stores",
                verify_put_with_head=False,
            )
        ) as store:
            owner = owner_type(store, args.directory)
            if args.command == "initialize":
                print(owner.initialize().content_id)
            elif args.command == "resume":
                print(owner.resume().content_id)
            elif args.command == "commit-work":
                attempts = [
                    attempt_type.from_value(json.loads(path.read_bytes()))
                    for path in args.directory.glob("attempt-*.json")
                ]
                attempts.sort(
                    key=lambda item: (item.attempted_at or item.order_time, item.request_id)
                )
                result = owner.commit(attempts)
                fixed = owner.fixed().value()
                unresolved: dict[str, list[str]] = {}
                for day in sorted({item.day.isoformat() for item in attempts}):
                    scope = fixed["scopes"].get(day, {})
                    reasons = [field for field in ("failure", "held") if scope.get(field)]
                    if reasons:
                        unresolved[day] = reasons
                # Identity replay only confirms persistence. Use the current
                # affected scopes for acquisition success, including retries
                # after failure and old failures resolved by a newer receipt.
                print(json.dumps({**result, "unresolved": unresolved}, sort_keys=True))
                return int(bool(unresolved))
            else:
                if args.start is None or args.end is None:
                    raise ValueError("--start and --end are required")
                if args.command == "plan":
                    days = owner.fixed().plan(
                        start=args.start,
                        end=args.end,
                        revision_overlap_days=args.revision_overlap_days,
                    )
                    print(json.dumps([day.isoformat() for day in days]))
                else:
                    with closing(client_factory(os.environ.get("JQUANTS_API_KEY", ""))) as client:
                        report = acquire_full_day_native(
                            owner,
                            start=args.start,
                            end=args.end,
                            revision_overlap_days=args.revision_overlap_days,
                            client=client,
                        )
                    print(json.dumps(report, sort_keys=True))
                    return int(bool(report["failed"] or report["held"]))
    except Exception as error:
        print(f"full-day native L1 failed: {type(error).__name__}", file=sys.stderr)
        return 1
    return 0
