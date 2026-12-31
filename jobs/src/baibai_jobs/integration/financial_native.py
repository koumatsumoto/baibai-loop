"""固定した財務L1原本から観測を再構築する。提供元は再取得せず、保存先へのアクセスは行う。"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time
from collections.abc import Iterator, Sequence
from contextlib import closing, contextmanager, nullcontext, suppress
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

import pyarrow.parquet as pq  # type: ignore[import-untyped]

from baibai_engine.data_collection.providers.jquants.contracts import RetainedRequest
from baibai_engine.data_collection.providers.jquants.financial_native import (
    FinancialL1,
    FixedFinancialL1,
    financial_pack_read_order,
    prefetch_financial_packs,
    read_financial_requests,
)
from baibai_engine.data_collection.providers.jquants.full_day_native import (
    ReadFixedPack,
    require_visible_full_day_scopes,
)
from baibai_engine.machine_analysis.generation.contracts import InputSnapshot
from baibai_engine.machine_analysis.generation.financial_inputs import (
    FINANCIAL_PROJECTION_REVISION,
    SavedFinancialProjectionRevisionMismatch,
    read_financial_input,
    rehydrate_financial_input,
    retain_financial_input,
)
from baibai_engine.machine_analysis.generation.inputs import FinancialModelInput
from baibai_engine.machine_analysis.generation.native_input import VerifiedNativeInput
from baibai_engine.machine_analysis.observations.financials.financial_documents import (
    read_canonical_financial_summary,
)
from baibai_engine.machine_analysis.observations.financials.from_l1 import (
    FinancialDay,
    materialize_financial_days,
    rebuild_financial_days,
)
from baibai_engine.machine_analysis.observations.financials.jquants_normalization import (
    normalize_financial_summaries,
)
from baibai_engine.machine_analysis.observations.prepared_day_rows import PreparedDayRows
from baibai_engine.storage.json import write_json_atomic
from baibai_engine.storage.objects.r2 import Boto3R2Store, ObjectStore, R2Error
from baibai_engine.storage.snapshots.duck import lake_session


@contextmanager
def report_financial_r2_failure(
    phase: Literal["source_head", "source_packs", "retained_descriptor"],
) -> Iterator[None]:
    try:
        yield
    except R2Error:
        # The storage layer reports the operation/status and anonymized key.
        # Keep source packs separate from an immutable descriptor's write readback.
        with suppress(OSError):
            print(f"native financial: phase={phase} state=r2_error", file=sys.stderr, flush=True)
        raise


def _project_days(
    store: ObjectStore,
    *,
    scopes: dict[str, Any],
    receipts: dict[str, Any],
    days: Sequence[date],
    evaluated_at: datetime | None = None,
    read_pack: ReadFixedPack | None = None,
) -> dict[date, FinancialDay]:
    prepared = PreparedDayRows("financial_summaries", normalize_financial_summaries)

    def requests() -> Iterator[RetainedRequest]:
        for item in read_financial_requests(
            store,
            scopes=scopes,
            receipts=receipts,
            days=days,
            consume=prepared.consume,
            read_pack=read_pack,
        ):
            if (
                evaluated_at is not None
                and item.last_received_at is not None
                and item.last_received_at > evaluated_at
            ):
                raise ValueError(
                    "financial input contains receipts later than the evaluation clock"
                )
            yield item

    return rebuild_financial_days(requests(), days=days, prepared=prepared)


def model_input(
    store: ObjectStore, fixed: FixedFinancialL1, *, as_of: date, evaluated_at: datetime
) -> FinancialModelInput:
    """Use retained native documents, with exact membership and acquisition state saved together."""
    head = fixed.value()
    # Disclosure-date selection belongs to each model. Growth intentionally uses
    # later retained corrections for old accounting periods.
    retained_days = [date.fromisoformat(day) for day in head["scopes"]]
    if not retained_days:
        raise ValueError("native financial L1 has no retained source days")
    start = min(retained_days)
    end = max(as_of, max(retained_days))
    days = tuple(start + timedelta(days=i) for i in range((end - start).days + 1))
    scopes = {day.isoformat(): head["scopes"].get(day.isoformat(), {}) for day in days}
    require_visible_full_day_scopes(scopes.values(), evaluated_at)
    identities = {
        identity
        for scope in scopes.values()
        for key in ("adopted", "failure", "held")
        if (identity := scope.get(key))
    }
    # History and equal-confirmation identities not used for this calculation are
    # deliberately absent. Bodies remain in L1 packs, not in generation metadata.
    selected: dict[str, Any] = {
        "head_sha256": fixed.content_id,
        "as_of": as_of.isoformat(),
        "scopes": scopes,
        "receipts": {identity: head["receipts"][identity] for identity in sorted(identities)},
    }
    digests = financial_pack_read_order(scopes=scopes, receipts=selected["receipts"], days=days)
    read_ahead = isinstance(store, Boto3R2Store) and store.allows_read_ahead
    # Financial histories remain in memory during projection. Keep a smaller
    # lookahead than the day-batched price writer and retain ordinary serial mode.
    reads = (
        prefetch_financial_packs(store, digests=digests, width=2) if read_ahead else nullcontext()
    )
    started = time.perf_counter()
    with report_financial_r2_failure("source_packs"), reads as read_pack:
        results = _project_days(
            store,
            scopes=scopes,
            receipts=selected["receipts"],
            days=days,
            evaluated_at=evaluated_at,
            read_pack=read_pack,
        )
    pack_seconds = time.perf_counter() - started
    unresolved = [
        day
        for day, item in results.items()
        if item.status in {"unavailable", "partial"}
        or item.incomplete_requests
        or scopes[day.isoformat()].get("failure")
        or scopes[day.isoformat()].get("held")
    ]
    ranges: list[dict[str, str]] = []
    for day in unresolved:
        if ranges and date.fromisoformat(ranges[-1]["end"]) + timedelta(days=1) == day:
            ranges[-1]["end"] = day.isoformat()
        else:
            ranges.append({"start": day.isoformat(), "end": day.isoformat()})
    confirmed = [scope["confirmed_at"] for scope in scopes.values() if scope.get("confirmed_at")]
    changed = [scope["changed_at"] for scope in scopes.values() if scope.get("changed_at")]
    selected["summary"] = {
        "projection_revision": FINANCIAL_PROJECTION_REVISION,
        "head_sha256": fixed.content_id,
        "retained_source_days": {
            "start": min(retained_days).isoformat(),
            "end": max(retained_days).isoformat(),
        },
        "as_of": as_of.isoformat(),
        "adopted_requests": sum(bool(scope.get("adopted")) for scope in scopes.values()),
        "normal_empty_days": sum(
            item.request_id is not None
            and not item.rows
            and not item.rejected_count
            and not item.excluded_count
            and not item.incomplete_requests
            and not scopes[day.isoformat()].get("failure")
            and not scopes[day.isoformat()].get("held")
            for day, item in results.items()
        ),
        "unavailable_days": sum(item.status == "unavailable" for item in results.values()),
        "partial_days": sum(item.status == "partial" for item in results.values()),
        "incomplete_days": sum(bool(item.incomplete_requests) for item in results.values()),
        "failed_days": sum(bool(scope.get("failure")) for scope in scopes.values()),
        "held_days": sum(bool(scope.get("held")) for scope in scopes.values()),
        "oldest_confirmed_at": min(confirmed) if confirmed else None,
        "latest_confirmed_at": max(confirmed) if confirmed else None,
        "latest_changed_at": max(changed) if changed else None,
        "unresolved_ranges": ranges[:12],
        "additional_unresolved_ranges": max(0, len(ranges) - 12),
    }
    documents = tuple(
        read_canonical_financial_summary(
            payload, ticker=ticker, disclosed_at=disclosed_at, disclosure_number=number
        )
        for item in results.values()
        for ticker, disclosed_at, number, payload in item.rows
    )
    started = time.perf_counter()
    with report_financial_r2_failure("retained_descriptor"):
        descriptor = retain_financial_input(store, selected)
    with suppress(OSError):
        print(
            "native financial: "
            f"fixed_packs={len(digests)} read_ahead={read_ahead} "
            f"source_packs_elapsed_seconds={pack_seconds:.3f} "
            f"retained_descriptor_elapsed_seconds={time.perf_counter() - started:.3f}",
            file=sys.stderr,
            flush=True,
        )
    payload = json.dumps(
        descriptor, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    ).encode()
    digest = hashlib.sha256(payload).hexdigest()
    return FinancialModelInput(
        InputSnapshot(
            kind="native_l1",
            reference="jquants-financial-" + digest,
            sha256=digest,
            descriptor=descriptor,
        ),
        documents,
    )


def rebuild(
    store: ObjectStore, fixed: FixedFinancialL1, *, start: date, end: date, output: Path
) -> dict[str, int]:
    if start > end:
        raise ValueError("invalid financial rebuild interval")
    days = tuple(start + timedelta(days=i) for i in range((end - start).days + 1))
    head = fixed.value()
    scopes = head["scopes"]
    result = _write_observations(
        store, scopes=scopes, receipts=head["receipts"], days=days, output=output
    )
    (output / "head.json").write_bytes(fixed.payload)
    write_json_atomic(
        output / "input.json",
        {
            "head_sha256": fixed.content_id,
            "projection_revision": FINANCIAL_PROJECTION_REVISION,
            "start": start.isoformat(),
            "end": end.isoformat(),
            "acquisition": {day.isoformat(): scopes.get(day.isoformat()) for day in days},
        },
    )
    return result


def rebuild_saved_input(
    store: ObjectStore, saved: InputSnapshot | bytes, *, start: date, end: date, output: Path
) -> dict[str, int]:
    """Cold rebuild from saved membership only. Never resolve a mutable latest head."""
    return _rebuild_saved_projection(
        store, rehydrate_financial_input(saved), start=start, end=end, output=output
    )


def _rebuild_saved_projection(
    store: ObjectStore, saved: VerifiedNativeInput, *, start: date, end: date, output: Path
) -> dict[str, int]:
    record = saved.as_saved_record()
    descriptor = record["descriptor"]
    if start > end:
        raise ValueError("invalid financial rebuild interval")
    days = tuple(start + timedelta(days=i) for i in range((end - start).days + 1))
    selected = read_financial_input(store, descriptor, days=days)
    scopes, receipts = selected["scopes"], selected["receipts"]
    result = _write_observations(
        store,
        scopes=scopes,
        receipts=receipts,
        days=days,
        output=output,
    )
    # This is a selected input, not reconstructed bytes of the original full head.
    write_json_atomic(
        output / "input.json",
        {
            "saved_input": record,
            "source_head_sha256": descriptor["head_sha256"],
            "start": start.isoformat(),
            "end": end.isoformat(),
            "acquisition": scopes,
            "receipts": receipts,
        },
    )
    return result


def _write_observations(
    store: ObjectStore,
    *,
    scopes: dict[str, Any],
    receipts: dict[str, Any],
    days: Sequence[date],
    output: Path,
) -> dict[str, int]:
    output.mkdir(parents=True, exist_ok=False)
    results = _project_days(store, scopes=scopes, receipts=receipts, days=days)
    # The source head does not assert full provider history. Coverage is only
    # for the explicitly requested days and includes retained failures.
    complete = all(
        item.request_id is not None and not item.incomplete_requests for item in results.values()
    )
    with lake_session() as session:
        connection = session.connection
        materialize_financial_days(
            connection, results.values(), l1_coverage_status="complete" if complete else "partial"
        )
        for table in ("financial_summaries", "financial_receipt_status"):
            pq.write_table(
                connection.table(table).to_arrow_table(),
                output / (table + ".parquet"),
            )
    return {
        "days": len(days),
        "rows": sum(len(item.rows) for item in results.values()),
        "unavailable": sum(item.status == "unavailable" for item in results.values()),
        "partial": sum(item.status == "partial" for item in results.values()),
        "incomplete": sum(bool(item.incomplete_requests) for item in results.values()),
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="baibai-jobs rebuild-financial-native", description=__doc__
    )
    parser.add_argument("--start", type=date.fromisoformat, required=True)
    parser.add_argument("--end", type=date.fromisoformat, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--work-directory", type=Path, required=True)
    parser.add_argument(
        "--saved-input",
        type=Path,
        help="exact saved financial InputSnapshot JSON; never reads latest head",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        saved = (
            rehydrate_financial_input(args.saved_input.read_bytes())
            if args.saved_input is not None
            else None
        )
        with closing(
            Boto3R2Store(bucket=os.environ.get("R2_STORES_BUCKET") or "baibai-stores")
        ) as store:
            if saved is not None:
                print(
                    _rebuild_saved_projection(
                        store,
                        saved,
                        start=args.start,
                        end=args.end,
                        output=args.output,
                    )
                )
            else:
                fixed = FinancialL1(store, args.work_directory).fixed()
                print(rebuild(store, fixed, start=args.start, end=args.end, output=args.output))
    except SavedFinancialProjectionRevisionMismatch as error:
        print(str(error), file=sys.stderr)
        return 1
    except Exception as error:
        print(f"financial native rebuild failed: {type(error).__name__}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
