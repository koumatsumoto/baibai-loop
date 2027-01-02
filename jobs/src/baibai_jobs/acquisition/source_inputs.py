"""Publish and read economic acquisition inputs from private staging."""

from __future__ import annotations

import json
import shutil
import sys
import tempfile
from collections.abc import Callable
from contextlib import AbstractContextManager, nullcontext, suppress
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, cast

from baibai_engine.data_collection.acquisition.policy import (
    acquisition_group_sources,
    retains_all_returned_periods,
)
from baibai_engine.data_collection.acquisition.policy import (
    acquisition_groups as economic_acquisition_groups,
)
from baibai_engine.data_collection.acquisition.policy import source_policy as economic_source_policy
from baibai_engine.data_collection.receipts.native_sources.handoff import (
    export_pmi_input,
)
from baibai_engine.data_collection.receipts.native_sources.handoff import (
    export_receipts as export_economic_receipts,
)
from baibai_engine.data_collection.receipts.native_sources.planning_inputs import (
    IncompatiblePlanningInput,
    export_day_input,
    has_day_input,
    same_scoped_input,
)
from baibai_engine.data_collection.receipts.native_sources.store import EconomicSchemaError
from baibai_engine.storage.json import write_json_atomic
from baibai_engine.storage.objects.json import put_private, read_private
from baibai_engine.storage.objects.r2 import (
    ImmutableObjectDeleter,
    LakePublishError,
    ObjectStore,
    RemoteObject,
)
from baibai_engine.storage.snapshots.sources import sha256_file
from baibai_jobs.acquisition.economic_input_retirement import (
    EconomicRetirementDeferred,
    outstanding_retirement,
    retire_confirmed_predecessor,
    verified_predecessor,
    verify_retirement_selection,
)
from baibai_jobs.acquisition.economic_staging import (
    ScopedInputMissing,
    load_handoff,
    save_handoff,
    stage_prefix,
)


class GuardedInputStore:
    """Check fixed canonical ownership immediately before every source-state PUT."""

    def __init__(self, store: ObjectStore, before_put: Callable[[], None]) -> None:
        self.store, self.before_put = store, before_put

    def head(self, key: str) -> RemoteObject | None:
        return self.store.head(key)

    def get_bytes(self, key: str) -> bytes:
        return self.store.get_bytes(key)

    def download_file(self, key: str, path: Path, *, expect_bytes: int | None = None) -> None:
        self.store.download_file(key, path, expect_bytes=expect_bytes)

    def put_file(
        self,
        key: str,
        path: Path,
        *,
        sha256: str,
        content_md5: str,
        content_type: str,
        if_match: str | None = None,
        if_none_match: bool = False,
    ) -> RemoteObject:
        self.before_put()
        return self.store.put_file(
            key,
            path,
            sha256=sha256,
            content_md5=content_md5,
            content_type=content_type,
            if_match=if_match,
            if_none_match=if_none_match,
        )


def input_key(group: str) -> str:
    allowed = {"economic-" + name for name in economic_acquisition_groups()}
    if group not in allowed:
        raise ValueError("unsupported source input group")
    return f"coordination/source-inputs/{group}.json"


def publish_input(
    store: GuardedInputStore,
    *,
    economic: Path,
    identity: str,
    asof: date,
    generations: dict[str, str],
    group: str,
    economic_readback: Path,
    measure_phase: Callable[[str], AbstractContextManager[None]] | None = None,
) -> str:
    key = input_key(group)
    if not isinstance(cast(object, store), GuardedInputStore) or not isinstance(
        cast(object, economic_readback), Path
    ):
        raise ValueError("economic input publication requires the economic publication owner")
    reader = store.store
    if not isinstance(reader, ImmutableObjectDeleter):
        raise ValueError("economic input publication owner requires immutable retirement")
    if (
        set(generations) != {"economic_etag"}
        or not isinstance(generations.get("economic_etag"), str)
        or not generations["economic_etag"]
    ):
        raise ValueError("invalid economic input generation")
    with tempfile.TemporaryDirectory(prefix="baibai-source-input-") as temporary:
        directory = Path(temporary)
        path = directory / "receipts.sqlite"
        with measure_phase("export") if measure_phase is not None else nullcontext():
            if has_day_input(group):
                export_day_input(economic, path, group=group)
            else:
                source_ids = sorted(
                    source.source_id
                    for source in acquisition_group_sources(group.removeprefix("economic-"))
                    # Neither a complete archive nor a current page needs old seed rows.
                    if not retains_all_returned_periods(source)
                    and not economic_source_policy(source).current_only
                )
                if group == "economic-spglobal_pmi":
                    export_pmi_input(economic, path, source_ids=source_ids)
                else:
                    export_economic_receipts(
                        economic,
                        path,
                        source_ids=source_ids,
                        since=datetime.min.replace(tzinfo=UTC),
                    )
        issued = datetime.now(UTC)
        report: dict[str, object] = {
            "group": group,
            "asof": asof.isoformat(),
            "canonical_generations": generations,
            "created_at": issued.isoformat(),
        }
        stage_id = f"{group}-{identity}"
        write_json_atomic(directory / "result.json", report)
        # The lease guards mutations; the underlying GET owns returned metadata.
        prior = read_private(reader, key)
        reusable = None
        current_stage = None
        old_pointer: dict[str, Any] = {}
        old_stage = None
        predecessor = None
        if prior is not None:
            try:
                value = json.loads(prior.payload)
                if isinstance(value, dict):
                    old_pointer = value
                old_stage = old_pointer.get("stage_id")
                if isinstance(old_stage, str) and old_stage.startswith(group + "-"):
                    old_prefix = stage_prefix(old_stage, namespace="source-inputs")
                    old_handoff = read_private(reader, old_prefix + "/handoff.json")
                    if old_handoff is not None:
                        candidate = json.loads(old_handoff.payload)
                        result = candidate.get("result") if isinstance(candidate, dict) else None
                        if isinstance(result, dict) and result.get("group") == group:
                            reusable = candidate
                            old_generations = old_pointer.get("canonical_generations")
                            predecessor = verified_predecessor(
                                group, old_stage, old_handoff, generations=old_generations
                            )
                            unchanged: dict[str, object] = {
                                "stage_id": old_stage,
                                "canonical_generations": old_generations,
                            }
                            if "retired" in old_pointer:
                                unchanged["retired"] = old_pointer["retired"]
                            # Only the issued date and canonical ETag may differ;
                            # save_handoff still compares this group's exact body and wire.
                            issued_day = result.get("asof")
                            comparable_report = (
                                {
                                    **report,
                                    "asof": issued_day,
                                    "canonical_generations": old_generations,
                                }
                                if predecessor is not None
                                and isinstance(issued_day, str)
                                and date.fromisoformat(issued_day).isoformat() == issued_day
                                else None
                            )
                            if (
                                comparable_report is not None
                                and old_pointer == unchanged
                                and isinstance(result.get("created_at"), str)
                                and result
                                == {**comparable_report, "created_at": result["created_at"]}
                                and datetime.fromisoformat(result["created_at"]) <= issued
                            ):
                                current_stage = old_stage
            except (ValueError, TypeError):
                # Unusable old metadata must not prevent publishing a fresh input.
                pass
        confirmed_previous = None
        if prior is not None and "retired" in old_pointer:
            prior_directory = economic_readback.with_suffix(".prior")

            def confirm_current() -> None:
                nonlocal confirmed_previous
                if not isinstance(old_stage, str):
                    raise LakePublishError("economic cleanup needs the selected generation")
                _confirm_economic_input(
                    reader,
                    group,
                    prior_directory,
                    stage=old_stage,
                    generations=old_pointer["canonical_generations"],
                    measure_phase=measure_phase,
                )
                confirmed_previous = prior_directory

            try:
                pending = outstanding_retirement(reader, group, old_pointer)
            except EconomicRetirementDeferred:
                # A temporarily unavailable detached manifest is not proof that
                # the previous CAS and its exact selected input were accepted.
                confirm_current()
                verify_retirement_selection(reader, key, prior, store.before_put)
                raise
            if pending is not None:
                confirm_current()
                if not retire_confirmed_predecessor(
                    reader,
                    group,
                    key,
                    prior,
                    pending,
                    before_delete=store.before_put,
                ):
                    raise EconomicRetirementDeferred(accepted_stage=None)
        if current_stage is not None and predecessor is not None and reusable is not None:
            # Keep the same manifest shape as the exact-byte reuse gate.
            expected_fields = {"result", "receipt_sha256", "receipt_bytes"}
            if "planning_key" in reusable:
                expected_fields.update(("planning_key", "receipt_format"))
            else:
                expected_fields.add("receipt_key")
            if reusable.keys() != expected_fields:
                current_stage = None
        if current_stage is not None and predecessor is not None:
            # SQLite versions/page layouts can change bytes without changing any
            # acquisition input. The old wire still needs its own exact readback.
            fresh_sha = sha256_file(path)
            old_body = predecessor.body
            if fresh_sha != old_body.sha256:
                previous = confirmed_previous
                if previous is None:
                    remote = reader.head(old_body.key)
                    if (
                        remote is not None
                        and remote.size == old_body.size
                        and remote.metadata.get("sha256") == old_body.sha256
                    ):
                        try:
                            _confirm_economic_input(
                                reader,
                                group,
                                economic_readback,
                                stage=current_stage,
                                generations=old_pointer["canonical_generations"],
                                measure_phase=measure_phase,
                            )
                        except (ScopedInputMissing, IncompatiblePlanningInput, EconomicSchemaError):
                            # Missing or obsolete planning data cannot be reused.
                            # No transport or integrity error is swallowed.
                            pass
                        else:
                            previous = economic_readback
                if previous is not None:
                    previous_body = previous / "receipts.sqlite"
                    if (
                        previous_body.stat().st_size != old_body.size
                        or sha256_file(previous_body) != old_body.sha256
                    ):
                        raise LakePublishError(
                            "economic scoped input body changed during comparison"
                        )
                equivalent = previous is not None and same_scoped_input(
                    previous / "receipts.sqlite", path, group=group
                )
                if measure_phase is not None and sys.stderr is not None:
                    reason = (
                        "same_scope"
                        if equivalent
                        else "different_scope"
                        if previous is not None
                        else "unavailable_previous"
                    )
                    with suppress(OSError, ValueError):
                        print(
                            f"economic input wire comparison: group={group} outcome={reason} "
                            f"previous_sha256={old_body.sha256} fresh_sha256={fresh_sha}",
                            file=sys.stderr,
                            flush=True,
                        )
                if equivalent:
                    if previous != economic_readback:
                        assert previous is not None
                        economic_readback.mkdir(parents=True, exist_ok=True)
                        for name in ("receipts.sqlite", "result.json"):
                            shutil.copyfile(previous / name, economic_readback / name)
                    return current_stage
        stage_id = save_handoff(
            store,
            stage_id,
            directory,
            namespace="source-inputs",
            reusable_receipt=reusable,
            current_input_stage=current_stage,
            input_group=group,
        )
        if stage_id == current_stage:
            # save_handoff confirmed the same wire and body. Read back the
            # existing selection as issued; never claim a newer canonical ETag.
            _confirm_economic_input(
                reader,
                group,
                economic_readback,
                stage=stage_id,
                generations=old_pointer["canonical_generations"],
                measure_phase=measure_phase,
            )
            return stage_id
        pointer_value: dict[str, object] = {
            "stage_id": stage_id,
            "canonical_generations": generations,
        }
        if predecessor is not None and stage_id != old_stage:
            pointer_value["retired"] = predecessor.record()
        pointer = json.dumps(pointer_value, sort_keys=True).encode()
        published = prior
        if prior is None or prior.payload != pointer:
            published = put_private(
                store, key, pointer, previous_etag=prior.etag if prior else None
            )
        _confirm_economic_input(
            reader,
            group,
            economic_readback,
            stage=stage_id,
            generations=generations,
            measure_phase=measure_phase,
        )
        if predecessor is not None and stage_id != old_stage:
            assert published is not None
            if not retire_confirmed_predecessor(
                reader,
                group,
                key,
                published,
                predecessor,
                before_delete=store.before_put,
            ):
                raise EconomicRetirementDeferred(accepted_stage=stage_id)
        return stage_id


def _confirm_economic_input(
    store: ObjectStore,
    group: str,
    directory: Path,
    *,
    stage: str,
    generations: object,
    measure_phase: Callable[[str], AbstractContextManager[None]] | None = None,
) -> None:
    with measure_phase("confirm") if measure_phase is not None else nullcontext():
        metadata = load_input(store, group, None, directory, expected_stage=stage)
        if metadata["canonical_generations"] != generations:
            raise LakePublishError("economic scoped input generation changed during readback")


def load_input(
    store: ObjectStore,
    group: str,
    database: Path | None,
    directory: Path,
    *,
    expected_stage: str | None = None,
) -> dict[str, object]:
    """Download only this group's immutable input; never fall back to the full DB."""
    key = input_key(group)
    saved = read_private(store, key)
    if saved is None:
        raise LakePublishError(
            "scoped source input is missing; initialize through common integration"
        )

    def selection(payload: bytes) -> tuple[str, dict[str, object]]:
        pointer = json.loads(payload)
        if not isinstance(pointer, dict):
            raise LakePublishError("invalid scoped source input pointer")
        stage_id, generations = pointer.get("stage_id"), pointer.get("canonical_generations")
        if (
            not isinstance(stage_id, str)
            or not stage_id.startswith(group + "-")
            or not isinstance(generations, dict)
        ):
            raise LakePublishError("invalid scoped source input pointer")
        return stage_id, generations

    stage_id, generations = selection(saved.payload)
    if expected_stage is not None and stage_id != expected_stage:
        raise LakePublishError("economic scoped input stage changed during readback")
    for retry in (False, True):
        try:
            load_handoff(
                store,
                stage_id,
                directory,
                namespace="source-inputs",
                input_group=group,
                input_generations=generations,
            )
        except ScopedInputMissing:
            # Only latest consumers may repin, and only when a selected member disappeared.
            if retry or expected_stage is not None:
                raise
            latest = read_private(store, key)
            if latest is None or latest.etag == saved.etag:
                raise
            next_stage, next_generations = selection(latest.payload)
            if next_stage == stage_id:
                raise
            stage_id, generations = next_stage, next_generations
        else:
            break
    report = json.loads((directory / "result.json").read_text(encoding="utf-8"))
    if database is not None:
        database.parent.mkdir(parents=True, exist_ok=True)
        if database.exists():
            raise FileExistsError(database)
        shutil.copyfile(directory / "receipts.sqlite", database)
    return cast("dict[str, object]", report)
