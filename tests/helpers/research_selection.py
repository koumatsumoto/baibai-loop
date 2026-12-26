"""正規のRuns保存・探索を準備する合成入力。実保有やprovider rawを含めない。"""

import sqlite3
from contextlib import closing
from datetime import datetime, timedelta
from hashlib import sha256
from pathlib import Path

from baibai_engine.machine_analysis.generation.contracts import GeneratedModel
from baibai_engine.machine_analysis.screening.selection_store import ScreeningSelectionStore
from baibai_engine.primitives.json import canonical_json
from baibai_engine.primitives.time import JST
from tests.helpers.model_generation import (
    fixture_plan,
    generation,
    indexed_fixture_selection,
    publish_generation,
)


def seed_research_index(
    runs: Path,
    now: datetime,
    *,
    tickers: tuple[str, ...] = (),
    models: tuple[GeneratedModel, ...] | None = None,
) -> tuple[str, str]:
    """探索照会の索引はモデルの保存先に置き、App DBを必要としない。"""
    fixed = generation().model_copy(
        update={"as_of": now.astimezone(JST).date(), "evaluation_time": now - timedelta(minutes=1)}
    )
    if models is not None:
        token = sha256(
            canonical_json(
                {
                    "now": now.isoformat(),
                    "tickers": tickers,
                    "models": [model.model_dump(mode="json") for model in models],
                }
            ).encode()
        ).hexdigest()[:16]
        fixed = fixed.model_copy(update={"generation_id": f"synthetic-{token}", "models": models})
    if models is None:
        fixed = fixed.model_copy(
            update={
                "models": tuple(
                    model
                    for model in fixed.models
                    if model.subject == "market" or model.subject in tickers
                )
            }
        )
    fixed = fixed.model_copy(update={"subject_plan": fixture_plan(fixed.models, stocks=tickers)})
    publish_generation(fixed, path=runs)
    identity, selection = indexed_fixture_selection(fixed, tickers)
    ScreeningSelectionStore(runs).publish(identity, selection)
    with closing(sqlite3.connect(runs)) as conn, conn:
        conn.execute(
            "UPDATE screening_selection SET published_at=? WHERE selection_id=?",
            (now.isoformat(), identity),
        )
    return fixed.generation_id, identity
