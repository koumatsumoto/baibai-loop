"""固定入力からモデルと候補を生成し、同じlake releaseを公開する。Web生成は行わない。"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import time
from collections.abc import Callable, Iterator
from contextlib import ExitStack, closing, nullcontext, suppress
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Protocol, TypedDict

from baibai_engine.data_collection.providers.jquants.financial_native import (
    FinancialL1,
    FinancialObjectStore,
)
from baibai_engine.data_collection.receipts.native_sources.store import (
    DEFAULT_DB_PATH as DEFAULT_ECONOMIC_DB_PATH,
)
from baibai_engine.machine_analysis.generation.comparison_evidence import SavedComparisonEvidence
from baibai_engine.machine_analysis.generation.contracts import (
    GeneratedModel,
    InputSnapshot,
    ModelGenerationStream,
)
from baibai_engine.machine_analysis.generation.economic_inputs import (
    EconomicInputSession,
)
from baibai_engine.machine_analysis.generation.full_day_inputs import share_full_day_input_reads
from baibai_engine.machine_analysis.generation.inputs import (
    PinnedGenerationMaster,
    read_and_generate_models,
)
from baibai_engine.machine_analysis.generation.store import ModelGenerationStore
from baibai_engine.machine_analysis.models.company_financials.metrics.models import (
    DEFAULT_TTM_RULES,
)
from baibai_engine.machine_analysis.models.company_growth.models import (
    InputRelease as ModelInputRelease,
)
from baibai_engine.machine_analysis.models.market_context.us_industry import (
    USIndustryMarketObservation,
)
from baibai_engine.machine_analysis.observations.prices.calendar_reader import read_market_calendar
from baibai_engine.machine_analysis.observations.stocks.listing_master_file import (
    read_local_listing_market,
)
from baibai_engine.machine_analysis.screening.discovery_contract import (
    DiscoveryRow,
    DiscoverySelection,
    discovery_publication_id,
)
from baibai_engine.machine_analysis.screening.policies.discovery import (
    evaluate_discovery_rows,
    project_discovery_row,
)
from baibai_engine.machine_analysis.screening.selection_query import read_publication_headers
from baibai_engine.machine_analysis.screening.selection_store import ScreeningSelectionStore
from baibai_engine.storage.json import write_json_atomic
from baibai_engine.storage.objects.r2 import (
    Boto3R2Store,
    LakePublishError,
    R2OperationStopped,
)
from baibai_engine.storage.paths import MARKET_DB_PATH, RUNS_DB_PATH
from baibai_engine.storage.snapshots.duck import lake_session
from baibai_engine.storage.snapshots.keys import release_manifest_key
from baibai_engine.storage.snapshots.models import ReleasePolicyError
from baibai_engine.storage.snapshots.objects import (
    LakeObjectCache,
    LakeObjectError,
    LakeObjectSource,
    LocalMirrorSource,
    mirror_path,
    open_lake_source,
)
from baibai_engine.storage.snapshots.reader import resolve_release
from baibai_engine.storage.snapshots.release import LakeReleasePointer
from baibai_engine.storage.snapshots.retention import exclusive_lock
from baibai_engine.storage.sqlite.snapshot import create_snapshot
from baibai_jobs.integration.financial_native import model_input as native_financial_model_input
from baibai_jobs.integration.financial_native import report_financial_r2_failure
from baibai_jobs.integration.late_common import can_retain_current
from baibai_jobs.integration.listing_master_current import LISTING_MASTER_CURRENT_KEY
from baibai_jobs.integration.producer_recipe import producer_recipe_sha256
from baibai_jobs.integration.us_history_current import open_current_us_split_archive
from baibai_jobs.integration.us_split_current import (
    SPLIT_CURRENT_KEY,
    read_current_us_technical,
    read_retained_us_industry,
)
from baibai_jobs.integration.us_technical_input import ReadyUSSplit
from baibai_jobs.integration.us_technical_publication import (
    previous_financial_cutoff,
    previous_financial_reference,
    previous_history_boundaries_sha256,
    previous_source_sha256,
    seed_us_publication,
)
from baibai_jobs.publication.datasets import LAKE_DATASETS
from baibai_jobs.publication.lease import _load_handle, verify_held
from baibai_jobs.publication.machine_current import (
    MAX_MACHINE_PUT_BYTES,
    MachineWriteStore,
    ReadyMachineBase,
    finish_machine_retirement,
    publish_staged_machine,
    read_machine_current,
    require_market_origin,
    require_runs_model_base,
    require_runs_publication,
)
from baibai_jobs.publication.machine_origin import current_daily_run
from baibai_jobs.publication.policy import edinet_metrics_contract_is_current
from baibai_jobs.publication.receipt_set import ReceiptSetHandoff, prepared_receipt_reader
from baibai_jobs.publication.snapshot_publication import (
    PreparedMarketLake,
    daily_external_readback_dir,
    prepare_market_lake,
    stage_prepared_market_lake,
)
from baibai_jobs.publication.snapshot_release import (
    PointerSnapshot,
    StagedLake,
    read_pointer_snapshot,
)
from baibai_jobs.publication.snapshot_write_cli import prepare_market_transfer


class ModelIntegrationStore(FinancialObjectStore, MachineWriteStore, Protocol):
    """Lake/native preparation and the exact Machine operations needed by this job."""


def pin_current_jp_generation_master(path: Path | None) -> PinnedGenerationMaster | None:
    """Pin the JP section from one local artifact without rereading the remote head."""
    try:
        section = read_local_listing_market(path, "JP") if path is not None else None
    except (OSError, ValueError):
        section = None
    return (
        PinnedGenerationMaster(section, f"{LISTING_MASTER_CURRENT_KEY}#JP")
        if section is not None
        else None
    )


def _industry_applies_to_jp(market: Path, *, us_session: date, as_of: date) -> bool:
    """The NY close describes the first Tokyo session to see it, not later sessions."""
    # Regular and early US closes both fall on the following civil day in Tokyo.
    close_day = us_session + timedelta(days=1)
    if close_day >= as_of:
        return close_day == as_of
    days = read_market_calendar(market, close_day, as_of - timedelta(days=1))
    return days is not None and not any(day.is_business_day for day in days)


def _phase_progress(
    phase: str, started: float | None = None, *, serial_r2: tuple[int, float] | None = None
) -> float:
    now = time.perf_counter()
    state = "start" if started is None else f"done elapsed_seconds={now - started:.3f}"
    if serial_r2 is not None:
        count, occupied = serial_r2
        state += f" serial_r2_requests={count} serial_r2_occupied_seconds={occupied:.3f}"
    print(f"model integration: phase={phase} state={state}", file=sys.stderr, flush=True)
    return now


def _project_company_models(
    generation: ModelGenerationStream, rows: dict[str, DiscoveryRow]
) -> Iterator[GeneratedModel]:
    # 通常assemblyは個社の全モデルを続けて返し、その後に共有subjectを返す。
    # 順序が変わった列を部分判定で選ばず、writerのtransaction内で止める。
    subjects = set(generation.subjects)
    models: list[GeneratedModel] = []

    def project() -> None:
        if models:
            subject = models[0].subject
            rows[subject] = project_discovery_row(
                subject, models=tuple(models), metadata=generation.metadata
            )
            models.clear()

    for model in generation.models:
        if models and models[0].subject != model.subject:
            project()
        if model.subject in subjects:
            if not models and model.subject in rows:
                raise ValueError("model integration requires contiguous company models")
            models.append(model)
        yield model
    project()


class _ReadbackOptions(TypedDict, total=False):
    retain_verified_readback: Callable[[str, Path], None]


def _external_readback_options(
    prepared: PreparedMarketLake,
    directory: Path | None,
    partitions: frozenset[tuple[str, int, int]],
) -> _ReadbackOptions:
    if directory is None or not partitions:
        return {}
    # Retain only a bounded subset needed by this attempt's semantic verification.
    root = directory / prepared.release_sha256
    try:
        remaining = min(256 * 1024**2, shutil.disk_usage(directory.parent.parent).free // 16)
        root.mkdir(mode=0o700, parents=True)
    except OSError:  # Includes a second invocation in the same attempt.
        return {}
    eligible: dict[str, int] = {}
    if (headers := prepared.export.datasets.get("equity_web.receipt_headers")) is not None:
        partitions |= frozenset(
            (headers.manifest.dataset, int(part.values["year"]), int(part.values["month"]))
            for part in headers.manifest.partitions
        )
    for name, year, month in sorted(partitions):
        if (dataset := prepared.export.datasets.get(name)) is None:
            continue
        for partition in dataset.manifest.partitions:
            if partition.values != {"year": year, "month": month}:
                continue
            for obj in partition.objects:
                if obj.bytes <= remaining:
                    eligible.setdefault(obj.key, obj.bytes)
    if not eligible:
        return {}

    def retain(key: str, sealed: Path) -> None:
        nonlocal remaining
        size = eligible.get(key)
        if size is None or size > remaining:
            return
        # Only a successful publisher readback move spends the scratch budget.
        # Existing remote objects get no publisher readback and reserve nothing.
        with suppress(LakeObjectError):
            destination = mirror_path(root, key)
            destination.parent.mkdir(parents=True, exist_ok=True)
            sealed.replace(destination)
            remaining -= size
            del eligible[key]

    return {"retain_verified_readback": retain}


def _publish_machine(
    *,
    store: MachineWriteStore,
    staged: StagedLake,
    base: ReadyMachineBase,
    prepared: PreparedMarketLake,
    release_prepared: Callable[[], None],
    runs: Path,
    mirror: Path,
    bucket: str | None,
    while_held: Callable[[], None],
) -> dict[str, object]:
    release = resolve_release(
        LocalMirrorSource(mirror),
        staged.pointer.release_id,
        manifest_sha256=staged.pointer.manifest_sha256,
    )
    if edinet_metrics_contract_is_current(release.manifest) is False:
        raise LakePublishError("cannot publish obsolete EDINET metrics as current")
    with tempfile.TemporaryDirectory(prefix=".machine-publish-", dir=mirror) as directory:
        transfer_market = Path(directory) / "market.sqlite"
        transfer_runs = Path(directory) / "runs.sqlite"
        started = _phase_progress("machine_market_transfer")
        prepare_market_transfer(
            prepared.source_snapshot,
            transfer_market,
            release=release,
            mirror=mirror,
            bucket=bucket,
            expected_seal_origin=prepared.export.store_origin,
        )
        _phase_progress("machine_market_transfer", started)
        # The compact Market came from the exact seal already used by models and
        # export. Free the large seal before the Runs copy or any remote publication.
        release_prepared()
        started = _phase_progress("machine_runs_transfer")
        create_snapshot(runs, transfer_runs, compact=True)
        _phase_progress("machine_runs_transfer", started)
        started = _phase_progress("machine_pair_publish")
        while_held()
        committed, retired = publish_staged_machine(
            store,
            lake=staged,
            base=base,
            market=transfer_market,
            runs=transfer_runs,
            while_held=while_held,
        )
        _phase_progress("machine_pair_publish", started)
    pointer = committed.current.pointer
    assert pointer is not None
    assert pointer.machine is not None
    return {
        "market_bytes": pointer.machine.market.size,
        "runs_bytes": pointer.machine.runs.size,
        "single_put_limit_bytes": MAX_MACHINE_PUT_BYTES,
        "superseded_members_removed": retired,
    }


def _require_closed_runs_target(runs: Path) -> None:
    if runs.is_symlink() or (runs.exists() and not runs.is_file()):
        raise ValueError("Runs working destination is not a regular file")
    for suffix in ("-wal", "-journal", "-shm"):
        sidecar = runs.with_name(runs.name + suffix)
        if sidecar.exists() or sidecar.is_symlink():
            raise ValueError("close local SQLite users before replacing the Runs working file")


def _unchanged_us(runs: Path, next_runs: Path, status: str) -> bool:
    if status not in {"retained", "absent"}:
        return False
    try:
        current = read_publication_headers(runs, selection_ids={"US": None})
        if status == "absent":
            return current["US"] is None
        return current == read_publication_headers(next_runs, selection_ids={"US": None})
    except (ValueError, sqlite3.DatabaseError):
        # A damaged optional US generation cannot justify retention, but the
        # existing JP generation path still runs and reports what was admitted.
        return False


def _saved_comparison_evidence(
    prepared: PreparedMarketLake, runs: Path, *, verified_pair: bool
) -> SavedComparisonEvidence | None:
    pointer = prepared.serving.pointer
    if pointer is None:
        return None
    retained = prepared.retained_base if verified_pair else None
    through = None
    # Native preparation proves immutable retained object membership. Each EPS
    # seed also matches its exact header and original body SHA.
    if (
        retained is not None
        and retained.release_id == pointer.release_id
        and retained.manifest_sha256 == pointer.manifest_sha256
        and "equity_web.source_responses" in prepared.retained_datasets
    ):
        through = retained.dataset_manifest("equity_web.source_responses").data_as_of
    return SavedComparisonEvidence(
        market=InputSnapshot(
            kind="lake_release", reference=pointer.release_id, sha256=pointer.manifest_sha256
        ),
        runs=runs,
        retained_equity_through=through,
    )


def integrate_models(
    *,
    store: ModelIntegrationStore,
    market: Path,
    economic: Path,
    runs: Path,
    mirror: Path,
    as_of: date,
    lease_handle: Path,
    growth_start: date | None,
    edinet_input: InputSnapshot | None = None,
    current_master: PinnedGenerationMaster | None = None,
    read_us_split: Callable[[datetime, str | None], ReadyUSSplit | None] | None = None,
    read_retained_industry: Callable[[date, datetime, str], USIndustryMarketObservation | None]
    | None = None,
    base: PointerSnapshot | None = None,
    machine_store: MachineWriteStore | None = None,
    bucket: str | None = None,
    external_readback_dir: Path | None = None,
    external_partitions: frozenset[tuple[str, int, int]] = frozenset(),
    late_requested_asof: date | None = None,
    allow_retain: bool = False,
    receipt_set_handoff: ReceiptSetHandoff | None = None,
    receipt_source: LakeObjectSource | None = None,
) -> dict[str, object]:
    """Publish under the lease; take a closed, dedicated local working copy."""
    handle = _load_handle(lease_handle)
    machine_writer = store if machine_store is None else machine_store

    def while_held() -> None:
        verify_held(machine_writer, handle)

    while_held()
    _require_closed_runs_target(runs)
    snapshot = read_pointer_snapshot(machine_writer) if base is None else base
    previous_inputs = None
    previous_generation = None
    previous_model_base = None
    if base is not None:
        if base.pointer is None or base.pointer.machine is None:
            raise LakePublishError("current machine pair is required before model integration")
        require_market_origin(base.pointer, market)
        previous_model_base = require_runs_model_base(base.pointer, runs)
        previous_generation = previous_model_base.generation
        previous_inputs = previous_generation.inputs
        if as_of < previous_generation.as_of:
            raise ValueError("model integration date predates the current paired generation")
    if late_requested_asof is not None and (
        previous_generation is None
        or not late_requested_asof < as_of
        or as_of != previous_generation.as_of
    ):
        raise ValueError("late integration requires the current paired generation date")
    # Complete the former pair before publishing a new Lake graph or Machine.
    ready = finish_machine_retirement(machine_writer, snapshot, while_held=while_held)

    mirror.mkdir(parents=True, exist_ok=True)
    if edinet_input is None:
        raise ValueError("normal model integration requires its fixed EDINET input")
    phase_started = _phase_progress("native_financial")
    # One head read fixes both source membership and confirmation/failure state.
    with report_financial_r2_failure("source_head"):
        fixed = FinancialL1(store, mirror / "financial-native").fixed()
    evaluated_at = datetime.now(UTC)
    financial_input = native_financial_model_input(
        store, fixed, as_of=as_of, evaluated_at=evaluated_at
    )
    # The execution copy must not carry the old projection into the new transfer.
    with closing(sqlite3.connect(market)) as connection, connection:
        connection.execute("DELETE FROM jquants_fin_summaries")
        connection.execute("DELETE FROM source_coverage WHERE source='jquants_fin_summaries'")
    _phase_progress("native_financial", phase_started)
    runs.parent.mkdir(parents=True, exist_ok=True)
    with (
        tempfile.TemporaryDirectory(prefix=".runs-next-", dir=runs.parent) as directory,
        ExitStack() as run,
    ):
        next_runs = Path(directory) / "runs.sqlite"
        # Only the native preparation stages share immutable reads; drop those bytes
        # before models, publication and any subsequent independent read.
        with share_full_day_input_reads(store):
            prepared = run.enter_context(
                prepare_market_lake(
                    sqlite_path=market,
                    mirror_root=mirror,
                    store=store,
                    as_of=as_of,
                    edinet_input=edinet_input,
                    base=snapshot,
                    previous_inputs=previous_inputs,
                    receipt_set_handoff=receipt_set_handoff,
                )
            )
        if receipt_set_handoff is not None and prepared.receipt_set is None:
            raise LakePublishError("native receipt model input was not prepared")
        evaluation_time = max(evaluated_at, prepared.source_snapshot.sealed_at)
        # The Lake export above verified the checkout and recorded the full Git SHA.
        recipe = producer_recipe_sha256()
        # Seed only this fresh private file, before JP writes any rows. A normal
        # pointer-backed invocation owns the exact prior Runs from its existing pull.
        previous_runs = runs if base is not None else None
        prior_digest = previous_source_sha256(previous_runs, SPLIT_CURRENT_KEY)
        us_input = (
            read_us_split(evaluation_time, prior_digest) if read_us_split is not None else None
        )
        us_status = seed_us_publication(
            next_runs,
            previous=previous_runs if prior_digest is not None else None,
            ready=us_input,
            source_key=SPLIT_CURRENT_KEY,
            cutoff=evaluation_time,
        )
        us_industry = None
        # A finance/history-only publication already replayed its split. Reading current again
        # could lose that observation if acquisition advanced during the US write.
        if (
            us_status == "published"
            and us_input is not None
            and (
                us_input.sha256 != prior_digest
                or us_input.financial is not None
                or us_input.history_boundaries_sha256 is not None
            )
            and us_input.us_industry is not None
            and _industry_applies_to_jp(
                prepared.source_snapshot.path,
                us_session=us_input.us_industry.latest_session,
                as_of=as_of,
            )
        ):
            us_industry = us_input.us_industry
        del us_input  # Release the full US model panel before JP model work.
        if (
            us_status == "retained"
            and prior_digest is not None
            and read_retained_industry is not None
        ):
            head = read_publication_headers(next_runs, selection_ids={"US": None})["US"]
            if head is not None and _industry_applies_to_jp(
                prepared.source_snapshot.path, us_session=head.model_as_of, as_of=as_of
            ):
                us_industry = read_retained_industry(
                    head.model_as_of, evaluation_time, prior_digest
                )
        phase_started = _phase_progress("economic_input")
        economic_requests = (
            store.serial_requests(min_interval_seconds=0.25)
            if isinstance(store, Boto3R2Store)
            else nullcontext()
        )
        with economic_requests as serial_r2:
            economic_session = EconomicInputSession(store)
            step_started = _phase_progress("economic_input_retain")
            saved_economic = economic_session.retain(
                economic, as_of=as_of, evaluation_time=evaluation_time
            )
            retained_r2 = (
                (serial_r2.request_count, serial_r2.occupied_seconds)
                if serial_r2 is not None
                else None
            )
            _phase_progress("economic_input_retain", step_started, serial_r2=retained_r2)
            step_started = _phase_progress("economic_input_rebuild")
            economic_input = economic_session.rebuild(economic, saved_economic)
            rebuilt_r2 = (
                (
                    serial_r2.request_count - retained_r2[0],
                    serial_r2.occupied_seconds - retained_r2[1],
                )
                if serial_r2 is not None and retained_r2 is not None
                else None
            )
            _phase_progress("economic_input_rebuild", step_started, serial_r2=rebuilt_r2)
        _phase_progress("economic_input", phase_started)
        if (
            allow_retain
            and late_requested_asof is not None
            and previous_generation is not None
            and previous_model_base is not None
            and previous_model_base.selection_id
            == discovery_publication_id(previous_generation.generation_id)
            and growth_start is None
            and _unchanged_us(runs, next_runs, us_status)
            and can_retain_current(
                store=store,
                previous=previous_generation,
                prepared=prepared,
                runs=runs,
                evaluation_time=evaluation_time,
                financial=financial_input.identity,
                economic=economic_input,
                master=current_master,
                industry=us_industry,
                producer_recipe_sha256=recipe,
            )
        ):
            # Neither a stage nor a new publication: keep exactly the pulled pair.
            while_held()
            observed = read_pointer_snapshot(machine_writer)
            if observed != snapshot or observed.payload != snapshot.payload:
                raise LakePublishError("current Machine changed during late integration")
            # Retention is publication, not just lineage: require its current-policy body.
            assert snapshot.pointer is not None
            require_runs_publication(snapshot.pointer, runs)
            selection_id = previous_model_base.selection_id
            headers = read_publication_headers(runs, selection_ids={"JP": selection_id, "US": None})
            return {
                "asof": as_of.isoformat(),
                "requested_asof": late_requested_asof.isoformat(),
                "models_ready": True,
                "retained_current": True,
                "generation_id": previous_generation.generation_id,
                "selection_id": selection_id,
                "us_technical_publication": us_status,
                "screening_publications": {
                    market: header.as_dict() if header is not None else None
                    for market, header in headers.items()
                },
            }
        phase_started = _phase_progress("model_inputs")
        source = receipt_source
        if source is None:
            source = run.enter_context(open_lake_source(mirror=mirror, bucket=bucket))
        selected_receipts = run.enter_context(
            prepared_receipt_reader(
                source_snapshot=prepared.source_snapshot,
                prepared=prepared.receipt_set,
                session=run.enter_context(lake_session()),
                cache=LakeObjectCache(root=mirror, source=source),
            )
        )
        generation = read_and_generate_models(
            generation_id=f"models-{prepared.release.release_id}",
            market_snapshot=prepared.source_snapshot,
            market_release=ModelInputRelease(
                release_id=prepared.release.release_id,
                manifest_sha256=prepared.release_sha256,
            ),
            economic_input=economic_input,
            us_industry=us_industry,
            as_of=as_of,
            evaluation_time=evaluation_time,
            producer_recipe_sha256=recipe,
            ttm_rules=DEFAULT_TTM_RULES,
            growth_start=growth_start,
            financial_input=financial_input,
            edinet_input=prepared.edinet_input,
            comparison_evidence=_saved_comparison_evidence(
                prepared, runs, verified_pair=previous_model_base is not None
            ),
            price_identity=prepared.price_identity,
            current_master=current_master,
            calendar_identity=prepared.calendar_identity,
            margin_alerts_identity=prepared.margin_alerts_identity,
            short_sale_reports_identity=prepared.short_sale_reports_identity,
            selected_receipts=selected_receipts,
        )
        _phase_progress("model_inputs", phase_started)
        phase_started = _phase_progress("model_generation")
        generations = ModelGenerationStore(next_runs)
        rows: dict[str, DiscoveryRow] = {}
        saved = generations.publish_stream(
            replace(generation, models=_project_company_models(generation, rows))
        )
        _phase_progress("model_generation", phase_started)
        subjects = generation.subjects
        phase_started = _phase_progress("screening")
        selection = evaluate_discovery_rows(generation.metadata, tickers=subjects, rows=rows)
        assert isinstance(selection.result, DiscoverySelection)
        screening_summary = selection.result.summary
        if "master" not in generation.metadata.inputs:
            screening_summary = {
                **screening_summary,
                "universe_basis": "priced_company_financials"
                if subjects
                else "market_context_only",
            }
            selection = replace(
                selection, result=replace(selection.result, summary=screening_summary)
            )
        selection_id = discovery_publication_id(generation.metadata.generation_id)
        ScreeningSelectionStore(next_runs).publish(selection_id, selection)
        require_runs_publication(
            LakeReleasePointer(
                release_id=prepared.release.release_id,
                manifest_key=release_manifest_key(release_id=prepared.release.release_id),
                manifest_sha256=prepared.release_sha256,
            ),
            next_runs,
        )
        # Keep only realized selections from the very Runs staged below. US input
        # jobs (including a late ready packet) cannot supply a publication here.
        headers = read_publication_headers(
            next_runs, selection_ids={"JP": selection_id, "US": None}
        )
        _phase_progress("screening", phase_started)
        with exclusive_lock(market.parent / ".machine-pull.lock", subject="machine pull"):
            _require_closed_runs_target(runs)
            phase_started = _phase_progress("lake_stage")
            readback_options = _external_readback_options(
                prepared, external_readback_dir, external_partitions
            )
            staged, publication = stage_prepared_market_lake(
                prepared, store=store, **readback_options
            )
            _phase_progress("lake_stage", phase_started)
            # The working Runs stays the previous seed until the next pair is current.
            phase_started = _phase_progress("machine_publish")
            committed = _publish_machine(
                store=machine_writer,
                staged=staged,
                base=ready,
                prepared=prepared,
                release_prepared=run.close,
                runs=next_runs,
                mirror=mirror,
                bucket=bucket,
                while_held=while_held,
            )
            # The same-run JP input probe uses this path rather than another R2 pull.
            try:
                _require_closed_runs_target(runs)
                next_runs.replace(runs)
            except (OSError, ValueError):
                # The pointer is already confirmed. A failed local rename leaves the
                # predecessor intact and is not a failed remote publication.
                committed["local_runs_refreshed"] = False
                print(
                    "machine published; local Runs refresh failed; pull-machine to refresh it",
                    file=sys.stderr,
                )
            else:
                committed["local_runs_refreshed"] = True
            _phase_progress("machine_publish", phase_started)
    return {
        "machine": committed,
        "asof": as_of.isoformat(),
        **({"requested_asof": late_requested_asof.isoformat()} if late_requested_asof else {}),
        "models_ready": True,
        "us_technical_publication": us_status,
        "screening_publications": {
            market: header.as_dict() if header is not None else None
            for market, header in headers.items()
        },
        "generation_id": generation.metadata.generation_id,
        "selection_id": selection_id,
        "selection_method": selection.result.policy.method,
        "company_count": len(subjects),
        "model_count": saved.model_count,
        "screening_price_inputs": selection.price_inputs,
        "screening_summary": screening_summary,
        "growth_start": None if growth_start is None else growth_start.isoformat(),
        "economic_input_sha256": economic_input.identity.sha256,
        "lake": publication.as_dict(),
        **({"daily_external_readback": True} if readback_options else {}),
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="baibai-jobs model-integration", description=__doc__)
    parser.add_argument("--asof", type=date.fromisoformat)
    parser.add_argument(
        "--receipt-storage-cutover-from",
        nargs=2,
        metavar=("RELEASE_ID", "MANIFEST_SHA256"),
        help="one-time pinned legacy Market storage cutover; no source or model evaluation",
    )
    parser.add_argument("--market", type=Path, default=MARKET_DB_PATH)
    parser.add_argument("--economic", type=Path, default=DEFAULT_ECONOMIC_DB_PATH)
    parser.add_argument("--runs", type=Path, default=RUNS_DB_PATH)
    parser.add_argument("--mirror", type=Path, default=Path("stores"))
    parser.add_argument("--lease-handle", type=Path, required=True)
    parser.add_argument("--notice-output", type=Path, required=True)
    parser.add_argument(
        "--daily-origin",
        action="store_true",
        help="bind a successful notice to the current Actions run/attempt",
    )
    parser.add_argument(
        "--growth-start",
        type=date.fromisoformat,
        help="optional accounting-period start; omitted retains all available periods",
    )
    parser.add_argument("--integration-report", type=Path)
    parser.add_argument("--late-requested-asof", type=date.fromisoformat)
    parser.add_argument(
        "--current-listing-master",
        type=Path,
        help="optional same-run listing classification; absent uses fixed company evidence",
    )
    return parser


def _run_receipt_storage_cutover(args: argparse.Namespace) -> int:
    from baibai_engine.storage.snapshots.identity import verified_git_commit
    from baibai_engine.storage.sqlite.source_cache.lake_origin import LakeStoreOrigin
    from baibai_jobs.publication.machine_pull import pull_current_machine
    from baibai_jobs.publication.receipt_storage_cutover import cutover_receipt_storage

    committed = None
    try:
        expected = LakeStoreOrigin(*args.receipt_storage_cutover_from)
        producer = verified_git_commit()
        handle = _load_handle(args.lease_handle)
        bucket = os.environ.get("R2_STORES_BUCKET") or "baibai-stores"
        with (
            closing(
                Boto3R2Store(
                    bucket=bucket,
                    env={**os.environ, "R2_STOP_ON_REJECTION": "1"},
                    verify_put_with_head=False,
                )
            ) as store,
            open_lake_source(mirror=args.mirror, bucket=bucket) as source,
        ):
            committed, retired = cutover_receipt_storage(
                store=store,
                source=source,
                expected=expected,
                directory=args.mirror,
                lease=handle,
                producer_git_commit=producer,
            )
            # A confirmed switch must be readable by the ordinary native strict
            # pair reader. Failure here is not permission to roll back or retry.
            verify_held(store, handle)
            with pull_current_machine(store, source, directory=args.mirror) as observed:
                if (
                    observed.current != committed.current
                    or observed.current.payload != committed.current.payload
                ):
                    raise LakePublishError(
                        "receipt storage cutover current changed before readback"
                    )
                assert observed.model_base is not None
                previous = observed.model_base.generation.storage_predecessor
                if previous is None or (
                    previous.market_release_id,
                    previous.market_manifest_sha256,
                ) != (expected.release_id, expected.release_manifest_sha256):
                    raise LakePublishError("receipt storage cutover lacks its carried predecessor")
                receipt = {
                    "operation": "receipt_storage_cutover",
                    "status": "verified",
                    "release_id": observed.release.release_id,
                    "release_manifest_sha256": observed.release.manifest_sha256,
                    "generation_id": observed.model_base.generation.generation_id,
                    "selection_id": observed.model_base.selection_id,
                    "storage_predecessor": previous.model_dump(mode="json"),
                    "retired_previous_members": retired,
                }
            verify_held(store, handle)
    except (Exception, R2OperationStopped) as error:
        write_json_atomic(
            args.notice_output,
            {
                "operation": "receipt_storage_cutover",
                "status": "failed",
                "switch_confirmed": True if committed is not None else None,
                "error_type": type(error).__name__,
            },
        )
        print("receipt storage cutover failed: " + type(error).__name__, file=sys.stderr)
        return 1
    write_json_atomic(args.notice_output, receipt)
    print("receipt storage cutover: verified")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.receipt_storage_cutover_from is not None:
        if (
            any(
                value is not None
                for value in (
                    args.asof,
                    args.integration_report,
                    args.growth_start,
                    args.late_requested_asof,
                    args.current_listing_master,
                )
            )
            or args.daily_origin
        ):
            parser.error("receipt storage cutover is not a model integration or source adoption")
        return _run_receipt_storage_cutover(args)
    if args.asof is None:
        parser.error("--asof is required for ordinary model integration")
    try:
        current_master = pin_current_jp_generation_master(args.current_listing_master)
        publication_run = current_daily_run() if args.daily_origin else None
        bucket = os.environ.get("R2_STORES_BUCKET") or "baibai-stores"
        external_readback_dir = None
        external_partitions: frozenset[tuple[str, int, int]] = frozenset()
        edinet_input = None
        receipt_set_handoff = None
        allow_retain = False
        if args.late_requested_asof is not None and (
            publication_run is None or args.integration_report is None
        ):
            raise ValueError("late integration requires the daily run and fixed application report")
        if args.integration_report is not None:
            report = json.loads(args.integration_report.read_bytes())
            if report["asof"] != args.asof.isoformat():
                raise ValueError("source integration report differs from the model date")
            # The existing source seal still runs. Any pending handoff/ready plan
            # needs its ordinary publication and readback before it can be acknowledged.
            allow_retain = (
                args.late_requested_asof is not None
                and report["handoffs"] == []
                and report["external"] is None
            )
            if report.get("edinet_input") is not None:
                edinet_input = InputSnapshot.model_validate(report["edinet_input"])
            if report.get("receipt_set") is not None:
                receipt_set_handoff = ReceiptSetHandoff.model_validate(report["receipt_set"])
            if publication_run is not None and (external := report.get("external")):
                external_partitions = frozenset(
                    (str(name), int(year), int(month)) for name, year, month in external["changed"]
                )
                external_readback_dir = daily_external_readback_dir(
                    args.integration_report.parent, bucket=bucket, run=publication_run
                )
        with (
            closing(Boto3R2Store(bucket=bucket)) as store,
            # Bounded single-attempt US reads have independent connections and short timeouts.
            # The caller's explicitly requested shared rejection stop remains authoritative.
            closing(Boto3R2Store(bucket=bucket, socket_timeout_seconds=5)) as split_store,
            closing(
                Boto3R2Store(
                    bucket=bucket,
                    env={**os.environ, "R2_STOP_ON_REJECTION": "1"},
                    verify_put_with_head=False,
                )
            ) as machine_store,
        ):
            # No scheduler edge or wait for US. Read at the owner's existing input freeze.
            result = integrate_models(
                read_retained_industry=lambda session, cutoff, digest: read_retained_us_industry(
                    split_store, us_session=session, cutoff=cutoff, admitted_sha256=digest
                ),
                read_us_split=lambda cutoff, previous: read_current_us_technical(
                    split_store,
                    cutoff=cutoff,
                    previous_sha256=previous,
                    previous_financial_cutoff=previous_financial_cutoff(args.runs)
                    if previous is not None
                    else None,
                    previous_financial_reference=previous_financial_reference(args.runs)
                    if previous is not None
                    else None,
                    use_prepared_financial=True,
                    previous_history_boundaries_sha256=previous_history_boundaries_sha256(args.runs)
                    if previous is not None
                    else None,
                    open_archive=lambda: open_current_us_split_archive(split_store),
                ),
                store=store,
                machine_store=machine_store,
                bucket=bucket,
                base=read_machine_current(machine_store),
                market=args.market,
                economic=args.economic,
                runs=args.runs,
                mirror=args.mirror,
                as_of=args.asof,
                lease_handle=args.lease_handle,
                growth_start=args.growth_start,
                edinet_input=edinet_input,
                current_master=current_master,
                external_readback_dir=external_readback_dir,
                external_partitions=external_partitions,
                late_requested_asof=args.late_requested_asof,
                allow_retain=allow_retain,
                receipt_set_handoff=receipt_set_handoff,
            )
    except (Exception, R2OperationStopped) as error:
        notice: dict[str, object] = {
            "asof": args.asof.isoformat(),
            **(
                {"requested_asof": args.late_requested_asof.isoformat()}
                if args.late_requested_asof
                else {}
            ),
            "models_ready": False,
            "failed_stage": "model-integration",
            "error_type": type(error).__name__,
        }
        if isinstance(error, ReleasePolicyError):
            diagnostic = {"reason": error.reason.value}
            if error.dataset is not None and error.dataset in LAKE_DATASETS:
                diagnostic["dataset"] = error.dataset
            notice["release_acceptance"] = diagnostic
            # Never emit exception text, dates, paths, source identities or payloads.
            print("model integration acceptance: " + json.dumps(diagnostic), file=sys.stderr)
        write_json_atomic(args.notice_output, notice)
        print(f"model integration failed: {type(error).__name__}", file=sys.stderr)
        return 1
    if publication_run is not None:
        result["daily_run"] = publication_run
    write_json_atomic(args.notice_output, result)
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
