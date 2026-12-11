"""価格入力集計は選定時の値を渡し、未記録の原本を補完しない。"""

import gzip
import sqlite3
from contextlib import closing
from dataclasses import replace

import pytest
from pydantic import TypeAdapter
from tests.engine.machine_analysis.screening.test_economic_path_inputs import (
    metadata,
    models,
    payloads,
)
from tests.helpers.model_generation import indexed_fixture_selection, publish_generation

from baibai_engine.machine_analysis.generation.contracts import ModelGeneration
from baibai_engine.machine_analysis.screening.contracts import ScreeningSelection
from baibai_engine.machine_analysis.screening.selection_store import ScreeningSelectionStore
from baibai_engine.primitives.json import canonical_json


@pytest.mark.parametrize("kind", ["missing_price", "nonpositive_business", "empty_universe"])
def test_saved_price_summary_distinguishes_missing_price_nonpositive_business_and_empty_universe(
    tmp_path, kind
):
    data = payloads()
    if kind == "missing_price":
        data["company_financials"]["earnings_price"]["price_date"] = None
    elif kind == "nonpositive_business":
        earnings = data["company_financials"]["earnings_price"]
        earnings.update(earnings_yield=-0.1, profit_ttm_yen=-1000.0)
        earnings["profit_components"][0]["amount_yen"] = -1000.0
        for period in data["company_growth"]["periods"]:
            for observation in period["observations"]:
                observation["metrics"]["operating_margin"]["value"] = -0.1
                observation["metrics"]["operating_profit"]["value"] = -100.0
        for change in data["company_growth"]["changes"]:
            change["difference"] = -10.0
            change["rate"] = -0.1 if change["metric"] == "sales" else None
    tickers = () if kind == "empty_universe" else ("1234",)
    generation = ModelGeneration(**metadata().model_dump(), models=models(data) if tickers else ())
    runs, app = tmp_path / "runs", tmp_path / "app"
    publish_generation(generation, path=runs)
    summary = {
        "universe_count": len(tickers),
        "valid_count": 1 if kind == "nonpositive_business" else 0,
        "invalid_count": 1 if kind == "missing_price" else 0,
        "date_mismatch_count": 0,
        "price_dates": {}
        if not tickers
        else {"missing" if kind == "missing_price" else "2026-01-05": 1},
        "expected_price_dates": {"2026-01-05": 1} if tickers else {},
    }
    identity, selection = indexed_fixture_selection(generation, tickers)
    screening = replace(selection, price_inputs=summary)
    store = ScreeningSelectionStore(runs)
    store.publish(identity, screening)
    with closing(sqlite3.connect(runs)) as connection, connection:
        connection.execute("UPDATE screening_selection SET published_at='2026-01-06T00:00:00Z'")
    assert store.read(identity) == screening
    assert not store.publish(identity, screening)
    with pytest.raises(ValueError, match="identity has different content"):
        store.publish(identity, replace(screening, price_inputs=None))
    assert store.read(identity).price_inputs == summary
    assert not app.exists()


def test_published_price_summary_absence_is_not_reconstructed(tmp_path):
    runs = tmp_path / "runs"
    data = payloads()
    generation = ModelGeneration(**metadata().model_dump(), models=models(data))
    publish_generation(generation, path=runs)
    identity, selection = indexed_fixture_selection(generation, ("1234",))
    screening = replace(selection, price_inputs=None)
    store = ScreeningSelectionStore(runs)
    store.publish(identity, screening)
    saved = store.read(identity)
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
