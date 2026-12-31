"""Prove a disposable native projection against its previously published rows."""

from __future__ import annotations

import hashlib
import sqlite3
from collections.abc import Callable
from datetime import date
from pathlib import Path
from typing import Any, cast

import pyarrow.parquet as pq  # type: ignore[import-untyped]
from pydantic import JsonValue

from baibai_engine.machine_analysis.generation.contracts import InputSnapshot
from baibai_engine.machine_analysis.generation.full_day_inputs import (
    FullDayInputContract,
    read_full_day_input,
)
from baibai_engine.machine_analysis.observations.jquants_decode import (
    JQUANTS_NUMERIC_PROJECTION_REVISION,
)
from baibai_engine.storage.objects.r2 import LakePublishError, ObjectStore
from baibai_engine.storage.snapshots.contracts import (
    PROJECTION_REVISION_METADATA_KEY,
    LakeDataset,
)
from baibai_engine.storage.snapshots.models import DatasetManifest
from baibai_engine.storage.snapshots.objects import LakeObjectError, mirror_path
from baibai_engine.storage.snapshots.sources import sha256_file
from baibai_engine.storage.snapshots.writer import LakeBuildError, validate_snapshot_parity


class SavedProjectionRevisionMismatch(ValueError):
    """The saved projection must not be rebuilt with a different interpretation."""


def require_native_source_layout(connection: sqlite3.Connection, *, source: str) -> None:
    """Reject old SQL originals for an independently owned native projection."""
    if (
        connection.execute(
            "SELECT 1 FROM jquants_source_pages WHERE source=? LIMIT 1", (source,)
        ).fetchone()
        is not None
    ):
        raise ValueError(f"{source} legacy raw pages are outside the current native layout")


def require_current_projection_revision(summary: dict[str, JsonValue]) -> str:
    """Require the numeric revision before treating a selection as a projection."""
    if summary.get("projection_revision") != JQUANTS_NUMERIC_PROJECTION_REVISION:
        raise SavedProjectionRevisionMismatch(
            "Saved J-Quants projection revision is missing or differs from this code; "
            "read the current published values instead; "
            "a projection from current inputs is a new result."
        )
    return JQUANTS_NUMERIC_PROJECTION_REVISION


def require_current_saved_projection(summary: dict[str, JsonValue]) -> None:
    # 原本の選択と違い、集計済みの coverage は数値の解釈に依存する。
    has_projection = "projection_revision" in summary or "coverage_status" in summary
    if has_projection:
        require_current_projection_revision(summary)


def _missing_only_summary(
    previous_input: InputSnapshot | None, *, digest: str, namespace: str, input_format: str
) -> dict[str, JsonValue] | None:
    # A partial manifest alone cannot prove whether an adopted row was rejected.
    # Only the matching, previously published model input can distinguish a
    # missing receipt from a partial normalization of a received original.
    if previous_input is None:
        return None
    try:
        saved = InputSnapshot.model_validate_json(previous_input.model_dump_json())
        descriptor = saved.descriptor
        if (
            saved.kind != "native_l1"
            or saved.reference != f"{namespace}-{saved.sha256}"
            or descriptor is None
            or descriptor.get("format") != input_format
            or descriptor.get("selection_sha256") != digest
        ):
            return None
        summary = descriptor.get("summary")
        if not isinstance(summary, dict):
            return None
        require_current_projection_revision(summary)
        if (
            summary.get("coverage_status") != "partial"
            or summary.get("raw_coverage_status") != "partial"
            or any(
                type(summary.get(name)) is not int or summary.get(name) != 0
                for name in ("partial_days", "failed_days", "held_days")
            )
        ):
            return None
        missing = summary.get("unavailable_days")
        adopted = summary.get("adopted_requests")
        if type(missing) is not int or missing <= 0 or type(adopted) is not int or adopted <= 0:
            return None
        day_key = {
            "jquants-margin-alerts": "publication_days",
            "jquants-short-sale-reports": "disclosure_days",
        }.get(namespace)
        if (
            day_key is None
            or type(summary.get(day_key)) is not int
            or summary[day_key] != missing + adopted
            or descriptor.get("as_of") != summary.get("selection_end")
        ):
            return None
        return summary
    except (TypeError, ValueError):
        return None


def _missing_only_scopes(summary: dict[str, JsonValue], scopes: dict[str, Any]) -> bool:
    # The fixed selection includes every requested day, including empty/missing
    # days. A missing day carrying a failure or held attempt is not this case.
    if not scopes or min(scopes) != summary.get("selection_start"):
        return False
    if max(scopes) != summary.get("selection_end"):
        return False
    adopted = 0
    for scope in scopes.values():
        if not isinstance(scope, dict):
            return False
        if not scope:
            continue
        if (
            not isinstance(scope.get("adopted"), str)
            or not scope["adopted"]
            or not isinstance(scope.get("confirmed_at"), str)
            or not scope["confirmed_at"]
            or scope.get("failure")
            or scope.get("held")
        ):
            return False
        adopted += 1
    return adopted == summary.get("adopted_requests") and (
        len(scopes) - adopted == summary.get("unavailable_days")
    )


def projection_selection_sha256(previous: DatasetManifest | None, *, namespace: str) -> str | None:
    """Identify one prior native selection; this alone is not projection proof."""
    if previous is None:
        return None
    sources = {source for part in previous.partitions for source in part.sources}
    if len(sources) != 1:
        return None
    source = next(iter(sources))
    return source.sha256 if source.kind == "native_l1" and source.namespace == namespace else None


def verified_cached_scopes(
    store: ObjectStore,
    previous: DatasetManifest | None,
    *,
    market: Path,
    mirror_root: Path,
    dataset: LakeDataset,
    namespace: str,
    input_format: str,
    read_scopes: Callable[[dict[str, JsonValue]], dict[str, Any]],
    previous_input: InputSnapshot | None = None,
) -> dict[str, Any]:
    """Reuse complete days of a native projection whose Parquet and SQLite agree.

    A missing or damaged prior projection is optional: the source caller falls
    back to its fixed L1. Counts and mutable SQLite coverage are not cache proof;
    an older numeric interpretation must also be rebuilt from that same L1.
    """
    digest = projection_selection_sha256(previous, namespace=namespace)
    if previous is None or digest is None:
        return {}
    missing_only = None
    if previous.coverage_status == "partial":
        missing_only = _missing_only_summary(
            previous_input, digest=digest, namespace=namespace, input_format=input_format
        )
        if missing_only is None:
            return {}
    descriptor: dict[str, JsonValue] = {"format": input_format, "selection_sha256": digest}
    objects = tuple(obj for part in previous.partitions for obj in part.objects)
    if not objects:
        return {}
    try:
        for obj in objects:
            path = mirror_path(mirror_root, obj.key)
            if not path.is_file() or sha256_file(path) != obj.sha256:
                payload = store.get_bytes(obj.key)
                if len(payload) != obj.bytes or hashlib.sha256(payload).hexdigest() != obj.sha256:
                    return {}
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(payload)
            if (pq.read_metadata(path).metadata or {}).get(
                PROJECTION_REVISION_METADATA_KEY
            ) != JQUANTS_NUMERIC_PROJECTION_REVISION.encode():
                return {}
        validate_snapshot_parity(
            dataset=dataset,
            sqlite_path=market,
            mirror_root=mirror_root,
            manifest=previous,
        )
        cached = read_scopes(descriptor)
        if missing_only is not None and not _missing_only_scopes(missing_only, cached):
            return {}
        return cached
    except (
        KeyError,
        ValueError,
        OSError,
        sqlite3.DatabaseError,
        LakeBuildError,
        LakeObjectError,
        LakePublishError,
    ):
        return {}


def reusable_projection_days(
    store: ObjectStore,
    previous: DatasetManifest | None,
    *,
    market: Path,
    mirror_root: Path,
    dataset: LakeDataset,
    namespace: str,
    contract: FullDayInputContract,
    scopes: dict[str, Any],
    previous_input: InputSnapshot | None = None,
) -> dict[date, str]:
    cached = verified_cached_scopes(
        store,
        previous,
        market=market,
        mirror_root=mirror_root,
        dataset=dataset,
        namespace=namespace,
        input_format=contract.input_format,
        previous_input=previous_input,
        read_scopes=lambda descriptor: cast(
            dict[str, Any],
            read_full_day_input(store, descriptor, days=None, contract=contract)["scopes"],
        ),
    )
    # 同じ原本でも再確認時刻は変わるため、今回の L1 の時刻を使う。
    return {
        date.fromisoformat(day): scope["confirmed_at"]
        for day, scope in scopes.items()
        if scope.get("adopted")
        and scope["adopted"] == cached.get(day, {}).get("adopted")
        and (
            previous is None
            or previous.coverage_status == "complete"
            or not (scope.get("failure") or scope.get("held"))
        )
    }
