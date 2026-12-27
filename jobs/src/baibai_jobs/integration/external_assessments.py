"""Merge exact external plans before the one common export, then verify and seal."""

from __future__ import annotations

import json
import sys
from collections.abc import Sequence
from contextlib import suppress
from datetime import datetime
from pathlib import Path
from typing import Any

from baibai_engine.data_collection.receipts.public_pages.receipt_set import (
    FixedReceiptReader,
    fixed_receipt_set,
)
from baibai_engine.data_collection.receipts.public_pages.receipts import (
    response_digest as equity_web_response_digest,
)
from baibai_engine.data_collection.receipts.public_pages.snapshot_contracts import (
    EQUITY_WEB_RECEIPT_HEADERS,
)
from baibai_engine.machine_analysis.observations.external_assessments.identity import (
    ANALYST_FORECAST_DATASET,
)
from baibai_engine.machine_analysis.observations.external_assessments.identity import (
    ANALYST_RATING_DATASET as RATING_DATASET,
)
from baibai_engine.machine_analysis.observations.external_assessments.identity import (
    MODEL_VALUATION_DATASET as VALUATION_DATASET,
)
from baibai_engine.machine_analysis.observations.external_assessments.identity import (
    QUANTS_SCORE_DATASET as QUANTS_DATASET,
)
from baibai_engine.machine_analysis.observations.external_assessments.models import (
    AnalystForecastObservation as ExternalAssessmentAnalystForecastObservation,
)
from baibai_engine.machine_analysis.observations.external_assessments.models import (
    ModelValuationObservation as ExternalAssessmentModelValuationObservation,
)
from baibai_engine.machine_analysis.observations.external_assessments.models import (
    Observation as ExternalAssessmentObservation,
)
from baibai_engine.machine_analysis.observations.external_assessments.models import (
    QuantsScoreObservation as ExternalAssessmentQuantsScoreObservation,
)
from baibai_engine.machine_analysis.observations.external_assessments.normalization.decode import (
    decode_attempt as external_assessment_decode_attempt,
)
from baibai_engine.machine_analysis.observations.external_assessments.store import (
    insert_observations as external_assessment_insert_observations,
)
from baibai_engine.storage.objects.json import put_private
from baibai_engine.storage.objects.r2 import (
    LakeCASConflict,
    LakePublishError,
    ObjectStore,
    R2Error,
)
from baibai_engine.storage.snapshots.duck import lake_session
from baibai_engine.storage.snapshots.keys import release_manifest_key as lake_release_manifest_key
from baibai_engine.storage.snapshots.models import LakeObject
from baibai_engine.storage.snapshots.objects import (
    LakeObjectCache,
    LakeObjectError,
    LocalMirrorSource,
    mirror_path,
)
from baibai_engine.storage.snapshots.reader import FixedRelease as LakeFixedRelease
from baibai_engine.storage.snapshots.release import LakeReleasePointer
from baibai_engine.storage.snapshots.retained_rows import RetainedRowsProof
from baibai_engine.storage.snapshots.sources import sha256_file
from baibai_jobs.acquisition.external_assessments.cohorts import RunPlan
from baibai_jobs.acquisition.external_assessments.identity import (
    PARTIAL_TERMINAL_FORMAT,
    PUBLISHED_FORMAT,
)
from baibai_jobs.acquisition.external_assessments.raw import read_raw_bundle
from baibai_jobs.acquisition.external_assessments.staging import CohortStage, prefix, read_terminal
from baibai_jobs.acquisition.receipts import ReceiptStore
from baibai_jobs.integration.external_assessment_ready import (
    acknowledged_bundles,
    acknowledgement_key,
    load_ready,
    read_acknowledgement,
)
from baibai_jobs.publication.external_assessment_verification import (
    history_digests as external_assessment_history_digests,
)
from baibai_jobs.publication.external_assessment_verification import (
    verify_release_history as external_assessment_verify_release_history,
)
from baibai_jobs.publication.lease import PublicationLeaseHandle, verify_held
from baibai_jobs.publication.machine_current import read_machine_current
from baibai_jobs.publication.public_page_verification import verify_receipt_set
from baibai_jobs.publication.receipt_set import (
    ReceiptIntake,
    ReceiptSetBuild,
    ReceiptSetHandoff,
    receipt_intake,
)
from baibai_jobs.publication.snapshot_publication import (
    _fetch,
    _resolve_serving_release,
    _serving_pointer,
)

SOURCE_RESPONSES_DATASET = "equity_web.source_responses"

_EXCLUSIVE_DATASETS = {
    SOURCE_RESPONSES_DATASET,
    VALUATION_DATASET,
    RATING_DATASET,
    QUANTS_DATASET,
    ANALYST_FORECAST_DATASET,
}


def receipt_date_coverage(
    plan: RunPlan, observations: Sequence[ExternalAssessmentObservation]
) -> dict[str, dict[str, int]]:
    coverage: dict[str, dict[str, int]] = {}
    for observation in observations:
        sources = coverage.setdefault(
            observation.snapshot_date.isoformat(), dict.fromkeys(plan.sources, 0)
        )
        sources[observation.distributor] += 1
    return dict(sorted(coverage.items()))


def _unchanged_external_objects(
    release: LakeFixedRelease, changed: set[tuple[str, int, int]]
) -> dict[str, tuple[LakeObject, ...]]:
    """Compare exact immutable object identities only inside this owner's scope."""
    changed_datasets = {name for name, _, _ in changed}
    result = {}
    for name in _EXCLUSIVE_DATASETS:
        manifest = release.dataset_manifests.get(name)
        if manifest is None:
            continue
        objects = tuple(
            obj
            for part in manifest.partitions
            if name not in changed_datasets
            or (name, part.values["year"], part.values["month"]) not in changed
            for obj in part.objects
        )
        if objects:
            result[name] = objects
    return result


def _import_confirmed_originals(
    store: ReceiptStore,
    plan: RunPlan,
    stages: dict[int, tuple[CohortStage, str]],
    *,
    retained: tuple[set[tuple[int, int]], dict[str, str]],
    bundle_receipts: dict[str, dict[str, str]],
    acknowledged: dict[str, dict[str, str]] | None = None,
    reuse_ack_for_missing: bool = False,
    intake: ReceiptIntake,
) -> tuple[int, dict[str, str], tuple[ExternalAssessmentObservation, ...]]:
    """Import one bounded bundle at a time; defer L2 until every bundle is valid."""
    source_inserted = 0
    selected_digests: dict[str, str] = {}
    typed: list[ExternalAssessmentObservation] = []
    attempts: dict[str, tuple[str, str, list[str]]] = {}
    missing_bundle_acks: dict[str, dict[str, str]] | None = None
    for index, (stage, _) in sorted(stages.items()):
        pairs = set(plan.cohorts[index].pairs)
        for key in stage.raw_bundle_keys:
            expected = acknowledged.get(key) if acknowledged else None
            if (
                expected is None
                and (raw := read_raw_bundle(store, key, allow_missing=reuse_ack_for_missing))
                is not None
            ):
                manifest, responses = raw
                if manifest["batch_id"] != plan.run_id or manifest["cohort_index"] != index:
                    raise ValueError("external assessment raw bundle stage binding mismatch")
                del raw
            else:
                if expected is None and reuse_ack_for_missing:
                    # Explicit partial close still prefers healthy raw. Only R2 absence
                    # permits the same already-verified, exact receipt reuse as cumulative.
                    if missing_bundle_acks is None:
                        missing_bundle_acks = acknowledged_bundles(
                            store, plan, require_cumulative_ready=True
                        )
                    expected = missing_bundle_acks.get(key)
                if expected is None:
                    raise ValueError("external original is missing; keep this source incomplete")
                # Corrupt hydrated originals are canonical storage failures, not missing raw.
                responses = intake.read(tuple(expected))
            digests = {item.receipt_id: equity_web_response_digest(item) for item in responses}
            if expected is not None and digests != expected:
                raise ValueError("acknowledged external original changed")
            bundle_receipts[key] = digests
            for response in responses:
                if (response.source, response.requested_ticker) not in pairs or (
                    response.receipt_id in selected_digests
                ):
                    raise ValueError("external assessment raw receipt does not belong to cohort")
                previous = attempts.get(response.attempt_id)
                if previous is None:
                    attempts[response.attempt_id] = (
                        response.source,
                        response.requested_ticker,
                        [response.receipt_id],
                    )
                elif previous[:2] != (response.source, response.requested_ticker):
                    raise ValueError("external assessment raw attempt identity mismatch")
                else:
                    previous[2].append(response.receipt_id)
                selected_digests[response.receipt_id] = digests[response.receipt_id]
            # Acknowledged originals were read and matched in this very store.
            if expected is None:
                source_inserted += intake.retain(responses)
            retained[0].update(
                (item.received_at_utc.year, item.received_at_utc.month) for item in responses
            )
            retained[1].update(digests)
            # Responses and their decompressed bodies die with this bundle iteration.
            del responses
        for entry in stage.result.entries:
            attempt_info = attempts.get(entry.attempt_id) if entry.attempt_id else None
            if entry.state in {"success", "normal_null"}:
                if attempt_info is None or attempt_info[:2] != (entry.source, entry.ticker):
                    raise ValueError(
                        "selected external assessment attempt has no matching original"
                    )
                attempt = intake.read(attempt_info[2])
                if entry.observation is None:
                    raise ValueError("selected external assessment observation is missing")
                parsed = external_assessment_decode_attempt(
                    attempt, expected_parser_version=entry.observation.parser_version
                )
                if parsed != entry.observation:
                    raise ValueError("external assessment staged observation differs from original")
                typed.append(parsed)
            elif (
                entry.state == "failure"
                and entry.http_status == 200
                and (attempt_info is None or attempt_info[:2] != (entry.source, entry.ticker))
            ):
                raise ValueError("failed HTTP 200 attempt has no retained original")
    return source_inserted, selected_digests, tuple(typed)


def _save_plan_observations(
    observations: Sequence[ExternalAssessmentObservation],
    intake: ReceiptIntake,
) -> int:
    # One independently failed plan must not roll back earlier valid plans or
    # the already-retained originals in the operation's separate temporary stage.
    connection = intake.connection
    connection.execute("SAVEPOINT external_plan")
    try:
        rows = external_assessment_insert_observations(connection, observations)
    except BaseException:
        connection.execute("ROLLBACK TO external_plan")
        raise
    finally:
        connection.execute("RELEASE external_plan")
    return rows


def _merge_ready_plans(
    store: ReceiptStore,
    references: list[dict[str, str]],
    *,
    intake: ReceiptIntake,
) -> dict[str, Any]:
    succeeded: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    observations: list[ExternalAssessmentObservation] = []
    source_months: set[tuple[int, int]] = set()
    selected_digests: dict[str, str] = {}
    for reference in references:
        retained_months: set[tuple[int, int]] = set()
        retained_digests: dict[str, str] = {}
        bundle_receipts: dict[str, dict[str, str]] = {}
        try:
            item = load_ready(store, reference)
            if read_terminal(store, item.plan) is not None or (
                item.cumulative and read_acknowledgement(store, item, reference) is not None
            ):
                continue
            added, digests, own = _import_confirmed_originals(
                store,
                item.plan,
                item.stages,
                retained=(retained_months, retained_digests),
                acknowledged=acknowledged_bundles(store, item.plan) if item.cumulative else None,
                reuse_ack_for_missing=item.confirmed_partial and item.plan.sources == ("monex",),
                bundle_receipts=bundle_receipts,
                intake=intake,
            )
            if selected_digests.keys() & digests.keys():
                raise ValueError("receipt identity shared by independent exact plans")
            rows = _save_plan_observations(own, intake)
        except (R2Error, LakeCASConflict):
            raise
        except (LakePublishError, ValueError, KeyError, TypeError) as error:
            failed.append({"reference": reference, "reason": type(error).__name__})
        else:
            observations.extend(own)
            succeeded.append(
                {
                    "reference": reference,
                    "rows_added": rows,
                    "source_responses_added": added,
                    "bundle_receipts": bundle_receipts,
                }
            )
        finally:
            # Native originals committed before a decode failure are still published/read back.
            source_months.update(retained_months)
            selected_digests.update(retained_digests)
    changed = {
        (
            VALUATION_DATASET
            if isinstance(item, ExternalAssessmentModelValuationObservation)
            else QUANTS_DATASET
            if isinstance(item, ExternalAssessmentQuantsScoreObservation)
            else ANALYST_FORECAST_DATASET
            if isinstance(item, ExternalAssessmentAnalystForecastObservation)
            else RATING_DATASET,
            item.snapshot_date.year,
            item.snapshot_date.month,
        )
        for item in observations
    }
    changed.update((SOURCE_RESPONSES_DATASET, year, month) for year, month in source_months)
    return {
        "plans": succeeded,
        "failed": failed,
        "changed": sorted(changed),
        "selected_digests": selected_digests,
    }


def merge_ready_receipt_set(
    store: ReceiptStore,
    references: list[dict[str, str]],
    *,
    database: Path,
    reader: FixedReceiptReader,
    proof: RetainedRowsProof | None,
    build_id: str,
    producer_git_commit: str,
    created_at: datetime | None = None,
) -> tuple[dict[str, Any], ReceiptSetBuild | None]:
    """Compose the native plans and new-only source stage in one header transaction.

    The prepared originals and header proof are not a published generation.
    Their source seal must use the new exact membership contract, not the old
    raw-month SQLite history digest.
    """
    main = next(
        row[2] for row in reader.connection.execute("PRAGMA database_list") if row[1] == "main"
    )
    if not main or Path(main).resolve() != database.resolve():
        raise LakePublishError("receipt intake must use the same private Market")
    with receipt_intake(reader, proof=proof) as intake:
        state = _merge_ready_plans(store, references, intake=intake)
        prepared = intake.finish(
            build_id=build_id, producer_git_commit=producer_git_commit, created_at=created_at
        )
    return (
        {
            **state,
            "before_release_id": reader.release.release_id,
            "before_manifest_sha256": reader.release.manifest_sha256,
            "history": external_assessment_history_digests(
                database, partitions={tuple(item) for item in state["changed"]}
            ),
        },
        prepared,
    )


def _local_readback_matches(path: Path, lake_object: LakeObject) -> bool:
    with suppress(OSError):
        return path.stat().st_size == lake_object.bytes and sha256_file(path) == lake_object.sha256
    return False


class _SealReadback(LakeObjectCache):
    """Read verified prior immutable objects or publisher GETs without copying them."""

    def __init__(
        self,
        store: ObjectStore,
        directory: Path,
        retained: Path | None,
        *,
        same_run_mirror: Path | None = None,
        prior_originals: frozenset[LakeObject] = frozenset(),
    ) -> None:
        super().__init__(root=directory, source=LocalMirrorSource(directory))
        self.store = store
        self.retained = retained
        self.same_run_mirror = same_run_mirror
        self.prior_originals = prior_originals
        self.prior_mirror_objects = 0
        self.prior_mirror_bytes = 0

    def materialize(self, lake_object: LakeObject) -> Path:
        # New objects still need the mandatory publisher GET or an independent GET.
        # Only an unchanged immutable original may use the optional daily hydrate mirror.
        for root, prior_mirror in (
            (self.retained, False),
            (self.same_run_mirror if lake_object in self.prior_originals else None, True),
        ):
            if root is None:
                continue
            with suppress(LakeObjectError):
                path = mirror_path(root, lake_object.key)
                if _local_readback_matches(path, lake_object):
                    self.transfers.reused_objects += 1
                    self.transfers.reused_bytes += lake_object.bytes
                    if prior_mirror:
                        self.prior_mirror_objects += 1
                        self.prior_mirror_bytes += lake_object.bytes
                    return path
        # Repeated reading of an exact, private seal copy does not download again.
        path = mirror_path(self.root, lake_object.key)
        if _local_readback_matches(path, lake_object):
            self.transfers.reused_objects += 1
            self.transfers.reused_bytes += lake_object.bytes
            return path
        path = _fetch(self.store, self.root, lake_object.key, expected_sha256=lake_object.sha256)
        if path.stat().st_size != lake_object.bytes:
            raise LakeObjectError(f"cached lake object differs: {lake_object.key}")
        self.transfers.fetched_objects += 1
        self.transfers.fetched_bytes += lake_object.bytes
        return path


def verify_and_seal(
    store: ObjectStore,
    state: dict[str, Any],
    *,
    handle: PublicationLeaseHandle,
    directory: Path,
    same_run_readback: Path | None = None,
    same_run_mirror: Path | None = None,
    receipt_set: ReceiptSetHandoff | None = None,
) -> list[dict[str, object]]:
    """Read back typed/source history without changing SQLite, then seal each plan."""
    if "source_history" in state:
        raise LakePublishError("source seal requires the matching original membership contract")
    verify_held(store, handle)
    current = read_machine_current(store)
    pointer = current.pointer
    if pointer is None:
        raise LakePublishError("common external readback requires a canonical release")
    directory.mkdir(parents=True, exist_ok=True)
    after = _resolve_serving_release(store, directory, pointer)
    # Other source datasets legitimately change in common integration. Preserve
    # the external owner's guarantee for its untouched datasets/partitions.
    before = _resolve_serving_release(
        store,
        directory,
        LakeReleasePointer(
            release_id=state["before_release_id"],
            manifest_key=lake_release_manifest_key(release_id=state["before_release_id"]),
            manifest_sha256=state["before_manifest_sha256"],
        ),
    )
    raw = fixed_receipt_set(after)
    prior_raw = fixed_receipt_set(before)
    if (receipt_set is not None) != (raw is not None):
        raise LakePublishError("source seal requires the current original membership contract")
    if receipt_set is None and (prior_raw is not None or state["selected_digests"]):
        raise LakePublishError("empty native source seal cannot contain original membership")
    changed = {(str(name), int(year), int(month)) for name, year, month in state["changed"]}
    if _unchanged_external_objects(before, changed) != _unchanged_external_objects(after, changed):
        raise LakePublishError(
            "common integration changed unrelated external assessment partitions"
        )
    observations: list[ExternalAssessmentObservation] = []
    prepared = []
    for result in state["plans"]:
        item = load_ready(store, result["reference"])
        # A marker's receipt identities must all have participated in the
        # selected-original proof, including acknowledged old bundles on
        # recovery. Retained originals of failed plans may also be selected.
        expected_bundles = {
            key for stage, _ in item.stages.values() for key in stage.raw_bundle_keys
        }
        bundles, selected = result.get("bundle_receipts"), state["selected_digests"]
        if (
            not isinstance(bundles, dict)
            or bundles.keys() != expected_bundles
            or any(
                not isinstance(identities, dict)
                or not identities
                or any(
                    receipt_id not in selected or selected[receipt_id] != digest
                    for receipt_id, digest in identities.items()
                )
                for identities in bundles.values()
            )
        ):
            raise LakePublishError("native marker receipts differ from the selected original proof")
        own = [
            observation
            for stage, _ in item.stages.values()
            for observation in stage.result.observations
        ]
        prepared.append((item, result, own))
        observations.extend(own)
    retained = (
        same_run_readback
        if same_run_readback is not None and same_run_readback.name == pointer.manifest_sha256
        else None
    )
    prior_names = (SOURCE_RESPONSES_DATASET, EQUITY_WEB_RECEIPT_HEADERS.name)
    cache = _SealReadback(
        store,
        directory,
        retained,
        same_run_mirror=same_run_mirror if retained is not None else None,
        prior_originals=frozenset(
            obj
            for name in prior_names
            if name in before.dataset_manifests
            for part in before.dataset_manifest(name).partitions
            for obj in part.objects
        )
        if retained is not None and same_run_mirror is not None
        else frozenset(),
    )
    with lake_session() as session:
        if receipt_set is not None:
            verify_receipt_set(
                session,
                before=before,
                release=after,
                cache=cache,
                handoff=receipt_set,
                selected_digests=state["selected_digests"],
            )
        external_assessment_verify_release_history(
            session,
            release=after,
            cache=cache,
            expected_history=state["history"],
            observations=observations,
            partitions=changed,
        )
    verify_held(store, handle)
    confirmed = _serving_pointer(store)
    if confirmed != current or confirmed.payload != current.payload:
        raise LakePublishError("native receipt Machine changed before acknowledgement")
    results = []
    for item, result, own in prepared:
        verify_held(store, handle)
        plan = item.plan
        terminal: dict[str, object] = {
            "format": PARTIAL_TERMINAL_FORMAT if item.confirmed_partial else PUBLISHED_FORMAT,
            "plan_sha256": plan.plan_sha256,
            "release_id": after.release_id,
            "release_manifest_sha256": after.manifest_sha256,
            "expected_pairs": len(plan.tickers) * len(plan.sources),
            "observations": len(own),
            "readback": "verified",
        }
        if item.confirmed_partial or item.cumulative:
            terminal["state_counts"] = item.accounting["state_counts"]
            terminal["receipt_date_coverage"] = receipt_date_coverage(plan, own)
        if item.cumulative:
            terminal["format"] = "external-assessment-integration-ack-v1"
            terminal["reference"] = result["reference"]
            terminal["bundle_receipts"] = result["bundle_receipts"]
            key = acknowledgement_key(plan, result["reference"])
            existing = read_acknowledgement(store, item, result["reference"])
        else:
            key = prefix(plan.run_id) + "/published.json"
            existing = read_terminal(store, plan)
        if existing is None:
            put_private(
                store,
                key,
                json.dumps(terminal, sort_keys=True).encode(),
                previous_etag=None,
            )
        results.append({"run_id": plan.run_id, "source": plan.sources[0], **terminal, **result})
    transfers = cache.transfers.as_dict()
    transfers.update(
        prior_mirror_objects=cache.prior_mirror_objects,
        prior_mirror_bytes=cache.prior_mirror_bytes,
    )
    with suppress(OSError):
        print(
            f"external seal readback: {json.dumps(transfers, sort_keys=True)}",
            file=sys.stderr,
            flush=True,
        )
    return results
