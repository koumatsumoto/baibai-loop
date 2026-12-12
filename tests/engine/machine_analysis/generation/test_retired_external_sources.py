"""現在の比較で使わない提供元の値は読み込まず、受領履歴はそのまま保つ。"""

from datetime import timedelta

from tests.helpers.external_assessment_observations import RECEIVED, rating, valuation

from baibai_engine.machine_analysis.generation.runners.external_assessment import (
    generate_external_assessment,
)
from baibai_engine.machine_analysis.observations.external_assessments.history import (
    ModelValuationHistory,
    ObservationHistory,
    QuantsScoreHistory,
)
from baibai_engine.machine_analysis.observations.external_assessments.models import (
    QuantsScoreObservation,
)


def test_new_generation_drops_retired_values_without_altering_inputs_or_survivors():
    cutoff = RECEIVED + timedelta(days=30)
    history = ObservationHistory(
        ticker="1234",
        cutoff=cutoff,
        model_valuations=(ModelValuationHistory(latest=valuation(consensus_target_origin="IFIS")),),
        quants_scores=(
            QuantsScoreHistory(
                latest=QuantsScoreObservation(
                    ticker="1234",
                    fetched_at_utc=RECEIVED,
                    score_as_of_date="2026-10-09",
                    source_url="https://example.invalid/kabumap",
                    parser_version="saved-1",
                    growth_score=0,
                )
            ),
        ),
    )
    before = history.model_dump_json()
    fresh = generate_external_assessment(history, evaluated_at=cutoff)
    assert "tradingview" not in fresh.model_dump(mode="json")
    assert fresh.analyst_ratings == ()
    assert fresh.minkabu.latest is fresh.minkabu.previous is None
    assert fresh.model_valuations[0].inputs == history.model_valuations[0]
    assert fresh.quants_scores[0].inputs == history.quants_scores[0]
    assert {
        (ref.distributor, ref.metric)
        for group in fresh.origin_groups
        for ref in group.references
        if group.origin == "IFIS"
    } == {("monex", "consensus_target")}
    assert history.model_dump_json() == before


def test_current_reads_only_use_active_sources_and_leave_all_observations_intact(
    tmp_path, monkeypatch
):
    import baibai_engine.machine_analysis.observations.external_assessments.reader as reader
    from baibai_engine.machine_analysis.generation.runners.external_assessment import (
        external_assessment,
    )
    from baibai_engine.machine_analysis.observations.external_assessments.contract import (
        ANALYST_FORECAST_TABLE,
        ANALYST_RATING_TABLE,
    )
    from baibai_engine.machine_analysis.observations.external_assessments.store import (
        save_observations,
    )

    path = tmp_path / "saved.sqlite"
    save_observations(path, [valuation(), rating()])
    before = path.read_bytes()
    calls = []
    original = reader._latest_rows

    def record(conn, table, *args, **kwargs):
        calls.append(table)
        return original(conn, table, *args, **kwargs)

    monkeypatch.setattr(reader, "_latest_rows", record)
    current = external_assessment(path, ticker="1234", cutoff=RECEIVED, evaluated_at=RECEIVED)
    assert current.model_valuations[0].inputs.latest == valuation()
    assert current.analyst_ratings == ()
    assert set(calls).isdisjoint({ANALYST_RATING_TABLE, ANALYST_FORECAST_TABLE})
    population = reader.read_observation_population(path, tickers=("1234",), cutoff=RECEIVED)
    assert population["1234"].model_valuations[0].latest == valuation()
    assert reader.read_observations(path, "1234", RECEIVED) == population["1234"]
    assert set(calls).isdisjoint({ANALYST_RATING_TABLE, ANALYST_FORECAST_TABLE})
    assert path.read_bytes() == before
