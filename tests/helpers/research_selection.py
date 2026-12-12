"""合成Research依頼・固定入力。実保有やprovider rawを含めない。"""

import sqlite3
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path

from baibai_engine.machine_analysis.generation.contracts import GeneratedModel
from baibai_engine.machine_analysis.screening.selection_store import ScreeningSelectionStore
from baibai_engine.primitives.time import JST
from tests.helpers.model_generation import generation, indexed_fixture_selection, publish_generation


def seed_research_index(
    runs: Path,
    now: datetime,
    *,
    tickers: tuple[str, ...] = (),
    models: tuple[GeneratedModel, ...] | None = None,
) -> tuple[str, str]:
    """探索照会の索引はモデルの保存先に置き、App DBを必要としない。"""
    base = generation()
    fixed = base.model_copy(
        update={
            "as_of": now.astimezone(JST).date(),
            "evaluation_time": now - timedelta(minutes=1),
            "models": base.models if models is None else models,
        }
    )
    publish_generation(fixed, path=runs)
    identity, selection = indexed_fixture_selection(fixed, tickers)
    ScreeningSelectionStore(runs).publish(identity, selection)
    with closing(sqlite3.connect(runs)) as conn, conn:
        conn.execute(
            "UPDATE screening_selection SET published_at=? WHERE selection_id=?",
            (now.isoformat(), identity),
        )
    return fixed.generation_id, identity
