"""業種表の価格日・指標別母数を固定入力へ渡し、旧成果へ補完しない。"""

import json
from copy import deepcopy
from datetime import UTC, date, datetime
from hashlib import sha256
from pathlib import Path

import pytest
from tests.helpers.model_generation import publish_generation

from baibai_engine.investment_judgment.workflow.selection import (
    ResearchRequest,
)
from baibai_engine.investment_judgment.workflow.selection_query import (
    load_generated_selection_context,
)
from baibai_engine.machine_analysis.generation.contracts import (
    ModelGeneration,
)
from baibai_engine.machine_analysis.generation.query import read_generation
from baibai_engine.machine_analysis.generation.store import GenerationConflictError
from baibai_engine.primitives.json import canonical_json

ASOF = date(2026, 10, 26)
PRICE_DATE = date(2026, 10, 23)
NOW = datetime(2026, 10, 27, tzinfo=UTC)


def _generation(*, revision):
    # These are saved v52 outputs, not re-generated from a present-day listing.
    fixture = (
        Path(__file__).resolve().parents[3]
        / "fixtures/research/fixed-market-sector-generations.json"
    )
    return ModelGeneration.model_validate(json.loads(fixture.read_bytes())[revision])


@pytest.mark.parametrize("revision", ["v8", "v16", "v17", "v21"])
def test_sector_context_uses_observed_session_without_backfilling_from_publication(
    tmp_path, revision
):
    generation = _generation(revision=revision)
    legacy = revision == "v8"
    market = generation.models[0].payload["market"]
    row = market["sectors"][0]
    assert market["as_of"] == str(ASOF)
    assert market["points"][0]["observation_date"] is None  # Benchmark is missing.
    if legacy:
        assert "observation_date" not in row
    else:
        assert row["observation_date"] == str(PRICE_DATE)
    if revision in ("v17", "v21"):
        assert row["sample_sizes"] == {
            "median_return_20d": 1,
            "median_return_60d": 1,
            "pct_above_ma20": 1,
        }
    else:
        assert "sample_sizes" not in row
    if revision == "v21":
        assert len(market["sectors"]) == 2
        _, partial = market["sectors"]
        assert partial == {
            "sector_33": "海運業",
            "observation_date": str(PRICE_DATE),
            "ticker_count": 0,
            "median_return_20d": None,
            "median_return_60d": None,
            "pct_above_ma20": 1.0,
            "sample_sizes": {
                "median_return_20d": 0,
                "median_return_60d": 0,
                "pct_above_ma20": 1,
            },
        }
    runs = tmp_path / "runs.sqlite"
    publish_generation(generation, path=runs)
    assert read_generation(generation.generation_id, path=runs) == generation
    before = runs.read_bytes()
    assert not publish_generation(generation, path=runs)
    assert runs.read_bytes() == before
    context = load_generated_selection_context(
        request=ResearchRequest(
            text="保存した業種価格日を確認", scope="specified_stocks", requested_tickers=("1234",)
        ),
        generation_id=generation.generation_id,
        screening_selection_id=None,
        research_as_of=ASOF,
        known_at=NOW,
        runs_path=runs,
        db_path=tmp_path / "absent-app",
    )
    assert (
        context["model_inputs"]["shared_subjects"]["market"]["models"]["market_context"]["market"]
        == market
    )
    if legacy:
        # 固定された日付なしの旧入力を、現在のas_of/価格日で再解釈しない。
        assert (
            sha256(canonical_json(generation.model_dump(mode="json")).encode()).hexdigest()
            == "3aa66e9f68f1c041dd25381dd61c266bfc71c9754aab3fc670201b7d790895da"
        )
    changed = deepcopy(generation)
    changed.models[0].payload["market"]["sectors"][0]["observation_date"] = str(ASOF)
    with pytest.raises(GenerationConflictError, match="different model content"):
        publish_generation(changed, path=runs)
    assert runs.read_bytes() == before
    assert not (tmp_path / "absent-app").exists()
