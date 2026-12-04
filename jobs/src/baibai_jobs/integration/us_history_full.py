"""Collect one explicitly closed SIP history period for the frozen US daily scope."""

from __future__ import annotations

import argparse
import json
import os
from collections.abc import Callable
from contextlib import closing
from datetime import UTC, date, datetime
from functools import cache
from hashlib import sha256
from time import monotonic
from typing import Annotated, Final, Literal
from uuid import uuid4

from httpx2 import BaseTransport, HTTPTransport
from pydantic import BaseModel, ConfigDict, Field

from baibai_engine.data_collection.providers.alpaca import (
    MAX_PAGES,
    BarsResponse,
    capture_daily_bars,
)
from baibai_engine.data_collection.providers.alpaca_assets import ASSETS_URL, AlpacaAssetsReceipt
from baibai_engine.data_collection.providers.alpaca_calendar import AlpacaCalendarReading
from baibai_engine.data_collection.providers.alpaca_http import (
    AlpacaCredentials,
    AlpacaHTTPReceipt,
    receive_alpaca,
    receive_paper_calendar,
)
from baibai_engine.data_collection.providers.alpaca_sip_native import Digest
from baibai_engine.data_collection.transport.http import (
    AcquisitionDeadlineExceeded,
    wait_for_read_retry,
)
from baibai_engine.machine_analysis.observations.prices.us_sip_coverage import AlpacaSIPDailyBatch
from baibai_engine.machine_analysis.observations.stocks.alpaca_listing_input import (
    prepare_alpaca_research_inventory,
)
from baibai_engine.primitives.json import canonical_json
from baibai_engine.storage.objects.json import (
    MAX_PRIVATE_OBJECT_BYTES,
    SavedObject,
    put_private,
    read_write_once_private,
)
from baibai_engine.storage.objects.r2 import (
    Boto3R2Store,
    LakeCASConflict,
    LakePublishError,
    ObjectStore,
    R2Error,
    R2OperationStopped,
)
from baibai_jobs.integration.us_daily_handoff import alpaca_paper_credentials_from_env
from baibai_jobs.integration.us_history_calendar import load_history_calendar
from baibai_jobs.integration.us_history_plan import (
    USHistoryPlan,
    history_calendar_windows,
    history_shard_count,
    plan_us_sip_history,
)
from baibai_jobs.integration.us_history_scope import (
    USHistoryRoster,
    history_period_prefix,
    is_completed_history_date,
    make_us_history_roster,
    read_or_freeze_us_history_roster,
)
from baibai_jobs.integration.us_history_store import (
    HistoryStorageTrace,
    SavedUSHistoryShard,
    history_shard_key,
    read_history_shard,
    save_history_shard,
)

# One serial request-start clock for Assets, Calendar and SIP; leave capacity for ordinary daily.
_REQUEST_INTERVAL = 1.715  # At most 35 starts in a rolling minute.
_RUN_BUDGET_SECONDS = 135 * 60
_MAX_SHARDS = 10_000
_CHECKPOINT_SHARDS = 40
_CHECKPOINT_FORMAT: Final = "alpaca-sip-history-checkpoint-v1"

type _Positive = Annotated[int, Field(gt=0)]
type _Nonnegative = Annotated[int, Field(ge=0)]


class _ShardSeal(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    sha256: Digest
    etag: Annotated[str, Field(min_length=1)]
    size: _Positive
    pages: Annotated[int, Field(ge=1, le=MAX_PAGES)]
    expected: _Positive
    priced: _Nonnegative
    zero_volume: _Nonnegative

    @classmethod
    def from_shard(cls, shard: SavedUSHistoryShard) -> _ShardSeal:
        return cls(
            sha256=shard.sha256,
            etag=shard.etag,
            size=shard.size,
            pages=shard.pages,
            expected=shard.expected,
            priced=shard.priced,
            zero_volume=shard.zero_volume,
        )


class _Checkpoint(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    format: Literal["alpaca-sip-history-checkpoint-v1"]
    plan_sha256: Digest
    first: _Nonnegative
    shards: Annotated[tuple[_ShardSeal, ...], Field(min_length=1, max_length=_CHECKPOINT_SHARDS)]


class _Manifest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    format: Literal["alpaca-sip-history-period-v1"] = "alpaca-sip-history-period-v1"
    year: int
    through: date | None
    adjustment: Literal["split"] = "split"
    roster_sha256: Digest
    calendar_sha256: Digest
    plan_sha256: Digest
    shards: Annotated[tuple[_ShardSeal, ...], Field(min_length=1, max_length=_MAX_SHARDS)]

    def payload(self) -> bytes:
        return canonical_json(self.model_dump(mode="json")).encode()


class _Stopped(Exception):
    def __init__(self, status: str, reason: str, http_status: int | None = None) -> None:
        self.detail: dict[str, object] = {"status": status, "reason": reason}
        if http_status is not None:
            self.detail["http_status"] = http_status


def _plan_digest(plan: USHistoryPlan, *, roster_sha256: str, calendar_sha256: str) -> str:
    # Bind exact request URLs and calendar membership, not just the requested year/first bar.
    payload = canonical_json(
        {
            "format": "alpaca-sip-history-plan-v1",
            "roster_sha256": roster_sha256,
            "calendar_sha256": calendar_sha256,
            "year": plan.year,
            "through": plan.through,
            "batches": [(batch.query.url(), batch.session_dates) for batch in plan.batches],
        }
    ).encode()
    return sha256(payload).hexdigest()


def _read_checkpoint_once(store: ObjectStore, key: str) -> SavedObject | None:
    if not isinstance(store, Boto3R2Store):
        return read_write_once_private(store, key)
    response = store.get_checked_object(
        key, max_bytes=MAX_PRIVATE_OBJECT_BYTES, single_attempt=True
    )
    return None if response is None else SavedObject(response[0], response[1].etag)


def _save_proof(
    store: ObjectStore,
    key: str,
    payload: bytes,
    trace: HistoryStorageTrace,
    kind: Literal["checkpoint", "manifest"],
) -> Literal["saved", "already_saved"]:
    result: Literal["saved", "already_saved"] = "saved"
    try:
        trace.call(
            f"{kind}_create",
            put_private,
            store,
            key,
            payload,
            previous_etag=None,
            single_attempt=True,
        )
    except LakeCASConflict:
        result = "already_saved"
    except LakePublishError as error:
        if isinstance(error, R2Error) and error.http_status in {401, 403, 429}:
            raise
        # A lost response is not authorization to re-PUT or overwrite this proof.
        checked = trace.call(f"{kind}_reconcile", read_write_once_private, store, key)
        if checked is None or checked.payload != payload:
            raise
        return result
    stage = "reconcile" if result == "already_saved" else "readback"
    try:
        checked = trace.call(f"{kind}_{stage}", read_write_once_private, store, key)
    except R2Error as error:
        if (
            kind != "checkpoint"
            or stage != "readback"
            or _statusless_r2_kind(error) != "transport_uncertain"
        ):
            raise
        # The create succeeded; verify exactly once more without sending a second PUT.
        checked = trace.call("checkpoint_readback", _read_checkpoint_once, store, key)
    if checked is None or checked.payload != payload:
        raise LakePublishError("historical SIP proof differs from readback")
    return result


def _checkpoint_key(prefix: str, first: int) -> str:
    return f"{prefix}checkpoints/{first:04d}.json"


def _save_checkpoint(
    store: ObjectStore,
    prefix: str,
    digest: str,
    first: int,
    seals: list[_ShardSeal],
    trace: HistoryStorageTrace,
) -> None:
    proof = _Checkpoint(
        format=_CHECKPOINT_FORMAT, plan_sha256=digest, first=first, shards=tuple(seals[first:])
    )
    payload = canonical_json(proof.model_dump(mode="json")).encode()
    _save_proof(store, _checkpoint_key(prefix, first), payload, trace, "checkpoint")


def _verify_sealed_head(
    store: ObjectStore, key: str, part: _ShardSeal, batch: AlpacaSIPDailyBatch
) -> None:
    if (
        part.expected != len(batch.query.symbols) * len(batch.session_dates)
        or part.priced + part.zero_volume > part.expected
    ):
        raise ValueError("historical SIP checkpoint has inconsistent counts")
    # Only a checkpoint created after an exact body readback can use this path.
    metadata = store.head(key)
    if (
        metadata is None
        or metadata.etag != part.etag
        or metadata.size != part.size
        or metadata.metadata.get("sha256") != part.sha256
    ):
        raise LakePublishError("historical SIP shard changed since verified readback")


def _validate_shard_limit(limit: int | None) -> None:
    if limit is not None and (type(limit) is not int or not 1 <= limit <= _MAX_SHARDS):
        raise ValueError(f"historical SIP shard ceiling must be between 1 and {_MAX_SHARDS}")


def _statusless_r2_kind(
    error: BaseException,
) -> Literal["transport_uncertain", "unclassified"] | None:
    if not isinstance(error, R2Error) or error.http_status is not None:
        return None
    return "transport_uncertain" if error.transport_uncertain else "unclassified"


def run_history_full(
    store: ObjectStore,
    *,
    year: int,
    through: date | None,
    credentials: Callable[[], AlpacaCredentials],
    transport: BaseTransport,
    clock: Callable[[], datetime],
    monotonic_clock: Callable[[], float] = monotonic,
    wait: Callable[[float], None] = wait_for_read_retry,
    max_shards: int | None = None,
) -> tuple[int, dict[str, object]]:
    """Save/reuse terminal shards; a complete plan does not prove historic listing identity."""
    _validate_shard_limit(max_shards)
    deadline = monotonic_clock() + _RUN_BUDGET_SECONDS
    started = clock()
    ranges = history_calendar_windows(year, through=through)
    prefix = history_period_prefix(year, through=through)
    if started.utcoffset() is None:
        raise ValueError("historical SIP requires a timezone-aware run clock")
    if through is None and not is_completed_history_date(date(year, 12, 31), at=started):
        raise ValueError("historical SIP requires a completed New York calendar year")

    report: dict[str, object] = {
        "scope": "current_alpaca_roster",
        "historical_listing_identity_verified": False,
        "year": year,
        "through": through.isoformat() if through is not None else None,
        "adjustment": "split",
    }
    if through is not None and not is_completed_history_date(through, at=started):
        return 1, {
            **report,
            "status": "session_not_closed",
            "reason": "through_ny_day_not_completed",
            "expected": None,
            "unverified": None,
        }
    manifest_key = prefix + "manifest.json"
    calendar_key = prefix + "calendar.json"
    next_request = monotonic_clock()
    source_requests = 0
    saved: SavedObject | None = None
    first_checkpoint: SavedObject | None = None
    closed_tail: tuple[AlpacaCalendarReading, AlpacaHTTPReceipt | None] | None = None
    source_auth = cache(credentials)

    def check_budget(waiting: float = 0.0) -> None:
        if monotonic_clock() + waiting >= deadline:
            raise AcquisitionDeadlineExceeded("historical SIP job budget exhausted")

    def pace() -> None:
        nonlocal next_request, source_requests
        delay = max(0.0, next_request - monotonic_clock())
        check_budget(delay)
        if delay:
            wait(delay)
            check_budget()
        next_request = monotonic_clock() + _REQUEST_INTERVAL
        source_requests += 1

    def check_shard_ceiling(roster: USHistoryRoster) -> None:
        if max_shards is None or saved is not None:
            return  # Readback of an already sealed period cannot add archive bytes.
        needed = history_shard_count(len(roster.targets), through=through)
        if needed > max_shards:
            report.update(eligible_symbols=len(roster.targets), shards_planned=needed)
            raise _Stopped("budget_exhausted", "shard_limit_exceeded")

    def fetch_roster() -> USHistoryRoster:
        if (
            saved is not None
            or first_checkpoint is not None
            or store.head(calendar_key) is not None
        ):
            raise LakePublishError("fixed historical SIP roster is absent")
        if through is not None:
            # Reject an invalid explicit boundary before permanently choosing a cohort.
            fetch_calendar(*ranges[-1])
        auth = source_auth()
        pace()
        wire = receive_alpaca(
            ASSETS_URL, endpoint="assets", credentials=auth, transport=transport, clock=clock
        )
        if wire.response.status_code != 200:
            raise _Stopped("assets_unavailable", "http_status", wire.response.status_code)
        receipt = AlpacaAssetsReceipt(wire.response.received_at, wire.response.body)
        roster = make_us_history_roster(prepare_alpaca_research_inventory(receipt).current)
        check_shard_ceiling(roster)
        return roster

    def fetch_calendar(
        start: date, end: date
    ) -> tuple[AlpacaCalendarReading, AlpacaHTTPReceipt | None]:
        nonlocal closed_tail
        if saved is not None or first_checkpoint is not None:
            raise LakePublishError("fixed historical SIP calendar is absent")
        if end == through and closed_tail is not None:
            return closed_tail
        auth = source_auth()
        pace()
        reading, wire = receive_paper_calendar(
            start, end, credentials=auth, transport=transport, clock=clock
        )
        if reading.problem is not None:
            raise _Stopped(
                "calendar_unavailable",
                reading.problem,
                wire.response.status_code if wire is not None else None,
            )
        if through is not None and end == through:
            final = reading.session(through)
            if final is None or final.close_at > started:
                raise _Stopped("session_not_closed", "through_not_closed_at_run_start")
        if not reading.sessions:
            raise _Stopped("calendar_unavailable", "empty_month")
        if end == through:
            closed_tail = reading, wire
        return reading, wire

    def read_page(url: str) -> BarsResponse:
        auth = source_auth()
        pace()
        return receive_alpaca(
            url, endpoint="bars", credentials=auth, transport=transport, clock=clock
        ).response

    seals: list[_ShardSeal] = []
    new_shards = 0
    verified_by_head = 0
    expected = 0
    checkpoint_first: int | None = None
    can_checkpoint = False
    digest = ""
    trace = HistoryStorageTrace()
    try:
        check_budget()
        saved = trace.call("manifest_probe", read_write_once_private, store, manifest_key)
        if saved is None:
            first_checkpoint = trace.call(
                "checkpoint_probe", read_write_once_private, store, _checkpoint_key(prefix, 0)
            )
        check_budget()
        roster = read_or_freeze_us_history_roster(store, fetch_roster)
        check_shard_ceiling(roster)
        roster_sha256 = roster.digest
        check_budget()
        calendar = load_history_calendar(
            store,
            calendar_key,
            roster_sha256=roster_sha256,
            ranges=ranges,
            receive=fetch_calendar,
        )
        calendar_sha256 = calendar.digest
        readings = tuple(window.reading() for window in calendar.windows)
        if any(not reading.sessions for reading in readings):
            raise ValueError("fixed historical SIP calendar has an empty month")
        if through is not None:
            final = readings[-1].session(through)
            if final is None or final.close_at > started:
                raise _Stopped("session_not_closed", "through_not_closed_at_run_start")
        plan = plan_us_sip_history(
            year=year,
            through=through,
            roster=roster,
            calendars=readings,
            cutoff=clock(),
            adjustment="split",
        )
        if not 0 < len(plan.batches) <= _MAX_SHARDS:
            raise ValueError("historical SIP period exceeds the shard budget")
        expected = plan.expected_count
        digest = _plan_digest(plan, roster_sha256=roster_sha256, calendar_sha256=calendar_sha256)
        report.update(
            eligible_symbols=len(roster.targets),
            sessions=len(plan.sessions),
            shards_planned=len(plan.batches),
            dense_page_estimate=plan.dense_page_count,
            first_session=plan.sessions[0].trading_date.isoformat(),
            last_session=plan.sessions[-1].trading_date.isoformat(),
        )
        prior = None
        if saved is not None:
            prior = _Manifest.model_validate_json(saved.payload)
            if (
                prior.year != year
                or prior.through != through
                or prior.roster_sha256 != roster_sha256
                or prior.calendar_sha256 != calendar_sha256
                or prior.plan_sha256 != digest
                or len(prior.shards) != len(plan.batches)
                or prior.payload() != saved.payload
            ):
                raise ValueError("historical SIP completion seal belongs to another plan")

        def verify_parts(parts: tuple[_ShardSeal, ...]) -> None:
            nonlocal verified_by_head
            for part in parts:
                check_budget()
                index = len(seals)
                key = history_shard_key(year, index, through=through)
                trace.call(
                    "shard_verify_head", _verify_sealed_head, store, key, part, plan.batches[index]
                )
                seals.append(part)
                verified_by_head += 1

        if prior is not None:
            verify_parts(prior.shards)
        else:
            while len(seals) < len(plan.batches):
                check_budget()
                first = len(seals)
                record = (
                    first_checkpoint
                    if first == 0
                    else trace.call(
                        "checkpoint_probe",
                        read_write_once_private,
                        store,
                        _checkpoint_key(prefix, first),
                    )
                )
                if record is None:
                    break
                progress = _Checkpoint.model_validate_json(record.payload)
                if (
                    progress.plan_sha256 != digest
                    or progress.first != first
                    or first + len(progress.shards) > len(plan.batches)
                ):
                    raise ValueError("historical SIP checkpoint belongs to another plan")
                verify_parts(progress.shards)
            checkpoint_first = len(seals)

        closes = {session.trading_date: session.close_at for session in plan.sessions}
        for index, batch in enumerate(plan.batches[len(seals) :], len(seals)):
            check_budget()
            key = history_shard_key(year, index, through=through)
            end_close = closes[batch.query.end] if through is not None else None
            found = trace.call(
                "shard_probe",
                read_history_shard,
                store,
                key,
                batch=batch,
                plan_sha256=digest,
                through=through,
                end_close_at=end_close,
            )
            if found is None:
                capture = capture_daily_bars(
                    batch.query,
                    request_id=f"sip-history-{year}-{index}-{uuid4().hex}",
                    transport=read_page,
                )
                if not capture.complete:
                    raise _Stopped(
                        "capture_incomplete",
                        capture.failure or "no_receipt",
                        capture.pages[-1].response.status_code
                        if capture.failure == "http_status"
                        else None,
                    )
                check_budget()
                disposition, found = save_history_shard(
                    store,
                    key,
                    batch=batch,
                    plan_sha256=digest,
                    capture=capture,
                    trace=trace,
                    through=through,
                    end_close_at=end_close,
                )
                new_shards += disposition == "saved"
            seals.append(_ShardSeal.from_shard(found))
            if checkpoint_first is not None and len(seals) - checkpoint_first == _CHECKPOINT_SHARDS:
                _save_checkpoint(store, prefix, digest, checkpoint_first, seals, trace)
                checkpoint_first = len(seals)

        if not any(part.priced for part in seals):
            if prior is not None:
                raise LakePublishError("historical SIP completion seal has no usable prices")
            raise _Stopped("no_priced_observations", "verified_no_usable_prices")
        manifest = _Manifest(
            year=year,
            through=through,
            roster_sha256=roster_sha256,
            calendar_sha256=calendar_sha256,
            plan_sha256=digest,
            shards=tuple(seals),
        )
        payload = manifest.payload()
        if saved is None:
            check_budget()
            outcome = _save_proof(store, manifest_key, payload, trace, "manifest")
        else:
            outcome = "already_saved"
        report.update(
            status=outcome, sha256=sha256(payload).hexdigest(), manifest_bytes=len(payload)
        )
        code = 0
    except _Stopped as stop:
        report.update(stop.detail)
        can_checkpoint = True
        code = 1
    except AcquisitionDeadlineExceeded:
        report.update(status="budget_exhausted")
        can_checkpoint = True
        code = 1
    except (ValueError, OSError) as error:
        report.update(status="failed", error_type=type(error).__name__)
        can_checkpoint = True
        code = 1
    except (LakePublishError, R2OperationStopped) as error:
        report.update(status="failed", error_type=type(error).__name__)
        if (stage := trace.stage_for(error)) is not None:
            report["storage_stage"] = stage
        if isinstance(error, R2Error) and error.http_status is not None:
            report["http_status"] = error.http_status
        elif (kind := _statusless_r2_kind(error)) is not None:
            report["storage_failure_kind"] = kind
        code = 1

    if can_checkpoint and checkpoint_first is not None and len(seals) > checkpoint_first:
        # A bounded seal for already-read shards may finish during the workflow's exit margin.
        try:
            _save_checkpoint(store, prefix, digest, checkpoint_first, seals, trace)
        except (ValueError, OSError, LakePublishError, R2OperationStopped) as error:
            report["checkpoint_error_type"] = type(error).__name__
            if (stage := trace.stage_for(error)) is not None:
                report["checkpoint_storage_stage"] = stage
            if isinstance(error, (R2Error, R2OperationStopped)) and error.http_status is not None:
                report["checkpoint_http_status"] = error.http_status
            elif (kind := _statusless_r2_kind(error)) is not None:
                report["checkpoint_failure_kind"] = kind

    verified = sum(shard.expected for shard in seals)
    priced = sum(shard.priced for shard in seals)
    zero_volume = sum(shard.zero_volume for shard in seals)
    report.update(
        source_requests=source_requests,
        shards_verified=len(seals),
        shards_verified_by_head=verified_by_head,
        shards_saved_this_run=new_shards,
        pages_verified=sum(shard.pages for shard in seals),
        expected=expected if expected else None,
        priced=priced,
        zero_volume=zero_volume,
        missing=verified - priced - zero_volume,
        unverified=expected - verified if expected else None,
    )
    return code, report


def _ny_date(value: str) -> date:
    try:
        result = date.fromisoformat(value)
    except ValueError:
        raise argparse.ArgumentTypeError("use YYYY-MM-DD") from None
    if result.isoformat() != value:
        raise argparse.ArgumentTypeError("use YYYY-MM-DD")
    return result


def _now() -> datetime:
    return datetime.now(UTC)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--year", type=int, required=True)
    parser.add_argument(
        "--through",
        type=_ny_date,
        help="a trading date whose New York day has ended; omit for a full year",
    )
    parser.add_argument("--max-shards", type=int, help="optional ceiling for an unfinished period")
    args = parser.parse_args(argv)
    try:
        history_period_prefix(args.year, through=args.through)
        _validate_shard_limit(args.max_shards)
    except ValueError as error:
        parser.error(str(error))
    try:
        with (
            closing(
                Boto3R2Store(
                    bucket=os.environ.get("R2_STORES_BUCKET") or "baibai-stores",
                    verify_put_with_head=False,
                )
            ) as store,
            HTTPTransport(trust_env=False, retries=0) as transport,
        ):
            code, summary = run_history_full(
                store,
                year=args.year,
                through=args.through,
                max_shards=args.max_shards,
                credentials=alpaca_paper_credentials_from_env,
                transport=transport,
                clock=_now,
            )
    except (ValueError, OSError, LakePublishError, R2OperationStopped) as error:
        code = 1
        summary = {"status": "failed", "year": args.year, "error_type": type(error).__name__}
    print(json.dumps(summary, ensure_ascii=False))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
