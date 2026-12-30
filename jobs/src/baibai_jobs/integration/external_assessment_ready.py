"""Freeze exact inspected cohort stages for the independently scheduled integration."""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, cast

from baibai_engine.storage.objects.json import (
    SavedObject,
    put_private,
    read_fixed_private,
    read_write_once_private,
)
from baibai_engine.storage.objects.r2 import (
    LakeCASConflict,
    LakePublishError,
    ObjectStore,
    R2Error,
)
from baibai_jobs.acquisition.external_assessments.cohorts import RunPlan, summarize
from baibai_jobs.acquisition.external_assessments.collection import SOURCES
from baibai_jobs.acquisition.external_assessments.identity import COORDINATION_PREFIX
from baibai_jobs.acquisition.external_assessments.raw import (
    retained_key,
    verify_retained_raw_bundle,
)
from baibai_jobs.acquisition.external_assessments.staging import (
    CohortStage,
    load_stage,
    prefix,
    read_plan,
    read_terminal,
    require_extension,
    stage_bytes,
    valid_state_counts,
)
from baibai_jobs.acquisition.receipts import ReceiptStore

_ConfirmedStages = dict[str, tuple[CohortStage, SavedObject]]


@dataclass(frozen=True)
class PreparedPlan:
    plan: RunPlan
    stages: dict[int, tuple[CohortStage, str]]
    accounting: dict[str, object]
    confirmed_partial: bool
    cumulative: bool = False


def prepare_saved_stages(
    plan: RunPlan,
    stages: dict[int, tuple[CohortStage, str]],
    *,
    confirmed_partial: bool = False,
    cumulative: bool = False,
) -> PreparedPlan:
    """Apply the same exact/partial checks to an immutable stage selection."""
    if cumulative and confirmed_partial:
        raise ValueError("cumulative publication cannot close an explicit partial plan")
    results = [stage.result for stage, _ in stages.values()]
    if not (confirmed_partial or cumulative) and any(
        entry.http_status in {401, 403, 429} for result in results for entry in result.entries
    ):
        raise ValueError(
            "blocked provider response requires explicit confirmed partial publication"
        )
    accounting = summarize(plan, results, require_all=not (confirmed_partial or cumulative))
    if not (confirmed_partial or cumulative) and not accounting["attempted_completeness"]:
        raise ValueError("external assessment publication requires all fixed pairs attempted")
    states = cast("dict[str, int]", accounting["state_counts"])
    if confirmed_partial and not (states["success"] or states["normal_null"]):
        raise ValueError(
            "external assessment partial publication requires confirmed typed observations"
        )
    if cumulative and states["unattempted"] == accounting["expected_pairs"]:
        raise ValueError("cumulative handoff requires at least one attempted pair")
    return PreparedPlan(plan, stages, accounting, confirmed_partial, cumulative)


def _is_current_source_plan(plan: RunPlan) -> bool:
    return len(plan.sources) == 1 and plan.sources[0] in SOURCES


def _existing_ready_reference(
    key: str, value: dict[str, object], saved: SavedObject
) -> dict[str, str]:
    previous = json.loads(saved.payload)
    previous.pop("created_at")
    if json.dumps(previous, sort_keys=True) != json.dumps(value, sort_keys=True):
        raise ValueError("external ready identity has different stage content")
    return {"key": key, "sha256": hashlib.sha256(saved.payload).hexdigest()}


def _ready_key(plan: RunPlan, value: dict[str, object]) -> str:
    identity = hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()
    return prefix(plan.run_id) + f"/ready-{identity}.json"


def _ready_markers(store: ReceiptStore, plan: RunPlan) -> set[str]:
    root = prefix(plan.run_id) + "/"
    return {
        marker
        for marker, _ in store.iter_objects(root)
        if marker.startswith((root + "ready-", root + "ack-"))
        or marker == root + "published.json"
    }


def save_ready(store: ReceiptStore, item: PreparedPlan) -> dict[str, str]:
    plan = item.plan
    if not _is_current_source_plan(plan):
        raise ValueError("only a current external assessment source can enter integration")
    stages = []
    serialized = []
    for index, (stage, _) in sorted(item.stages.items()):
        payload = stage_bytes(plan, stage)
        digest = hashlib.sha256(payload).hexdigest()
        key = prefix(plan.run_id) + f"/confirmed-stages/{digest}.json"
        stages.append({"index": index, "key": key, "sha256": digest})
        serialized.append((stage, key, payload))
    value: dict[str, object] = {
        "run_id": plan.run_id,
        "source": plan.sources[0],
        "plan_sha256": plan.plan_sha256,
        "confirmed_partial": item.confirmed_partial,
        "stages": stages,
    }
    if item.cumulative:
        value["mode"] = "cumulative-v1"
    key = _ready_key(plan, value)
    states = cast("dict[str, int]", item.accounting["state_counts"])
    if (
        item.cumulative
        and not item.confirmed_partial
        and states["failure"] == states["unattempted"] == 0
    ):
        root = prefix(plan.run_id) + "/"
        markers = _ready_markers(store, plan)
        if (
            len(markers) == 2
            and key in markers
            and any(marker.startswith(root + "ack-") for marker in markers)
        ):
            saved = read_write_once_private(store, key)
            if saved is not None:
                reference = _existing_ready_reference(key, value, saved)
                if markers == {key, acknowledgement_key(plan, reference)}:
                    ack = read_acknowledgement(store, item, reference)
                    if ack is not None:
                        _, complete = _acknowledged_bundle_receipts(item, ack)
                        if complete:
                            # 同じ完全受領済み集合の正本読戻し証明。原本を新たに使わない。
                            return reference

    acknowledged, confirmed_stages = (
        _acknowledged_bundles(store, plan) if item.cumulative else ({}, {})
    )
    for stage, confirmed_key, payload in serialized:
        if item.cumulative:
            for bundle in stage.raw_bundle_keys:
                if bundle not in acknowledged:
                    verify_retained_raw_bundle(store, bundle)
        # Reuse the immutable object read while validating an ACK in this invocation.
        confirmed = confirmed_stages.get(confirmed_key)
        saved = (
            confirmed[1] if confirmed is not None else read_write_once_private(store, confirmed_key)
        )
        if saved is None:
            put_private(store, confirmed_key, payload, previous_etag=None)
        elif saved.payload != payload:
            raise LakePublishError("confirmed external stage identity conflicts")
    saved = read_write_once_private(store, key)
    if saved is not None:
        return _existing_ready_reference(key, value, saved)
    value["created_at"] = datetime.now(UTC).isoformat()
    saved = put_private(store, key, json.dumps(value, sort_keys=True).encode(), previous_etag=None)
    return {"key": key, "sha256": hashlib.sha256(saved.payload).hexdigest()}


def _read_ready_value(store: ObjectStore, reference: dict[str, str]) -> dict[str, Any]:
    saved = read_fixed_private(store, reference["key"], sha256=reference["sha256"])
    if saved is None:
        raise ValueError("fixed external ready selection changed")
    return cast("dict[str, Any]", json.loads(saved.payload))


def load_ready(store: ObjectStore, reference: dict[str, str]) -> PreparedPlan:
    return _load_ready(store, reference, {})


def _load_ready(
    store: ObjectStore, reference: dict[str, str], confirmed_stages: _ConfirmedStages
) -> PreparedPlan:
    value = _read_ready_value(store, reference)
    plan = _bound_plan(read_plan(store, value["run_id"]), value)
    if not _is_current_source_plan(plan):
        raise ValueError("only a current external assessment source can enter integration")
    return _prepare_ready(store, value, plan, confirmed_stages)


def load_pending_ready(
    store: ReceiptStore, reference: dict[str, str]
) -> tuple[PreparedPlan, dict[str, dict[str, str]] | None] | None:
    """Load one exact pending set and its prior acknowledgements together."""
    confirmed_stages: _ConfirmedStages = {}
    item = _load_ready(store, reference, confirmed_stages)
    if read_terminal(store, item.plan) is not None or (
        item.cumulative and read_acknowledgement(store, item, reference) is not None
    ):
        return None
    bundles = (
        _acknowledged_bundles(
            store, item.plan, confirmed_stages=confirmed_stages, saved_plan=item.plan
        )[0]
        if item.cumulative
        else None
    )
    return item, bundles


def _bound_plan(plan: RunPlan | None, value: dict[str, Any]) -> RunPlan:
    if (
        plan is None
        or plan.run_id != value["run_id"]
        or plan.plan_sha256 != value["plan_sha256"]
        or plan.sources != (value["source"],)
    ):
        raise ValueError("external ready selection differs from its exact plan")
    return plan


def _prepare_ready(
    store: ObjectStore,
    value: dict[str, Any],
    plan: RunPlan,
    confirmed_stages: _ConfirmedStages,
) -> PreparedPlan:
    stages = {}
    if type(value["confirmed_partial"]) is not bool:
        raise ValueError("external partial confirmation must be explicit")
    for stage_ref in value["stages"]:
        expected_key = prefix(plan.run_id) + f"/confirmed-stages/{stage_ref['sha256']}.json"
        if stage_ref["key"] != expected_key or stage_ref["index"] in stages:
            raise ValueError("invalid confirmed stage scope")
        confirmed = confirmed_stages.get(expected_key)
        if confirmed is None:
            saved = read_fixed_private(store, expected_key, sha256=stage_ref["sha256"])
            if saved is None:
                raise ValueError("confirmed external cohort snapshot changed")
            confirmed = (load_stage(plan, saved.payload), saved)
            confirmed_stages[expected_key] = confirmed
        stage, saved = confirmed
        if stage.result.cohort_index != stage_ref["index"]:
            raise ValueError("confirmed external cohort index changed")
        stages[stage_ref["index"]] = (stage, saved.etag)
    mode = value.get("mode")
    if mode not in (None, "cumulative-v1"):
        raise ValueError("unknown external ready mode")
    return prepare_saved_stages(
        plan, stages, confirmed_partial=value["confirmed_partial"], cumulative=mode is not None
    )


def acknowledgement_key(plan: RunPlan, reference: dict[str, str]) -> str:
    return prefix(plan.run_id) + f"/ack-{reference['sha256']}.json"


def read_acknowledgement(
    store: ObjectStore, item: PreparedPlan, reference: dict[str, str]
) -> dict[str, object] | None:
    saved = read_write_once_private(store, acknowledgement_key(item.plan, reference))
    if saved is None:
        return None
    return _validate_acknowledgement(item.plan, reference, json.loads(saved.payload), item)


def _validate_acknowledgement(
    plan: RunPlan, reference: dict[str, str], value: Any, prepared: PreparedPlan | None = None
) -> dict[str, object]:
    if (
        not isinstance(value, dict)
        or value.get("format") != "external-assessment-integration-ack-v1"
        or value.get("reference") != reference
        or value.get("plan_sha256") != plan.plan_sha256
        or value.get("readback") != "verified"
        or not isinstance(value.get("release_id"), str)
        or not value["release_id"]
        or not isinstance(value.get("release_manifest_sha256"), str)
        or re.fullmatch(r"[0-9a-f]{64}", value["release_manifest_sha256"]) is None
        or value.get("expected_pairs") != len(plan.tickers) * len(plan.sources)
        or not valid_state_counts(value)
        or value["state_counts"]["unattempted"] == value["expected_pairs"]
        or (prepared is not None and value["state_counts"] != prepared.accounting["state_counts"])
    ):
        raise ValueError("external assessment acknowledgement binding changed")
    return cast("dict[str, object]", value)


def _complete_receipt_coverage(plan: RunPlan, receipts: object) -> bool:
    """Every observed pair had an original; check the saved ACK's cohort coverage."""
    if not isinstance(receipts, dict):
        return False
    counts: Counter[int] = Counter()
    seen: set[str] = set()
    for bundle, identities in receipts.items():
        scope, run_id, name = retained_key(bundle).rsplit("/", 2)
        match = re.fullmatch(r"cohort-(\d{4,})-[0-9a-f]{32}\.tar\.gz", name)
        if (
            run_id != plan.run_id
            or not scope.endswith("/bundles")
            or match is None
            or not isinstance(identities, dict)
            or not identities
        ):
            return False
        index = int(match[1])
        if not 0 <= index < len(plan.cohorts) or seen.intersection(identities):
            return False
        if any(re.fullmatch(r"[0-9a-f]{64}", digest) is None for digest in identities.values()):
            return False
        seen.update(identities)
        counts[index] += len(identities)
    return all(counts[cohort.index] >= len(cohort.pairs) for cohort in plan.cohorts)


def read_complete_acknowledgement(
    store: ReceiptStore, plan: RunPlan
) -> dict[str, object] | None:
    """Reuse one completely integrated set; never treat an unfinished ACK as closure."""
    if not _is_current_source_plan(plan):
        return None
    root = prefix(plan.run_id) + "/"
    markers = _ready_markers(store, plan)
    ready_keys = [key for key in markers if key.startswith(root + "ready-")]
    if len(markers) != 2 or len(ready_keys) != 1:
        return None
    key = ready_keys[0]
    if not any(marker.startswith(root + "ack-") for marker in markers):
        return None
    try:
        saved = read_write_once_private(store, key)
        if saved is None:
            return None
        value = json.loads(saved.payload)
        if not isinstance(value, dict):
            return None
        _bound_plan(plan, value)
        if value.get("mode") != "cumulative-v1" or value["confirmed_partial"] is not False:
            return None
        created_at = datetime.fromisoformat(value.pop("created_at"))
        if created_at.tzinfo is None or key != _ready_key(plan, value):
            return None
        reference = {"key": key, "sha256": hashlib.sha256(saved.payload).hexdigest()}
        ack_key = acknowledgement_key(plan, reference)
        if markers != {key, ack_key}:
            return None
        saved_ack = read_write_once_private(store, ack_key)
        if saved_ack is None:
            return None
        ack = _validate_acknowledgement(plan, reference, json.loads(saved_ack.payload))
        states = cast("dict[str, int]", ack["state_counts"])
        if (
            states["failure"]
            or states["unattempted"]
            or not _complete_receipt_coverage(plan, ack.get("bundle_receipts"))
        ):
            return None
        # The ACK was made only after loading this exact ready's cohort bodies and
        # verifying their original receipt membership and typed observations.
        # Confirm the full reference set, not the temporary bodies a second time.
        stages = value["stages"]
        if not isinstance(stages, list) or len(stages) != len(plan.cohorts):
            return None
        if len({stage["key"] for stage in stages}) != len(stages):
            return None
        for index, stage in enumerate(stages):
            if (
                type(stage["index"]) is not int
                or stage["index"] != index
                or re.fullmatch(r"[0-9a-f]{64}", stage["sha256"]) is None
                or stage["key"] != root + f"confirmed-stages/{stage['sha256']}.json"
            ):
                return None
    except (R2Error, LakeCASConflict):
        raise
    except (LakePublishError, ValueError, KeyError, TypeError):
        # This is an optional proof, not a new acquisition or recovery condition.
        # The ordinary path still validates the selected stages and ACKs.
        return None
    return {
        field: ack[field]
        for field in (
            "format",
            "plan_sha256",
            "release_id",
            "release_manifest_sha256",
            "expected_pairs",
            "observations",
            "readback",
            "state_counts",
        )
    }


def _contains(new: PreparedPlan, old: PreparedPlan) -> bool:
    if new.plan != old.plan or not old.stages.keys() <= new.stages.keys():
        return False
    try:
        for index, (stage, _) in old.stages.items():
            newer = new.stages[index][0]
            if stage is not newer:
                require_extension(stage, newer)
    except ValueError:
        return False
    return True


type _ReadyEntry = tuple[datetime, dict[str, str], PreparedPlan]


def _select_cumulative(entries: list[_ReadyEntry]) -> _ReadyEntry:
    selected = next(entry for entry in entries if entry[2].cumulative)
    # Extension is transitive. Any superset of all entries must replace this
    # candidate (or tie it); reject incomparable histories in the final pass.
    for entry in entries:
        if entry is selected or not entry[2].cumulative:
            continue
        if _contains(entry[2], selected[2]) and (
            entry[0] > selected[0] or not _contains(selected[2], entry[2])
        ):
            selected = entry
    if not all(_contains(selected[2], old[2]) for old in entries):
        raise ValueError("external cumulative ready sets are incomparable")
    return selected


def _pending_ready(
    store: ReceiptStore,
    run_id: str,
    keys: list[str],
    acknowledgements: set[str],
    *,
    terminal_listed: bool,
) -> dict[str, str] | None:
    plan = read_plan(store, run_id)
    if plan is None:
        raise ValueError("ready selection has no exact plan")
    if not _is_current_source_plan(plan):
        return None
    # Only an already acknowledged single-ready run can avoid the initial negative
    # terminal read. LIST establishes absence at discovery, not throughout the scan.
    defer_terminal = len(keys) == 1 and bool(acknowledgements) and not terminal_listed
    if not defer_terminal and read_terminal(store, plan) is not None:
        return None
    entries: list[_ReadyEntry] = []
    confirmed_stages: _ConfirmedStages = {}
    for key in keys:
        saved = read_write_once_private(store, key)
        if saved is None:
            # Closure may have arrived after LIST. It must be independently valid,
            # not merely present; other readiness and transport errors still fail.
            if defer_terminal and read_terminal(store, plan) is not None:
                return None
            raise ValueError("listed external ready selection is missing")
        value = json.loads(saved.payload)
        _bound_plan(plan, value)
        clock = datetime.fromisoformat(value["created_at"])
        if clock.tzinfo is None:
            raise ValueError("external ready clock must have a timezone")
        reference = {"key": key, "sha256": hashlib.sha256(saved.payload).hexdigest()}
        if (
            len(keys) == 1
            and value.get("mode") == "cumulative-v1"
            and value["confirmed_partial"] is False
        ):
            ack_key = acknowledgement_key(plan, reference)
            if ack_key in acknowledgements:
                # 正本読戻し済みの同一集合。新旧集合の包含や保存stageの再監査は要らない。
                ack = read_write_once_private(store, ack_key)
                if ack is None:
                    raise ValueError("listed external acknowledgement disappeared")
                _validate_acknowledgement(plan, reference, json.loads(ack.payload))
                return None
        # A different or unfinished selection still needs both ordinary terminal
        # checks, before reading confirmed stages and before returning it as pending.
        if defer_terminal and read_terminal(store, plan) is not None:
            return None
        entries.append((clock, reference, _prepare_ready(store, value, plan, confirmed_stages)))

    confirmed_partial_entries = [entry for entry in entries if entry[2].confirmed_partial]
    if confirmed_partial_entries:
        selected = max(confirmed_partial_entries, key=lambda entry: entry[0])
    elif any(entry[2].cumulative for entry in entries):
        selected = _select_cumulative(entries)
    else:
        selected = max(entries, key=lambda entry: entry[0])
    _, reference, item = selected
    if read_terminal(store, plan) is not None:
        return None
    if item.cumulative and read_acknowledgement(store, item, reference) is not None:
        return None
    return reference


def available_ready(store: ReceiptStore) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
    by_run: dict[str, list[str]] = {}
    acknowledgements: dict[str, set[str]] = {}
    terminal_runs: set[str] = set()
    for key, _ in store.iter_objects(COORDINATION_PREFIX):
        run_id, _, name = key.removeprefix(COORDINATION_PREFIX).partition("/")
        if name.endswith(".json"):
            if name.startswith("ready-"):
                by_run.setdefault(run_id, []).append(key)
            elif name.startswith("ack-"):
                acknowledgements.setdefault(run_id, set()).add(key)
            elif name == "published.json":
                terminal_runs.add(run_id)
    ready, failed = [], []
    for run_id, keys in sorted(by_run.items()):
        try:
            reference = _pending_ready(
                store,
                run_id,
                keys,
                acknowledgements.get(run_id, set()),
                terminal_listed=run_id in terminal_runs,
            )
            if reference is not None:
                ready.append(reference)
        except (R2Error, LakeCASConflict):
            raise
        except (LakePublishError, ValueError, KeyError, TypeError) as error:
            failed.append({"run_id": run_id, "reason": type(error).__name__})
    return ready, failed


def acknowledged_bundles(
    store: ReceiptStore, plan: RunPlan, *, require_cumulative_ready: bool = False
) -> dict[str, dict[str, str]]:
    """既にcanonical L1へ読戻した原本を、短期bundleの期限と切り離して参照する。"""
    bundles, _ = _acknowledged_bundles(
        store, plan, require_cumulative_ready=require_cumulative_ready
    )
    return bundles


def _acknowledged_bundle_receipts(
    item: PreparedPlan, ack: dict[str, object]
) -> tuple[dict[str, dict[str, str]], bool]:
    allowed = {bundle for stage, _ in item.stages.values() for bundle in stage.raw_bundle_keys}
    receipts = ack.get("bundle_receipts", {})
    if not isinstance(receipts, dict) or not receipts.keys() <= allowed:
        raise ValueError("external acknowledgement raw scope changed")
    if any(not isinstance(identities, dict) or not identities for identities in receipts.values()):
        raise ValueError("external acknowledgement requires exact raw receipt identities")
    return cast("dict[str, dict[str, str]]", receipts), receipts.keys() == allowed


def _acknowledged_bundles(
    store: ReceiptStore,
    plan: RunPlan,
    *,
    require_cumulative_ready: bool = False,
    confirmed_stages: _ConfirmedStages | None = None,
    saved_plan: RunPlan | None = None,
) -> tuple[dict[str, dict[str, str]], _ConfirmedStages]:
    bundles: dict[str, dict[str, str]] = {}
    if confirmed_stages is None:
        confirmed_stages = {}
    for key, _ in store.iter_objects(prefix(plan.run_id) + "/ack-"):
        saved = read_write_once_private(store, key)
        if saved is None:
            raise ValueError("external acknowledgement disappeared")
        value = json.loads(saved.payload)
        reference = value["reference"]
        ready_value = _read_ready_value(store, reference)
        if saved_plan is None:
            # The plan and shared hashed stages are fixed for this acknowledgement scan.
            saved_plan = read_plan(store, plan.run_id)
            if saved_plan != plan:
                raise ValueError("external acknowledged plan changed")
        if key != acknowledgement_key(plan, reference):
            raise ValueError("external acknowledged plan changed")
        bound_plan = _bound_plan(saved_plan, ready_value)
        item = _prepare_ready(store, ready_value, bound_plan, confirmed_stages)
        if require_cumulative_ready and not item.cumulative:
            raise ValueError("external acknowledgement requires a cumulative ready selection")
        ack = _validate_acknowledgement(plan, reference, value, item)
        receipts, _ = _acknowledged_bundle_receipts(item, ack)
        for bundle, identities in receipts.items():
            if bundle in bundles and bundles[bundle] != identities:
                raise ValueError("acknowledged raw receipt identities conflict")
            bundles[bundle] = identities
    return bundles, confirmed_stages
