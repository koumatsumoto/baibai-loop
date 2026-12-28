"""Read a named annual filing's reported segments from one fixed Lake release."""

from __future__ import annotations

from datetime import date, datetime

import duckdb
from pydantic import JsonValue

from baibai_engine.machine_analysis.observations.financials.edinet_facts.models import (
    FactIdentity,
    SegmentFact,
)
from baibai_engine.machine_analysis.observations.financials.snapshot_contracts import (
    EDINET_SEGMENT_FACTS,
)
from baibai_engine.storage.snapshots.duck import lake_session
from baibai_engine.storage.snapshots.objects import LakeObjectCache
from baibai_engine.storage.snapshots.reader import (
    FixedRelease,
    LakeReadError,
    accepted_dataset,
    materialize_partitions,
    partition_period,
)


def read_segment_facts(
    release: FixedRelease, cache: LakeObjectCache, identity: FactIdentity
) -> dict[str, JsonValue]:
    """No document selection, extraction, aggregation or implicit other-release lookup."""
    if datetime.fromisoformat(identity.source_submit_datetime) > release.manifest.created_at:
        raise ValueError("EDINET submission is later than the fixed release")
    name = EDINET_SEGMENT_FACTS.name
    result: dict[str, JsonValue] = {
        "release_id": release.release_id,
        "release_manifest_sha256": release.manifest_sha256,
        "dataset": name,
        "requested_filing": identity.model_dump(mode="json"),
        "read_semantics": "reported_annual_segment_rows_not_complete_or_current_exposure",
        "facts": [],
    }
    manifest = release.dataset_manifests.get(name)
    if manifest is None:
        return {**result, "unavailable_reason": "dataset_not_published"}
    dataset = accepted_dataset(release, EDINET_SEGMENT_FACTS)
    result.update(
        dataset_manifest_sha256=release.dataset_manifest_sha256[name],
        dataset_data_as_of=manifest.data_as_of.isoformat(),
        coverage_status=manifest.coverage_status,
    )
    submitted = date.fromisoformat(identity.disclosed_on)
    month = (submitted.year, submitted.month)
    parts = tuple(
        part
        for part in manifest.partitions
        if partition_period(part, dataset.partition_by) == month
    )
    if not parts:
        return {**result, "unavailable_reason": "submission_month_not_published"}
    paths = materialize_partitions(cache, dataset=dataset, partitions=parts)
    if not paths:
        return {**result, "unavailable_reason": "document_not_in_published_facts"}
    columns = tuple(column.name for column in dataset.columns)
    try:
        with lake_session() as session:
            rows = session.connection.execute(
                "SELECT * FROM read_parquet($files, union_by_name=false, hive_partitioning=false) "
                "WHERE source_doc_id=$doc ORDER BY source_context, source_element",
                {"files": [str(path) for path in paths], "doc": identity.source_doc_id},
            ).fetchall()
    except duckdb.Error as exc:
        raise LakeReadError(f"EDINET segment facts could not be read: {exc}") from None
    facts: list[JsonValue] = []
    for row in rows:
        fact = SegmentFact.model_validate(dict(zip(columns, row, strict=True)))
        if fact.model_dump(include=set(FactIdentity.model_fields)) != identity.model_dump():
            raise LakeReadError("EDINET segment facts differ from the requested filing")
        facts.append(fact.model_dump(mode="json"))
    if not facts:
        return {**result, "unavailable_reason": "document_not_in_published_facts"}
    result["facts"] = facts
    return result
