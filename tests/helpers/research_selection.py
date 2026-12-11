"""合成Research依頼・固定入力。実保有やprovider rawを含めない。"""

import sqlite3
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path

from baibai_engine.investment_judgment.workflow.selection import SelectedTarget
from baibai_engine.machine_analysis.screening.selection_store import ScreeningSelectionStore
from baibai_engine.primitives.time import JST
from tests.helpers.model_generation import generation, indexed_fixture_selection, publish_generation


def selected_target(ticker="1234", purpose="new"):
    return SelectedTarget(
        ticker=ticker,
        purpose=purpose,
        rationale="合成例：根拠を比較した",
        research_question="正常利益を確認できるか",
        key_risk="一時利益の誤認",
    )


def seed_research_index(
    runs: Path, now: datetime, *, tickers: tuple[str, ...] = ()
) -> tuple[str, str]:
    """リサーチ照会用の現行索引を保存する。App DB・旧提案・Operationを使わない。"""
    fixed = generation().model_copy(
        update={"as_of": now.astimezone(JST).date(), "evaluation_time": now - timedelta(minutes=1)}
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
