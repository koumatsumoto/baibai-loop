"""公表時の市場価格を選定の集計と調査用索引へ渡し、未記録の集計は補わない。"""

import gzip
import sqlite3
from contextlib import closing
from dataclasses import replace

import pytest
from pydantic import TypeAdapter
from tests.engine.machine_analysis.screening.test_financial_input_review import case
from tests.helpers.financial_growth import models
from tests.helpers.model_generation import publish_generation
from tests.helpers.technical_discovery import _metadata

from baibai_engine.machine_analysis.generation.contracts import GenerationSubject, ModelGeneration
from baibai_engine.machine_analysis.screening.contracts import ScreeningSelection
from baibai_engine.machine_analysis.screening.discovery_contract import discovery_publication_id
from baibai_engine.machine_analysis.screening.discovery_index import read_discovery_index
from baibai_engine.machine_analysis.screening.policies.discovery import (
    evaluate_discovery_rows,
    project_discovery_row,
)
from baibai_engine.machine_analysis.screening.selection_query import read_publication
from baibai_engine.machine_analysis.screening.selection_store import ScreeningSelectionStore
from baibai_engine.primitives.json import canonical_json


def price_selection(runs, price_day, *, empty=False):
    # 赤字でも同じ立会日の調整後終値なら有効。財務モデルの価格日は市場価格の代用にならない。
    data = case(expansion=True)
    assert data["company_financials"]["earnings_price"]["profit_ttm_yen"] < 0
    data["market_context"]["price"].update(
        close=110.0 if price_day else None,
        resolved_date=price_day,
        price_basis="price_adjusted_close",
    )
    plan = {} if empty else {"1234": GenerationSubject(scope="stock", model_ids=tuple(data))}
    meta = _metadata().model_copy(update={"subject_plan": plan})
    fixed = ModelGeneration(**dict(meta), models=() if empty else models(data))
    publish_generation(fixed, path=runs)
    rows = (
        {} if empty else {"1234": project_discovery_row("1234", models=fixed.models, metadata=meta)}
    )
    return discovery_publication_id(meta.generation_id), evaluate_discovery_rows(
        meta, tickers=tuple(plan), rows=rows
    )


@pytest.mark.parametrize(
    ("count", "price_day", "valid", "mismatches"),
    [
        (1, "2026-11-13", 1, 0),
        (1, "2026-11-12", 0, 1),
        (1, None, 0, 0),
        (0, None, 0, 0),
    ],
)
def test_price_summary_and_research_index_use_the_same_market_session(
    tmp_path, count, price_day, valid, mismatches
):
    runs = tmp_path / "runs"
    identity, screening = price_selection(runs, price_day, empty=not count)
    store = ScreeningSelectionStore(runs)
    assert store.publish(identity, screening)
    publication = read_publication(path=runs, selection_id=identity, market="JP")
    assert publication is not None
    assert publication.selection == screening
    assert not store.publish(identity, screening)
    with pytest.raises(ValueError, match="identity has different content"):
        store.publish(identity, replace(screening, price_inputs=None))
    index = read_discovery_index(path=runs, selection_id=identity)
    assert index.status == "indexed"
    assert index.rows == screening.result.rows
    assert publication.selection.price_inputs == {
        "basis": "saved_market_adjusted_close_not_an_order_quote",
        "universe_count": count,
        "valid_count": valid,
        "invalid_count": count - valid,
        "date_mismatch_count": mismatches,
        "price_dates": {price_day or "missing": 1} if count else {},
        "expected_price_dates": {"2026-11-13": 1} if count else {},
    }
    assert not (tmp_path / "app").exists()


def test_published_price_summary_absence_is_not_reconstructed(tmp_path):
    runs = tmp_path / "runs"
    identity, selection = price_selection(runs, "2026-11-13")
    screening = replace(selection, price_inputs=None)
    store = ScreeningSelectionStore(runs)
    store.publish(identity, screening)
    publication = read_publication(path=runs, selection_id=identity, market="JP")
    assert publication is not None
    saved = publication.selection
    assert saved.price_inputs is None
    with closing(sqlite3.connect(runs)) as connection:
        before = connection.execute("SELECT * FROM screening_selection").fetchall()
    raw = gzip.decompress(before[0][3])
    assert b'"price_inputs"' not in raw
    assert (
        canonical_json(TypeAdapter(ScreeningSelection).dump_python(saved, mode="json")).encode()
        == raw
    )
    assert not store.publish(identity, saved)
    with pytest.raises(ValueError, match="identity has different content"):
        store.publish(identity, replace(saved, price_inputs={"universe_count": 0}))
    with closing(sqlite3.connect(runs)) as connection:
        assert connection.execute("SELECT * FROM screening_selection").fetchall() == before
