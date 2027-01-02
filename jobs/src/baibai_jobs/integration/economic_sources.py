"""経済L1を単独正本へ確定し、L2を待たず次回取得inputを発行する。"""

from __future__ import annotations

import argparse
import base64
import filecmp
import json
import os
import re
import shutil
import sqlite3
import stat
import sys
import uuid
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager, suppress
from datetime import date
from functools import partial
from pathlib import Path
from time import perf_counter
from typing import Any, Protocol

from baibai_engine.data_collection.acquisition.policy import acquisition_groups
from baibai_engine.data_collection.providers.tradingview.market_models import MARKET_GROUP
from baibai_engine.data_collection.providers.tradingview.market_receipts import (
    validate_market_handoff,
)
from baibai_engine.data_collection.receipts.native_sources.confirmations import (
    validate_collection_confirmations,
)
from baibai_engine.data_collection.receipts.native_sources.handoff import (
    accept_rechecks,
    validate_handoff,
)
from baibai_engine.data_collection.receipts.native_sources.store import (
    DEFAULT_DB_PATH,
    EconomicSchemaError,
    validate_current_schema,
)
from baibai_engine.storage.json import write_json_atomic
from baibai_engine.storage.objects.r2 import (
    Boto3R2Store,
    LakeCASConflict,
    LakePublishError,
    PinnedDownloadStore,
    R2Error,
    RemoteObject,
)
from baibai_engine.storage.snapshots.keys import validate_sha256
from baibai_engine.storage.snapshots.sources import sha256_file, stream_checksums, upload_checksums
from baibai_engine.storage.sqlite.merge import MergeError
from baibai_engine.storage.sqlite.snapshot import create_snapshot
from baibai_jobs.acquisition.economic_input_retirement import (
    EconomicRetirementDeferred,
    temporary_economic_input_failure,
)
from baibai_jobs.acquisition.economic_staging import FRED_HANDOFF_NAMESPACE, stage_prefix
from baibai_jobs.acquisition.receipts import (
    ReceiptStore,
    available_handoffs,
    download_fixed,
    seal_integrated,
)
from baibai_jobs.acquisition.source_inputs import GuardedInputStore, publish_input
from baibai_jobs.integration.native_source_merge import merge_stores, verify_stores
from baibai_jobs.publication.lease import _load_handle, verify_held

KEY = "indicators.sqlite"
type CanonicalCopy = tuple[Path, str, str]


class EconomicIntegrationStore(PinnedDownloadStore, ReceiptStore, Protocol):
    """Read mutable canonical bytes and consume fixed source handoffs."""


class FredSelectionError(ValueError):
    """The requested fixed receipt cannot be selected without bypassing its source order."""


def _selected_handoffs(
    store: ReceiptStore, fred_handoff: tuple[str, str] | None
) -> list[dict[str, object]]:
    if fred_handoff is None:
        return available_handoffs(store, market=False)
    entries = available_handoffs(store, source="economic-fred_csv", market=False)
    # An invalid manifest/marker may have no known clock or even a wrong declared source.
    if any(entry.get("invalid") and "started_at" not in entry for entry in entries):
        raise FredSelectionError("FRED receipt ordering is unresolved; use normal recovery")
    if (
        not entries
        or (entries[0]["stage_id"], entries[0]["manifest_sha256"]) != fred_handoff
        or entries[0].get("invalid")
        or entries[0].get("late_before_integrated")
    ):
        raise FredSelectionError("selected FRED receipt is not the first valid pending handoff")
    return entries[:1]


def _validate_canonical_file(path: Path) -> None:
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        validate_current_schema(conn)
        validate_collection_confirmations(conn)


def _reuse_canonical_copy(copy: CanonicalCopy, path: Path, current: RemoteObject) -> bool:
    """Admit only a caller-pinned exact previous canonical body, not a local cache."""
    source, etag, digest = copy
    if (
        re.fullmatch(r"[0-9a-f]{32}", current.etag) is None
        or etag not in (current.etag, f'"{current.etag}"')
        or current.size <= 0
        or not source.is_file()
        or source.is_symlink()
    ):
        return False
    try:
        # Hash the bytes as they enter the private staging copy, never a
        # caller-owned file during the merge.
        with source.open("rb") as original:
            state = os.fstat(original.fileno())
            if not stat.S_ISREG(state.st_mode) or state.st_size != current.size:
                return False
            with path.open("xb") as target:
                sha256, md5, size = stream_checksums(original, copy_to=target.write)
                target.flush()
                os.fsync(target.fileno())
        return (
            size == current.size
            and sha256 == digest
            and base64.b64decode(md5).hex() == current.etag
            and current.metadata.get("sha256", sha256) == sha256
            and current.metadata.get("content-md5", md5) == md5
        )
    except FileExistsError:
        raise
    except OSError:
        return False


def read_canonical(
    store: PinnedDownloadStore,
    path: Path,
    *,
    canonical_copy: CanonicalCopy | None = None,
    log_base: bool = False,
) -> RemoteObject:
    """Read one fixed canonical economic store, checking its generation and schema."""
    started = perf_counter()
    before = store.head(KEY)
    if before is None:
        raise ValueError("economic canonical is missing; provision it explicitly")
    reused = False
    if canonical_copy is not None:
        if path.exists() or path.is_symlink():
            raise FileExistsError("canonical copy requires a fresh attempt path")
        reused = _reuse_canonical_copy(canonical_copy, path, before)
        if not reused:
            path.unlink(missing_ok=True)
    if not reused:
        store.download_file(KEY, path, expect_bytes=before.size, expect_etag=before.etag)
    after = store.head(KEY)
    if (
        after is None
        or after.etag != before.etag
        or after.size != before.size
        or path.stat().st_size != before.size
    ):
        raise LakePublishError("economic canonical changed during download")
    _validate_canonical_file(path)
    if log_base and canonical_copy is not None:
        _log_timing("canonical_base", started, "reused" if reused else "downloaded")
    return after


def _publish_current(
    store: PinnedDownloadStore,
    path: Path,
    readback: Path,
    *,
    expected: str,
    before_put: Callable[[], None],
) -> RemoteObject:
    _validate_canonical_file(path)
    digest, content_md5, _ = upload_checksums(path)
    before_put()
    with suppress(LakePublishError):
        store.put_file(
            KEY,
            path,
            sha256=digest,
            content_md5=content_md5,
            content_type="application/vnd.sqlite3",
            if_match=expected,
        )
    remote = read_canonical(store, readback)
    if sha256_file(readback) != digest:
        raise LakePublishError(f"economic PUT is not confirmed: {KEY}; keep original handoffs")
    return remote


def _log_timing(
    phase: str,
    started: float,
    outcome: str,
    *,
    group: str | None = None,
    measurements: dict[str, tuple[int, float]] | None = None,
) -> None:
    if sys.stderr is None:
        return
    details = f" group={group}" if group is not None else ""
    details += f" outcome={outcome} elapsed_seconds={perf_counter() - started:.3f}"
    if measurements is not None:
        for name in ("export", "confirm"):
            count, elapsed = measurements.get(name, (0, 0.0))
            details += f" {name}_count={count} {name}_elapsed_seconds={elapsed:.3f}"
    with suppress(OSError, ValueError):
        print(f"economic L1 handoff: phase={phase}{details}", file=sys.stderr, flush=True)


@contextmanager
def _publication_phase(
    phase: str,
    *,
    enabled: bool,
    measurements: dict[str, tuple[int, float]] | None = None,
) -> Iterator[None]:
    if not enabled:
        yield
        return
    started = perf_counter()
    outcome = "failed"
    try:
        yield
        outcome = "completed"
    finally:
        if measurements is None:
            _log_timing(phase, started, outcome)
        else:
            count, elapsed = measurements.get(phase, (0, 0.0))
            measurements[phase] = (count + 1, elapsed + (perf_counter() - started))


def _discard_completed_copies(
    *, base: Path, candidate: Path, readback: Path, database: Path
) -> None:
    """Retire only this successful attempt's derived copies, not evidence or L2 output."""

    def retained(path: Path, error: OSError) -> None:
        # Publication is already confirmed. A local cleanup problem is not a reason to retry.
        with suppress(OSError, ValueError):
            print(
                f"economic transient cleanup: retained {path.name} ({type(error).__name__})",
                file=sys.stderr,
            )

    try:
        # A SQLite snapshot is logically equal but need not be byte-identical to the
        # canonical R2 readback. Keep that exact current body if the output differs.
        same_wire = filecmp.cmp(database, readback, shallow=False)
        output = database.resolve()
    except OSError as error:
        retained(readback, error)
        return
    for path in dict.fromkeys((base, candidate, readback)):
        try:
            if (path == readback and not same_wire) or path.resolve() == output:
                continue
            path.unlink(missing_ok=True)
        except OSError as error:
            retained(path, error)


def integrate(
    store: EconomicIntegrationStore,
    directory: Path,
    *,
    database: Path,
    asof: date,
    lease_handle: Path,
    log_publication: bool = False,
    fred_handoff: tuple[str, str] | None = None,
    canonical_copy: CanonicalCopy | None = None,
) -> dict[str, Any]:
    """Resume from originals; deduplicated unsealed rechecks may need explicit review."""
    if canonical_copy is not None:
        _, etag, digest = canonical_copy
        validate_sha256(digest)
        version = etag[1:-1] if etag.startswith('"') and etag.endswith('"') else etag
        if re.fullmatch(r"[A-Za-z0-9._:-]+", version) is None or version in ("None", "null"):
            raise ValueError("canonical copy requires a previously received ETag")
    if database.exists():
        raise FileExistsError("economic integration requires a fresh execution output")
    if fred_handoff is not None:
        stage_id, digest = fred_handoff
        stage_prefix(stage_id, namespace=FRED_HANDOFF_NAMESPACE)
        validate_sha256(digest)
    handle = _load_handle(lease_handle)
    verify_held(store, handle)
    # A new attempt cannot collide with an interrupted input's immutable manifest.
    identity = uuid.uuid4().hex
    work = directory / identity
    work.mkdir(parents=True, exist_ok=False)
    entries = _selected_handoffs(store, fred_handoff)
    write_json_atomic(work / "plan.json", {"handoffs": entries})
    base = work / "base.sqlite"
    original = read_canonical(store, base, canonical_copy=canonical_copy, log_base=log_publication)
    canonical = base
    if entries:
        canonical = work / "canonical.sqlite"
        shutil.copyfile(base, canonical)
    outcomes: list[dict[str, Any]] = []
    validation_seconds: list[float] | None = [] if log_publication else None
    for index, entry in enumerate(entries):
        packet = work / f"receipt-{index:05d}"
        result: dict[str, Any] = {}
        applied, failed = False, False
        if entry.get("invalid") or entry.get("late_before_integrated"):
            result["reason"] = (
                "invalid_handoff"
                if entry.get("invalid")
                else "older_than_integrated_source_watermark"
            )
            failed = True
        else:
            try:
                download_fixed(store, entry, packet)
                group = str(entry["source"]).removeprefix("economic-")
                try:
                    if group == MARKET_GROUP:
                        validate_market_handoff(packet, canonical=canonical)
                    else:
                        validate_handoff(packet, group)
                except sqlite3.DatabaseError as error:
                    raise ValueError("invalid economic source SQLite receipt") from error
                accepted = packet / "accepted.sqlite"
                result = accept_rechecks(packet / "receipts.sqlite", canonical, accepted)
                merge_stores(
                    accepted,
                    canonical,
                    validation_seconds=validation_seconds,
                    verified_untouched_sources=True,
                )
                applied = True
                failed = bool(result["late_recovery_required"])
                source_report = json.loads((packet / "result.json").read_text())
                result["acquisition_failures"] = [
                    {
                        "source_id": row["source_id"],
                        "status": "failed",
                        **{
                            key: row[key]
                            for key in ("http_status", "error_types", "blocked_by_source_id")
                            if key in row
                        },
                    }
                    for row in source_report["sources"]
                    if row.get("status") == "failed"
                ]
                result["acquisition_issues"] = [
                    row["source_id"] + ":history_recovery_required"
                    for row in source_report["sources"]
                    if row.get("history_recovery_required") is True
                ]
            except (R2Error, LakeCASConflict):
                raise
            except (
                KeyError,
                TypeError,
                ValueError,
                LakePublishError,
                MergeError,
                EconomicSchemaError,
                sqlite3.IntegrityError,
            ) as error:
                result = {"reason": type(error).__name__}
                failed = True
        outcomes.append(
            {
                "entry": entry,
                "result": result,
                "applied": applied,
                "failed": failed,
                "recovery": failed,
            }
        )
    if validation_seconds is not None and sys.stderr is not None:
        with suppress(OSError, ValueError):
            print(
                "economic L1 handoff: phase=validate_collection_confirmations "
                f"checks={len(validation_seconds)} elapsed_seconds={sum(validation_seconds):.3f}",
                file=sys.stderr,
                flush=True,
            )
    report: dict[str, Any] = {
        "asof": asof.isoformat(),
        "handoffs": outcomes,
        "extractions": {},
        "external": None,
        "external_failed": [],
        "l1_published": False,
    }
    write_json_atomic(directory / "applied.json", report)
    candidate = canonical
    if any(outcome["applied"] for outcome in outcomes):
        candidate = work / "candidate.sqlite"
        create_snapshot(canonical, candidate)
        # Retry is from the fixed handoffs, not this working copy of the sealed candidate.
        with suppress(OSError):
            canonical.unlink()

    def before_canonical_put() -> None:
        verify_held(store, handle)
        current = store.head(KEY)
        if current is None or current.etag != original.etag:
            raise LakeCASConflict("economic canonical changed before publication")

    published, readback = original, base
    # Both frozen files belong to this unique attempt. Hash only for the actual PUT/readback.
    if candidate != base and not filecmp.cmp(candidate, base, shallow=False):
        readback = work / "readback.sqlite"
        published = _publish_current(
            store,
            candidate,
            readback,
            expected=original.etag,
            before_put=before_canonical_put,
        )
    else:
        # The unchanged base was already read and validated under this same ETag.
        before_canonical_put()
    generations = {"economic_etag": published.etag}
    report.update(l1_published=True, canonical_generations=generations)
    write_json_atomic(directory / "applied.json", report)
    if log_publication:
        # Emit only this actual readback, never a previous attempt's local report.
        print(json.dumps(report, sort_keys=True), flush=True)
    with _publication_phase("verify_accepted_handoffs", enabled=log_publication):
        for index, outcome in enumerate(outcomes):
            if outcome["applied"]:
                verify_stores(work / f"receipt-{index:05d}" / "accepted.sqlite", readback)

    def before_put() -> None:
        verify_held(store, handle)
        current = store.head(KEY)
        if current is None or current.etag != published.etag:
            raise LakeCASConflict("economic canonical changed before source-state publication")

    with _publication_phase("verify_owner_before_snapshot", enabled=log_publication):
        before_put()
    # L2 receives these verified bytes, never an empty fallback or another latest read.
    with _publication_phase("l2_snapshot", enabled=log_publication):
        database.parent.mkdir(parents=True, exist_ok=True)
        create_snapshot(readback, database)
    guarded = GuardedInputStore(store, before_put)
    # Ordered sealing: do not pass a failed write and advance the same source watermark.
    with _publication_phase("seal_handoffs", enabled=log_publication):
        for outcome in outcomes:
            if not outcome["entry"].get("invalid"):
                seal_integrated(
                    guarded, outcome["entry"], generations=generations, recovery=outcome["recovery"]
                )
        report["l1_sealed"] = True
        write_json_atomic(directory / "applied.json", report)
    updated: list[str] = []
    reused: list[str] = []
    retirement_pending: dict[str, str] = {}
    # Resume all groups from the current verified readback on each run.
    groups = ["economic-" + group for group in acquisition_groups()]
    for index, name in enumerate(groups):
        started = perf_counter() if log_publication else 0.0
        phase_measurements: dict[str, tuple[int, float]] = {}
        input_outcome = "failed"
        try:
            stage = publish_input(
                guarded,
                economic=readback,
                identity=identity,
                asof=asof,
                generations=generations,
                group=name,
                economic_readback=work / ("input-" + name.removeprefix("economic-")),
                measure_phase=(
                    partial(_publication_phase, enabled=True, measurements=phase_measurements)
                    if log_publication
                    else None
                ),
            )
        except EconomicRetirementDeferred as error:
            accepted_stage = error.accepted_stage
            retirement_pending[name] = "verified_successor" if accepted_stage else "advance_blocked"
            input_outcome = "retirement_" + retirement_pending[name]
            if accepted_stage is None:
                continue
            stage = accepted_stage
        except R2Error as error:
            reason = temporary_economic_input_failure(error)
            if reason is None:
                raise
            # The previous PUT may have succeeded. Do not retry, infer the pointer,
            # or issue further acquisition inputs during a possible outage.
            input_outcome = "publication_deferred"
            report["inputs_publication_deferred"] = {
                "unconfirmed_group": name,
                "reason": reason,
                "not_attempted": groups[index + 1 :],
            }
            break
        else:
            input_outcome = "updated" if stage == f"{name}-{identity}" else "reused"
        finally:
            if log_publication:
                _log_timing(
                    "source_input",
                    started,
                    input_outcome,
                    group=name,
                    measurements=phase_measurements,
                )
        (updated if stage == f"{name}-{identity}" else reused).append(name)
    # Even a deferred input requires the lease and economic canonical to remain current.
    with _publication_phase("verify_owner_after_inputs", enabled=log_publication):
        before_put()
    report.update(inputs_updated=updated, inputs_reused=reused)
    if retirement_pending:
        report["inputs_retirement_pending"] = retirement_pending
    write_json_atomic(directory / "applied.json", report)
    if (
        report["l1_published"]
        and report["l1_sealed"]
        and not report.get("inputs_publication_deferred")
        and not retirement_pending
        and len(updated) + len(reused) == len(groups)
        and not any(
            outcome["failed"]
            or outcome["recovery"]
            or outcome["result"].get("acquisition_failures")
            or outcome["result"].get("acquisition_issues")
            for outcome in outcomes
        )
    ):
        _discard_completed_copies(
            base=base, candidate=candidate, readback=readback, database=database
        )
    return report


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", type=Path, required=True)
    parser.add_argument("--db", type=Path, default=DEFAULT_DB_PATH)
    parser.add_argument("--asof", type=date.fromisoformat, required=True)
    parser.add_argument("--lease-handle", type=Path, required=True)
    parser.add_argument(
        "--canonical-copy",
        nargs=3,
        metavar=("PATH", "ETAG", "SHA256"),
        help="reuse a pinned previous canonical readback when its current HEAD still matches",
    )
    parser.add_argument(
        "--fred-handoff",
        nargs=2,
        metavar=("STAGE_ID", "MANIFEST_SHA256"),
        help="integrate only the exact first pending live FRED handoff under the same lease",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    store = Boto3R2Store(bucket=os.environ.get("R2_STORES_BUCKET") or "baibai-stores")
    try:
        report = integrate(
            store,
            args.directory,
            database=args.db,
            asof=args.asof,
            lease_handle=args.lease_handle,
            log_publication=True,
            fred_handoff=(args.fred_handoff[0], args.fred_handoff[1])
            if args.fred_handoff is not None
            else None,
            canonical_copy=(
                Path(args.canonical_copy[0]),
                args.canonical_copy[1],
                args.canonical_copy[2],
            )
            if args.canonical_copy is not None
            else None,
        )
        print(json.dumps(report, sort_keys=True))
        return 0
    except FredSelectionError as error:
        print(f"FRED handoff not selected: {error}", file=sys.stderr)
        return 1
    except Exception as error:
        print(
            f"economic L1 integration failed: {type(error).__name__}; "
            "retained handoffs resume on the next cycle",
            file=sys.stderr,
        )
        return 1
    finally:
        store.close()


if __name__ == "__main__":
    raise SystemExit(main())
