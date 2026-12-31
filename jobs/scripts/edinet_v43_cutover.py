"""One-use v42/v60 → v43/v61 migration of the daily runner's private Market.

Old checkout preflight and new checkout transform deliberately use their own
strict native readers. Neither stage can publish, retire or delete R2 data.
Remove this script and its explicit workflow mode after accepted rollout.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
from collections.abc import Callable
from contextlib import closing
from dataclasses import asdict
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from baibai_engine.data_collection.providers.edinet.selection import select_document_candidates
from baibai_engine.machine_analysis.generation.contracts import InputSnapshot
from baibai_engine.machine_analysis.generation.edinet_inputs import (
    read_edinet_input,
    same_edinet_membership,
)
from baibai_engine.machine_analysis.observations.disclosures.edinet_document_store import (
    read_observed_documents,
)
from baibai_engine.machine_analysis.observations.financials.edinet_metrics.planning import (
    make_metric_extraction_plan,
    read_retained_metric_document_tickers,
)
from baibai_engine.machine_analysis.observations.financials.edinet_metrics.revision import (
    EDINET_METRIC_REVISION,
)
from baibai_engine.machine_analysis.observations.financials.edinet_metrics.store import (
    EDINETMetricBaseline,
    read_edinet_metric_baseline,
)
from baibai_engine.storage.json import write_json_atomic
from baibai_engine.storage.objects.r2 import Boto3R2Store, ObjectStore
from baibai_engine.storage.snapshots.objects import LocalMirrorSource
from baibai_engine.storage.snapshots.reader import resolve_release
from baibai_engine.storage.snapshots.release import LakeReleasePointer
from baibai_engine.storage.snapshots.retained_rows import RowSetDigest
from baibai_engine.storage.snapshots.sources import sha256_file
from baibai_engine.storage.sqlite.snapshot import validate_snapshot
from baibai_engine.storage.sqlite.source_cache.coverage import range_covered
from baibai_engine.storage.sqlite.source_cache.lake_origin import (
    LakeStoreOrigin,
    read_lake_store_origin_from_connection,
)
from baibai_engine.storage.sqlite.source_cache.read import connect_read_only
from baibai_engine.storage.sqlite.source_cache.schema import (
    SQLITE_SCHEMA_VERSION,
    transfer_schema_shape,
    validate_current_schema,
)
from baibai_jobs.integration.edinet_list_native import project_execution_lists
from baibai_jobs.integration.edinet_metric_acceptance import decode_acceptance, require_fixed_pair
from baibai_jobs.publication.lease import _load_handle, verify_held
from baibai_jobs.publication.machine_current import (
    read_machine_current,
    require_market_origin,
    require_runs_model_base,
)
from baibai_jobs.publication.machine_origin import current_daily_run
from baibai_jobs.publication.snapshot_release import resolve_machine_lake

OLD_REVISION = "edinet-metrics-v42-completed-treasury-disposal"
NEW_REVISION = "edinet-metrics-v43-currency-capex-sign-operating-revenue-zip-isolation"
OLD_SCHEMA = 60
NEW_SCHEMA = 61


def _digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()


def _scope_digest(baseline: EDINETMetricBaseline) -> str:
    # Source identity/marker provenance only. Financial values are deliberately
    # absent because v43 corrects their interpretation.
    return _digest(
        [
            (
                ticker,
                row.record.source_doc_id,
                row.record.document_type,
                row.source_document_revision,
                row.record.source_submit_datetime,
                row.record.source_period_start,
                row.record.source_period_end,
                sorted(
                    r
                    for r in row.record.failure_reasons
                    if r.startswith("document_event_quarantined:")
                ),
            )
            for ticker, row in sorted(baseline.rows.items())
        ]
    )


def _scratch(path: Path) -> None:
    if not path.is_file() or path.is_symlink() or path.stat().st_nlink != 1:
        raise ValueError("cutover requires the exclusive regular daily working file")
    for suffix in ("-wal", "-journal", "-shm"):
        sidecar = path.with_name(path.name + suffix)
        if sidecar.exists() and sidecar.stat().st_size:
            raise ValueError("close SQLite handles before v43 cutover")


def _fingerprints(
    db: sqlite3.Connection, *, lists_only: bool = False
) -> dict[str, tuple[int, str]]:
    # Names come from the exact native schema, not an external input.
    _, columns = transfer_schema_shape()
    result = {}
    for table in sorted(columns):
        if table == "edinet_metrics" or (
            lists_only
            and table not in {"edinet_documents", "edinet_document_lists", "source_coverage"}
        ):
            continue
        where = " WHERE source!='edinet_metrics'" if table == "source_coverage" else ""
        digest = RowSetDigest()
        digest.add(db.execute(f'SELECT * FROM "{table}"{where}'))  # nosec B608
        result[table] = digest.result()
    return result


def _current(
    store: ObjectStore, *, origin: LakeStoreOrigin, while_held: Callable[[], None]
) -> tuple[LakeReleasePointer, str, str]:
    while_held()
    current = read_machine_current(store)
    pointer = current.pointer
    if (
        pointer is None
        or current.payload is None
        or current.precondition.etag is None
        or (pointer.release_id, pointer.manifest_sha256)
        != (origin.release_id, origin.release_manifest_sha256)
    ):
        raise ValueError("incumbent Machine changed since the reviewed cutover")
    return pointer, current.precondition.etag, hashlib.sha256(current.payload).hexdigest()


def _conditions(raw: str) -> dict[str, Any]:
    expected = decode_acceptance(raw)
    if expected["extractor_revision"] != NEW_REVISION:
        raise ValueError("cutover requires the reviewed v43 acceptance conditions")
    return expected


def preflight(
    store: ObjectStore,
    *,
    market: Path,
    runs: Path,
    mirror: Path,
    plan: str,
    raw_conditions: str,
    origin: LakeStoreOrigin,
    while_held: Callable[[], None],
    lookback_days: int = 540,
) -> dict[str, object]:
    if SQLITE_SCHEMA_VERSION != OLD_SCHEMA or EDINET_METRIC_REVISION != OLD_REVISION:
        raise ValueError("preflight requires the exact v42 native reader")
    _scratch(market)
    _scratch(runs)
    if validate_snapshot(market, full_integrity=True) != OLD_SCHEMA:
        raise ValueError("expected previously native-hydrated v60 Market")
    expected = _conditions(raw_conditions)
    asof = date.fromisoformat(expected["as_of"])
    pointer, etag, pointer_sha = _current(store, origin=origin, while_held=while_held)
    require_market_origin(pointer, market)
    resolve_machine_lake(LocalMirrorSource(mirror), pointer)
    previous = require_runs_model_base(pointer, runs).generation
    prior_input = previous.inputs.get("edinet")
    inputs = json.loads(plan)
    if set(inputs) != {"handoffs", "edinet_input", "external", "external_failed"} or any(
        inputs[field] != [] for field in ("handoffs", "external", "external_failed")
    ):
        raise ValueError("schema cutover requires an isolated fixed EDINET source plan")
    fixed = read_edinet_input(store, InputSnapshot.model_validate(inputs["edinet_input"]))
    require_fixed_pair(expected, fixed)
    if (
        previous.as_of != asof
        or prior_input is None
        or not same_edinet_membership(store, prior_input, fixed)
    ):
        raise ValueError("cutover fixed EDINET input/date differs from incumbent Models")
    # Reproduce the same projected lists with the old owner's existing checked
    # originals, without installing a new permanent raw-receipt cache.
    with closing(connect_read_only(market)) as db:
        before_lists = _fingerprints(db, lists_only=True)
    list_report, evidence = project_execution_lists(fixed.lists, market)
    with closing(connect_read_only(market)) as db:
        after_lists = _fingerprints(db, lists_only=True)
        available = db.execute(
            "SELECT MAX(coverage_end) FROM source_coverage WHERE source='edinet_documents' "
            "AND status='ok' AND coverage_end<=?",
            (asof.isoformat(),),
        ).fetchone()[0]
        first = asof - timedelta(days=lookback_days)
        covered = range_covered(db, "edinet_documents", first, asof)
        documents = read_observed_documents(db, through=asof)
    if (
        before_lists != after_lists
        or list_report["exit_code"]
        or available != asof.isoformat()
        or not covered
        or any(day <= asof.isoformat() for day in evidence.failed_days)
    ):
        raise ValueError("incumbent fixed document projection/window differs")
    baseline = read_edinet_metric_baseline(market, asof)
    if (
        baseline is None
        or baseline.asof_date != asof
        or baseline.coverage_status != "ok"
        or any(row.extractor_revision != OLD_REVISION for row in baseline.rows.values())
    ):
        raise ValueError("cutover requires complete exact v42 accepted metric baseline")
    selection = select_document_candidates(documents, origin_start=first)
    retained = read_retained_metric_document_tickers(
        market, selection=selection, through=asof, fixed_list_evidence=evidence
    )
    warm = make_metric_extraction_plan(
        selection=selection,
        baseline=baseline,
        extractor_revision=NEW_REVISION,
        retained_tickers_by_doc=retained,
    )
    cold = make_metric_extraction_plan(
        selection=selection,
        baseline=None,
        extractor_revision=NEW_REVISION,
        retained_tickers_by_doc=retained,
    )
    missing = [
        row.doc_id
        for row in cold.archive_candidates
        if (row.doc_id, 5) not in fixed.archives.archive_keys
    ]
    if (
        warm.events_by_ticker != cold.events_by_ticker
        or warm.archive_candidates != cold.archive_candidates
        or warm.reusable_records
        or cold.reusable_records
        or set(baseline.rows) != set(selection.candidates) | cold.events_by_ticker.keys()
        or missing
    ):
        raise ValueError("cold rebuild differs in selected issuer/archive/quarantine scope")
    # Check exact marker metadata too: an uncaptured omitted origin may have no
    # current candidate, so a cold rebuild cannot recreate its prior provenance.
    for ticker, row in baseline.rows.items():
        record = row.record
        saved_reasons = sorted(
            r for r in record.failure_reasons if r.startswith("document_event_quarantined:")
        )
        events = sorted(
            cold.events_by_ticker.get(ticker, ()),
            key=lambda e: (e.doc_id, e.event_type, e.target_doc_id or ""),
        )
        reasons = sorted(
            f"document_event_quarantined:{event.event_type}:{event.doc_id}" for event in events
        )
        if saved_reasons != reasons:
            raise ValueError(f"saved quarantine marker differs: {ticker}")
        if events:
            event = events[0]
            candidate = selection.candidates.get(ticker)
            old = (
                record.source_doc_id,
                record.document_type,
                record.source_submit_datetime,
                record.source_period_start,
                record.source_period_end,
            )
            new = (
                event.target_doc_id or event.doc_id,
                candidate.doc_type_code if candidate else event.document_type,
                candidate.submit_datetime if candidate else None,
                candidate.period_start if candidate else None,
                candidate.period_end if candidate else None,
            )
            if old != new:
                raise ValueError(f"cold quarantine metadata differs: {ticker}")
    # No numerical metric values enter this evidence. Bind the exact working
    # files, plan, approval and held incumbent to the subsequent scratch transaction.
    _scratch(market)
    if _current(store, origin=origin, while_held=while_held)[1:] != (
        etag,
        pointer_sha,
    ):
        raise ValueError("incumbent changed during cutover preflight")
    return {
        "status": "verified",
        "old_schema": OLD_SCHEMA,
        "new_revision": NEW_REVISION,
        "origin": asdict(origin),
        "pointer_etag": etag,
        "pointer_sha256": pointer_sha,
        "market_sha256": sha256_file(market),
        "runs_sha256": sha256_file(runs),
        "plan_sha256": hashlib.sha256(plan.encode()).hexdigest(),
        "conditions_sha256": hashlib.sha256(raw_conditions.encode()).hexdigest(),
        "old_count": len(baseline.rows),
        "old_scope_sha256": _scope_digest(baseline),
        "archive_count": len(cold.archive_candidates),
        "quarantine_event_count": len(selection.quarantined_events),
        "quarantine_ticker_count": len(cold.events_by_ticker),
        "archive_selection_sha256": _digest([asdict(row) for row in cold.archive_candidates]),
        "retained_identity_sha256": _digest({k: sorted(v) for k, v in retained.items()}),
    }


def transform(
    store: ObjectStore,
    *,
    market: Path,
    runs: Path,
    plan: str,
    raw_conditions: str,
    origin: LakeStoreOrigin,
    while_held: Callable[[], None],
    proof: dict[str, Any],
) -> dict[str, object]:
    if SQLITE_SCHEMA_VERSION != NEW_SCHEMA or EDINET_METRIC_REVISION != NEW_REVISION:
        raise ValueError("transform requires the reviewed v43 native schema")
    _conditions(raw_conditions)
    _scratch(market)
    _scratch(runs)
    pointer, etag, pointer_sha = _current(store, origin=origin, while_held=while_held)
    require_market_origin(pointer, market)
    if (
        proof.get("status") != "verified"
        or proof.get("old_schema") != OLD_SCHEMA
        or proof.get("new_revision") != NEW_REVISION
        or proof.get("origin") != asdict(origin)
        or proof.get("pointer_etag") != etag
        or proof.get("pointer_sha256") != pointer_sha
        or proof.get("market_sha256") != sha256_file(market)
        or proof.get("runs_sha256") != sha256_file(runs)
        or proof.get("plan_sha256") != hashlib.sha256(plan.encode()).hexdigest()
        or proof.get("conditions_sha256") != hashlib.sha256(raw_conditions.encode()).hexdigest()
    ):
        raise ValueError("cutover preflight no longer proves this exact pair and scratch")
    with closing(
        sqlite3.connect(market.resolve().as_uri() + "?mode=rw", uri=True, isolation_level=None)
    ) as db:
        db.execute("BEGIN IMMEDIATE")
        try:
            if db.execute("PRAGMA user_version").fetchone() != (OLD_SCHEMA,):
                raise ValueError("cutover scratch is not v60")
            before = _fingerprints(db)
            db.execute("DELETE FROM edinet_metrics")
            db.execute("DELETE FROM source_coverage WHERE source='edinet_metrics'")
            db.execute("ALTER TABLE edinet_metrics ADD COLUMN reported_cash_currency_contrast TEXT")
            db.execute("PRAGMA user_version=61")
            validate_current_schema(db)
            objects, columns = transfer_schema_shape()
            actual = frozenset(
                db.execute(
                    "SELECT type,name,tbl_name,CASE WHEN type='index' THEN sql END "
                    "FROM sqlite_schema"
                )
            )
            if actual != objects or any(
                tuple(db.execute(f'PRAGMA table_xinfo("{name}")')) != shape
                for name, shape in columns.items()
            ):
                raise ValueError("cutover scratch does not match the exact new transfer shape")
            if (
                db.execute("PRAGMA integrity_check").fetchone() != ("ok",)
                or db.execute("PRAGMA foreign_key_check").fetchone()
                or db.execute("SELECT COUNT(*) FROM edinet_metrics").fetchone() != (0,)
                or db.execute(
                    "SELECT COUNT(*) FROM source_coverage WHERE source='edinet_metrics'"
                ).fetchone()
                != (0,)
                or read_lake_store_origin_from_connection(db) != origin
                or _fingerprints(db) != before
            ):
                raise ValueError("cutover scratch changed non-metric content or failed integrity")
            if _current(store, origin=origin, while_held=while_held)[1:] != (
                etag,
                pointer_sha,
            ):
                raise ValueError("incumbent changed before scratch commit")
            db.commit()
        except BaseException:
            db.rollback()
            raise
    if validate_snapshot(market) != NEW_SCHEMA:
        raise ValueError("transformed scratch failed new schema validation")
    while_held()
    return {
        "status": "transformed",
        "schema": NEW_SCHEMA,
        "preserved_tables": len(before),
        "origin": asdict(origin),
        "market_sha256": sha256_file(market),
    }


def apply_transformed(
    store: Boto3R2Store,
    *,
    market: Path,
    runs: Path,
    mirror: Path,
    plan_path: Path,
    raw_conditions: str,
    origin: LakeStoreOrigin,
    while_held: Callable[[], None],
    proof: dict[str, Any],
) -> dict[str, object]:
    # This caller is the only exceptional predecessor route. The normal source
    # integration command retains its strict current Lake policy.
    from baibai_jobs.integration.sources import _apply_plan, _apply_summary, _read_plan

    expected = _conditions(raw_conditions)
    _scratch(market)
    _scratch(runs)
    pointer, etag, pointer_sha = _current(store, origin=origin, while_held=while_held)
    require_market_origin(pointer, market)
    if (
        SQLITE_SCHEMA_VERSION != NEW_SCHEMA
        or EDINET_METRIC_REVISION != NEW_REVISION
        or proof.get("status") != "transformed"
        or proof.get("new_revision") != NEW_REVISION
        or proof.get("origin") != asdict(origin)
        or proof.get("pointer_etag") != etag
        or proof.get("pointer_sha256") != pointer_sha
        or proof.get("transformed_market_sha256") != sha256_file(market)
        or proof.get("runs_sha256") != sha256_file(runs)
        or proof.get("plan_sha256") != hashlib.sha256(plan_path.read_text().encode()).hexdigest()
        or proof.get("conditions_sha256") != hashlib.sha256(raw_conditions.encode()).hexdigest()
    ):
        raise ValueError("transformed cutover no longer proves exact scratch and incumbent")
    predecessor = resolve_release(
        LocalMirrorSource(mirror),
        origin.release_id,
        manifest_sha256=origin.release_manifest_sha256,
    )
    while_held()
    report = _apply_plan(
        store,
        plan_path.parent,
        market=market,
        asof=date.fromisoformat(expected["as_of"]),
        plan=_read_plan(plan_path.parent),
        raw_acceptance=raw_conditions,
        mirror=mirror,
        migration_predecessor=predecessor,
    )
    baseline = read_edinet_metric_baseline(market, date.fromisoformat(expected["as_of"]))
    if (
        baseline is None
        or baseline.asof_date.isoformat() != expected["as_of"]
        or baseline.coverage_status != "ok"
        or len(baseline.rows) != proof.get("old_count")
        or _scope_digest(baseline) != proof.get("old_scope_sha256")
        or any(row.extractor_revision != NEW_REVISION for row in baseline.rows.values())
    ):
        raise ValueError("v43 rebuild does not preserve admitted source and marker scope")
    while_held()
    return _apply_summary(report)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", choices=("preflight", "transform", "apply"))
    for name in ("market", "runs", "mirror", "plan", "conditions", "lease-handle", "proof"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--old-release", required=True)
    parser.add_argument("--old-release-sha256", required=True)
    parser.add_argument("--bucket", required=True)
    args = parser.parse_args()
    # This temporary command is only available to the genuine manual daily
    # workflow. The private path and lease are never obtained from dispatch text.
    run_id = current_daily_run()
    if os.environ.get("GITHUB_EVENT_NAME") != "workflow_dispatch":
        raise ValueError("v43 cutover is explicit manual daily only")
    workspace = Path(os.environ["GITHUB_WORKSPACE"])
    if (
        args.market.resolve() != (workspace / "stores/market/market.sqlite").resolve()
        or args.runs.resolve() != (workspace / "stores/screening/runs.sqlite").resolve()
    ):
        raise ValueError("cutover only accepts this runner's disposable daily paths")
    if (
        args.mirror.resolve() != (workspace / "stores").resolve()
        or args.plan.name != "plan.json"
        or args.plan.parent.resolve() != (Path(os.environ["RUNNER_TEMP"]) / "integration").resolve()
    ):
        raise ValueError("cutover requires the exact native daily mirror and integration plan")
    handle = _load_handle(args.lease_handle)
    if handle.purpose != "daily":
        raise ValueError("cutover requires the active daily publication lease")
    origin = LakeStoreOrigin(args.old_release, args.old_release_sha256)
    with closing(Boto3R2Store(bucket=args.bucket)) as store:

        def held() -> None:
            verify_held(store, handle)

        plan = args.plan.read_text()
        raw_conditions = args.conditions.read_text()
        if args.stage == "preflight":
            if args.proof.exists() or args.proof.is_symlink():
                raise FileExistsError("cutover preflight requires a fresh private proof")
            result = preflight(
                store,
                market=args.market,
                runs=args.runs,
                mirror=args.mirror,
                plan=plan,
                raw_conditions=raw_conditions,
                origin=origin,
                while_held=held,
            )
            result.update(daily_run=run_id, lease_etag=handle.etag)
            write_json_atomic(args.proof, result)
        else:
            proof = json.loads(args.proof.read_text())
            if proof.get("daily_run") != run_id or proof.get("lease_etag") != handle.etag:
                raise ValueError("cutover proof belongs to a different run or lease")
            if args.stage == "transform":
                result = transform(
                    store,
                    market=args.market,
                    runs=args.runs,
                    plan=plan,
                    raw_conditions=raw_conditions,
                    origin=origin,
                    while_held=held,
                    proof=proof,
                )
                proof.update(
                    status="transformed", transformed_market_sha256=result["market_sha256"]
                )
                write_json_atomic(args.proof, proof)
            else:
                result = apply_transformed(
                    store,
                    market=args.market,
                    runs=args.runs,
                    mirror=args.mirror,
                    plan_path=args.plan,
                    raw_conditions=raw_conditions,
                    origin=origin,
                    while_held=held,
                    proof=proof,
                )
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
