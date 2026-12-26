"""モデル保存と現行候補政策の接続を調べる有限の合成入力。"""

import gzip
import json
import sqlite3
from collections.abc import Iterable
from contextlib import closing
from datetime import UTC, date, datetime
from pathlib import Path

from baibai_engine.machine_analysis.generation.contracts import (
    GeneratedModel,
    GenerationMetadata,
    GenerationSubject,
    InputSnapshot,
    ModelGeneration,
    ModelGenerationStream,
)
from baibai_engine.machine_analysis.generation.store import ModelGenerationStore
from baibai_engine.machine_analysis.screening.discovery_contract import discovery_publication_id
from baibai_engine.machine_analysis.screening.policies.discovery import evaluate_discovery_rows
from baibai_engine.machine_analysis.screening.selection_store import ScreeningSelectionStore
from baibai_engine.storage.sqlite.machine_analysis import connect_read_only

_FIXTURE_STOCK_MODELS = (
    "company_financials",
    "company_growth",
    "technical_analysis",
    "external_assessment",
    "market_context",
)


def fixture_plan(
    models: Iterable[GeneratedModel] = (), *, stocks: Iterable[str] = (), market: bool = False
) -> dict[str, GenerationSubject]:
    """Create a declared plan for synthetic tests, never for saved historical evidence."""
    memberships = {ticker: list(_FIXTURE_STOCK_MODELS) for ticker in stocks}
    if market:
        memberships["market"] = ["market_context"]
    for model in models:
        shared = model.subject == "market" or model.subject.startswith("sector:")
        expected = memberships.setdefault(
            model.subject, [] if shared else list(_FIXTURE_STOCK_MODELS)
        )
        if model.model_id not in expected:
            expected.append(model.model_id)
    return {
        subject: GenerationSubject(
            scope="market"
            if subject == "market"
            else "sector"
            if subject.startswith("sector:")
            else "stock",
            model_ids=tuple(ids),
        )
        for subject, ids in memberships.items()
    }


def materialize_generation(stream: ModelGenerationStream) -> ModelGeneration:
    """有限testでのみ列を一回消費する。保存・政策・入力再取得は行わない。"""
    return ModelGeneration(**stream.metadata.model_dump(), models=tuple(stream.models))


def publish_generation(generation: ModelGeneration, *, path: Path | None = None) -> bool:
    """有限fixtureの全結果を通常writerへ渡す。runner用の対象列は保存に使わない。"""
    if not isinstance(generation, ModelGeneration):
        raise TypeError("publication requires a complete model generation")
    metadata = GenerationMetadata.model_validate(generation.model_dump(exclude={"models"}))
    stream = ModelGenerationStream(metadata, (), iter(generation.models))
    return ModelGenerationStore(path).publish_stream(stream).created


def indexed_fixture_selection(generation, tickers):
    """現行の候補を投資順位とみなさず、実際の政策で固定の索引を作る。"""
    metadata = GenerationMetadata.model_validate(generation.model_dump(exclude={"models"}))
    return discovery_publication_id(generation.generation_id), evaluate_discovery_rows(
        metadata, tickers=tickers, rows={}
    )


def empty_selection(generation_id, *, tickers=("1234",)):
    fixed = generation().model_copy(
        update={
            "generation_id": generation_id,
            "subject_plan": fixture_plan(stocks=tickers),
            "models": (),
        }
    )
    return indexed_fixture_selection(fixed, tickers)[1]


def saved_selection_wire(path: Path, selection_id: str) -> bytes:
    """Read stored selection bytes independently from its typed production decoder."""
    with closing(connect_read_only(path)) as connection:
        (payload,) = connection.execute(
            "SELECT payload_gzip FROM screening_selection WHERE selection_id=?", (selection_id,)
        ).fetchone()
    return gzip.decompress(payload)


def seed_retired_header(path, generation_id, identity, published_at):
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute(
            "INSERT INTO screening_selection VALUES (?,?,?,?)",
            (identity, generation_id, published_at.isoformat(), b"not a current Selection"),
        )


def generation(*, value=0.100049):
    return ModelGeneration(
        schema_version=2,
        subject_plan=fixture_plan(stocks=("1234",), market=True),
        generation_id="synthetic-generation",
        as_of=date(2026, 10, 23),
        evaluation_time=datetime(2026, 10, 25, tzinfo=UTC),
        inputs={
            "market": InputSnapshot(kind="lake_release", reference="fixed-input", sha256="a" * 64)
        },
        models=(
            GeneratedModel(
                model_id="technical_analysis",
                subject="1234",
                calculation_revision="v1",
                payload={"price_momentum": {"value": None, "reason": "missing_endpoint"}},
            ),
            GeneratedModel(
                model_id="company_financials",
                subject="1234",
                calculation_revision="v1",
                payload={"earnings_price": {"earnings_yield": value}},
            ),
            GeneratedModel(
                model_id="market_context",
                subject="market",
                calculation_revision="v1",
                payload={"series": [{"value": None, "unit": "percent"}]},
            ),
        ),
    )


def publish_machine_generation(
    path: Path,
    *,
    release_id: str,
    release_sha256: str,
    as_of: date = date(2026, 10, 23),
    select: bool = True,
) -> None:
    result = generation().model_copy(
        update={
            "schema_version": 2,
            "generation_id": f"models-{release_id}",
            "as_of": as_of,
            "inputs": {
                "market": InputSnapshot(
                    kind="lake_release", reference=release_id, sha256=release_sha256
                )
            },
            "subject_plan": {
                "1234": GenerationSubject(
                    scope="stock", model_ids=("technical_analysis", "company_financials")
                ),
                "market": GenerationSubject(scope="market", model_ids=("market_context",)),
            },
        }
    )
    publish_generation(result, path=path)
    if select:
        metadata = GenerationMetadata.model_validate(result.model_dump(exclude={"models"}))
        ScreeningSelectionStore(path).publish(
            discovery_publication_id(metadata.generation_id),
            evaluate_discovery_rows(metadata, tickers=("1234",), rows={}),
        )


def seed_previous_selection_method(path: Path, generation_id: str, method: str) -> str:
    """A finite predecessor wire for testing policy transition, never a real migration."""
    old_id = discovery_publication_id(generation_id)
    prior_id = f"selection-{generation_id}-{method}"
    with closing(sqlite3.connect(path)) as connection, connection:
        (payload,) = connection.execute(
            "SELECT payload_gzip FROM screening_selection WHERE selection_id=?", (old_id,)
        ).fetchone()
        body = json.loads(gzip.decompress(payload))
        body["result"]["policy"]["method"] = method
        connection.execute(
            "UPDATE screening_selection SET selection_id=?,payload_gzip=? WHERE selection_id=?",
            (prior_id, gzip.compress(json.dumps(body).encode(), mtime=0), old_id),
        )
    return prior_id
