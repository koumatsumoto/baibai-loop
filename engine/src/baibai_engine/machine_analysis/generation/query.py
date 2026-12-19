"""生成結果の読取専用入口。個社の読取で全社を展開しない。"""

from __future__ import annotations

import gzip
import json
import sqlite3
import zlib
from collections.abc import Generator, Iterator, Sequence
from contextlib import closing, contextmanager
from itertools import groupby
from pathlib import Path

from baibai_engine.machine_analysis.generation.contracts import (
    GeneratedModel,
    GenerationMarket,
    GenerationMetadata,
    ModelGeneration,
    ModelInputSlice,
    research_subjects,
    validate_model_scope,
)
from baibai_engine.primitives.json import canonical_json
from baibai_engine.storage.sqlite.machine_analysis import connect_read_only


def read_generation(
    generation_id: str,
    *,
    path: Path | None = None,
    market: GenerationMarket = "JP",
) -> ModelGeneration | None:
    return _read(generation_id, collection=ModelGeneration, path=path, market=market)


def read_model_inputs(
    generation_id: str,
    *,
    subjects: Sequence[str],
    path: Path | None = None,
    market: GenerationMarket = "JP",
) -> ModelInputSlice | None:
    return _read(
        generation_id,
        collection=ModelInputSlice,
        path=path,
        subjects=tuple(sorted(set(subjects))),
        market=market,
    )


def read_research_model_inputs(
    generation_id: str,
    *,
    targets: Sequence[str],
    path: Path | None = None,
    market: GenerationMarket = "JP",
) -> ModelInputSlice | None:
    with closing(connect_read_only(path)) as connection:
        connection.execute("BEGIN")
        return read_research_model_inputs_from_connection(
            connection, generation_id, targets=targets, market=market
        )


def read_research_model_inputs_from_connection(
    connection: sqlite3.Connection,
    generation_id: str,
    *,
    targets: Sequence[str],
    market: GenerationMarket = "JP",
) -> ModelInputSlice | None:
    """Caller owns the read transaction when binding the slice to other Runs facts."""
    metadata = _read_metadata(connection, generation_id, market)
    if metadata is None:
        return None
    return read_research_slice(connection, metadata, targets=targets)


def read_research_slice(
    connection: sqlite3.Connection,
    metadata: GenerationMetadata,
    *,
    targets: Sequence[str],
) -> ModelInputSlice:
    """同じRunsの読取transactionで確定した世代から、対象株と共有文脈だけを読む。"""
    return _read_collection(
        connection,
        metadata,
        collection=ModelInputSlice,
        subjects=research_subjects(metadata, targets),
    )


def read_stock_model_slice(
    connection: sqlite3.Connection,
    metadata: GenerationMetadata,
    *,
    targets: Sequence[str],
    model_ids: Sequence[str],
) -> ModelInputSlice:
    """Read only the named stock models, without attaching unrelated research context."""
    subjects = tuple(sorted(set(targets)))
    for subject in subjects:
        metadata.require_stock_target(subject)
    return _read_collection(
        connection,
        metadata,
        collection=ModelInputSlice,
        subjects=subjects,
        model_ids=model_ids,
    )


@contextmanager
def stream_generation_subjects(
    generation_id: str,
    *,
    subjects: Sequence[str],
    model_ids: Sequence[str] | None = None,
    path: Path | None = None,
    market: GenerationMarket = "JP",
) -> Iterator[tuple[GenerationMetadata, Iterator[tuple[str, tuple[GeneratedModel, ...]]]] | None]:
    """同一断面の対象別モデル列。with内で消費し、未生成の対象は返さない。"""
    with closing(connect_read_only(path)) as connection:
        connection.execute("BEGIN")
        with stream_generation_subjects_from_connection(
            connection, generation_id, subjects=subjects, model_ids=model_ids, market=market
        ) as saved:
            yield saved


@contextmanager
def stream_generation_subjects_from_connection(
    connection: sqlite3.Connection,
    generation_id: str,
    *,
    subjects: Sequence[str],
    model_ids: Sequence[str] | None = None,
    market: GenerationMarket = "JP",
) -> Iterator[tuple[GenerationMetadata, Iterator[tuple[str, tuple[GeneratedModel, ...]]]] | None]:
    """呼出元の読取transactionで他のRuns根拠と揃え、with内で対象列を消費する。"""
    metadata = _read_metadata(connection, generation_id, market)
    if metadata is None:
        yield None
        return
    with closing(
        _subject_models(
            connection,
            generation_id,
            tuple(subjects),
            None if model_ids is None else tuple(model_ids),
            metadata=metadata,
        )
    ) as companies:
        yield metadata, companies


def _subject_models(
    connection: sqlite3.Connection,
    generation_id: str,
    subjects: Sequence[str],
    model_ids: Sequence[str] | None,
    *,
    metadata: GenerationMetadata,
) -> Generator[tuple[str, tuple[GeneratedModel, ...]]]:
    # 一種類なら主キー順がそのまま銘柄順。全社比較でも本文をソートせず一度に読める。
    subject_scope = canonical_json(tuple(subjects))
    if model_ids is not None and len(model_ids) == 1:
        model_id = model_ids[0]
        rows = connection.execute(
            "SELECT subject,calculation_revision,payload_gzip FROM generated_model "
            "WHERE generation_id=? AND model_id=? AND subject IN (SELECT value FROM json_each(?)) "
            "ORDER BY subject",
            (generation_id, model_id, subject_scope),
        )
        for subject, revision, payload in rows:
            model = _decode_model(model_id, subject, revision, payload)
            validate_model_scope(metadata, model)
            yield subject, (model,)
        return
    # 複数種類では並べ替えるのはキーだけ。データの大きな本文を一時表に集めない。
    sql = (
        "SELECT subject,model_id FROM generated_model WHERE generation_id=? "
        "AND subject IN (SELECT value FROM json_each(?))"
    )
    parameters = [generation_id, subject_scope]
    if model_ids is not None:
        sql += " AND model_id IN (SELECT value FROM json_each(?))"
        parameters.append(canonical_json(tuple(model_ids)))
    keys = connection.execute(sql + " ORDER BY subject,model_id", parameters)
    for subject, group in groupby(keys, key=lambda item: item[0]):
        models: list[GeneratedModel] = []
        for _, model_id in group:
            saved = connection.execute(
                "SELECT calculation_revision,payload_gzip FROM generated_model "
                "WHERE generation_id=? AND model_id=? AND subject=?",
                (generation_id, model_id, subject),
            ).fetchone()
            model = _decode_model(model_id, subject, saved[0], saved[1])
            validate_model_scope(metadata, model)
            models.append(model)
        yield subject, tuple(models)


def _read_metadata(
    connection: sqlite3.Connection, generation_id: str, market: GenerationMarket
) -> GenerationMetadata | None:
    header = connection.execute(
        "SELECT header FROM model_generation WHERE generation_id=?", (generation_id,)
    ).fetchone()
    if header is None:
        return None
    metadata = GenerationMetadata.model_validate_json(header[0])
    if metadata.generation_id != generation_id:
        raise ValueError("model generation differs from its saved header")
    return metadata if metadata.market == market else None


def _decode_model(
    model_id: str, subject: str, calculation_revision: str, payload_gzip: bytes
) -> GeneratedModel:
    try:
        payload = gzip.decompress(payload_gzip)
    except (EOFError, zlib.error) as error:
        raise ValueError("saved generated model payload is unreadable") from error
    return GeneratedModel(
        model_id=model_id,
        subject=subject,
        calculation_revision=calculation_revision,
        payload=json.loads(payload),
    )


def _read[Collection: (ModelGeneration, ModelInputSlice)](
    generation_id: str,
    *,
    collection: type[Collection],
    path: Path | None,
    market: GenerationMarket,
    subjects: Sequence[str] | None = None,
) -> Collection | None:
    with closing(connect_read_only(path)) as connection:
        connection.execute("BEGIN")
        metadata = _read_metadata(connection, generation_id, market)
        if metadata is None:
            return None
        return _read_collection(connection, metadata, collection=collection, subjects=subjects)


def _read_collection[Collection: (ModelGeneration, ModelInputSlice)](
    connection: sqlite3.Connection,
    metadata: GenerationMetadata,
    *,
    collection: type[Collection],
    subjects: Sequence[str] | None,
    model_ids: Sequence[str] | None = None,
) -> Collection:
    scope = None if subjects is None else canonical_json(tuple(subjects))
    if model_ids is not None:
        assert scope is not None
        rows = connection.execute(
            "SELECT model_id,subject,calculation_revision,payload_gzip FROM generated_model "
            "WHERE generation_id=? AND model_id IN (SELECT value FROM json_each(?)) "
            "AND subject IN (SELECT value FROM json_each(?)) ORDER BY model_id,subject",
            (metadata.generation_id, canonical_json(tuple(model_ids)), scope),
        )
    elif subjects is not None and len(subjects) <= 32:
        # For a named slice or candidate page, seek the stored model keys before
        # the subjects. Use stored keys even for legacy or out-of-plan rows.
        rows = connection.execute(
            """
            WITH RECURSIVE model_keys(model_id) AS (
                SELECT min(model_id) FROM generated_model WHERE generation_id=?1
                UNION ALL
                SELECT (
                    SELECT min(saved.model_id) FROM generated_model AS saved
                    WHERE saved.generation_id=?1 AND saved.model_id>model_keys.model_id
                )
                FROM model_keys WHERE model_id IS NOT NULL
            )
            SELECT model_id,subject,calculation_revision,payload_gzip FROM generated_model
            WHERE generation_id=?1
                AND model_id IN (SELECT model_id FROM model_keys WHERE model_id IS NOT NULL)
                AND subject IN (SELECT value FROM json_each(?2))
            ORDER BY model_id,subject
            """,
            (metadata.generation_id, scope),
        )
    else:
        # A wide slice is faster as one ordered generation scan.
        rows = connection.execute(
            "SELECT model_id,subject,calculation_revision,payload_gzip FROM generated_model "
            "WHERE generation_id=? AND (? IS NULL OR subject IN "
            "(SELECT value FROM json_each(?))) ORDER BY model_id,subject",
            (metadata.generation_id, scope, scope),
        )
    models = tuple(_decode_model(*row) for row in rows)
    # Keep decoded models and nested metadata typed: dumping a temporary
    # generation would recursively copy every retained owner payload again.
    fields = dict(metadata)
    if subjects is not None:
        fields["subjects"] = tuple(subjects)
        if metadata.subject_plan is not None:
            fields["subject_plan"] = {
                subject: metadata.subject_plan[subject]
                for subject in subjects
                if subject in metadata.subject_plan
            }
    return collection(**fields, models=models)
