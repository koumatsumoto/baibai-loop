"""Analysis boundary rejection and real SQLite transaction isolation/failure."""

import sqlite3
from contextlib import closing
from datetime import timedelta

import pytest
from tests.helpers.external_assessment_observations import RECEIVED, rating, valuation

import baibai_engine.machine_analysis.observations.external_assessments.reader as reader
from baibai_engine.cli import external_assessment
from baibai_engine.machine_analysis.models.external_assessment.analysis import analyze
from baibai_engine.machine_analysis.observations.external_assessments.contract import (
    ANALYST_RATING_TABLE,
    MODEL_VALUATION_TABLE,
)
from baibai_engine.machine_analysis.observations.external_assessments.history import (
    ModelValuationHistory,
    ObservationHistory,
)
from baibai_engine.machine_analysis.observations.external_assessments.models import (
    QuantsScoreObservation,
)
from baibai_engine.machine_analysis.observations.external_assessments.store import save_observations
from baibai_engine.storage.sqlite.source_cache.schema import open_connection


def test_analysis_rejects_cutoff_later_than_evaluation():
    history = ObservationHistory(ticker="1234", cutoff=RECEIVED + timedelta(seconds=1))
    with pytest.raises(ValueError, match="cutoff cannot be later than evaluation"):
        analyze(history, evaluated_at=RECEIVED)


def test_analysis_rejects_another_ticker_in_active_input_series():
    history = ObservationHistory(
        ticker="1234",
        cutoff=RECEIVED,
        model_valuations=(ModelValuationHistory(latest=valuation(ticker="9999")),),
    )
    with pytest.raises(ValueError, match="outside ticker/cutoff"):
        analyze(history, evaluated_at=RECEIVED)


@pytest.mark.parametrize("previous_offset", [1, 2])
def test_previous_must_be_strictly_earlier_than_latest(previous_offset):
    latest_at = RECEIVED + timedelta(hours=1)
    previous_at = RECEIVED + timedelta(hours=previous_offset)
    cutoff = RECEIVED + timedelta(hours=2)
    history = ObservationHistory(
        ticker="1234",
        cutoff=cutoff,
        model_valuations=(
            ModelValuationHistory(latest=valuation(latest_at), previous=valuation(previous_at)),
        ),
    )
    with pytest.raises(ValueError, match="previous observation must precede latest"):
        analyze(history, evaluated_at=cutoff)


def test_comparable_decreases_keep_signed_delta_and_both_input_references():
    later = RECEIVED + timedelta(hours=1)
    history = ObservationHistory(
        ticker="1234",
        cutoff=later,
        model_valuations=(
            ModelValuationHistory(
                previous=valuation(),
                latest=valuation(later, consensus_target=1100),
            ),
        ),
    )
    result = analyze(history, evaluated_at=later)
    assert result.model_valuations[0].inputs == history.model_valuations[0]
    assert result.analyst_ratings == ()
    assert result.model_valuations[0].comparisons[0].state == "decreased"
    assert result.model_valuations[0].comparisons[0].comparable
    assert result.model_valuations[0].comparisons[0].delta == -100


def test_both_datasets_read_one_snapshot_despite_an_interleaved_wal_commit(tmp_path, monkeypatch):
    db = tmp_path / "market.sqlite"
    first_valuation = valuation()
    first_score = QuantsScoreObservation(
        ticker="1234",
        fetched_at_utc=RECEIVED,
        score_as_of_date="2026-10-09",
        source_url="https://example.invalid/score",
        parser_version="test",
        growth_score=1,
    )
    later = RECEIVED + timedelta(hours=1)
    next_valuation = valuation(later, consensus_target=1300)
    next_score = first_score.model_copy(update={"fetched_at_utc": later, "growth_score": 2})
    save_observations(db, [first_valuation, first_score])
    connection = open_connection(db)
    try:
        assert connection.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
    finally:
        connection.close()
    latest_rows = reader._latest_rows
    writes = []

    def read_then_commit(conn, table, columns, ticker, cutoff, **kwargs):
        rows = latest_rows(conn, table, columns, ticker, cutoff, **kwargs)
        if table == MODEL_VALUATION_TABLE and not writes:
            # Commit a complete new pair between the two reads, without threads.
            writes.append(save_observations(db, [next_valuation, next_score]))
        return rows

    monkeypatch.setattr(reader, "_latest_rows", read_then_commit)
    snapshot = reader.read_observations(db, "1234", later)
    assert writes == [2]
    assert snapshot.model_valuations[0].latest == first_valuation
    assert snapshot.quants_scores[0].latest == first_score
    assert snapshot.model_valuations[0].previous is None
    assert snapshot.quants_scores[0].previous is None
    # The committed rows are visible when a new read snapshot starts.
    next_snapshot = reader.read_observations(db, "1234", later)
    assert next_snapshot.model_valuations[0].latest == next_valuation
    assert next_snapshot.quants_scores[0].latest == next_score


def test_storage_abort_rolls_back_prior_inserts_in_every_dataset(tmp_path):
    db = tmp_path / "market.sqlite"
    first_valuation, first_rating = valuation(), rating()
    save_observations(db, [first_valuation, first_rating])
    connection = open_connection(db)
    try:
        connection.execute(
            f"CREATE TRIGGER synthetic_storage_failure BEFORE INSERT ON {ANALYST_RATING_TABLE} "
            "BEGIN SELECT RAISE(ABORT, 'synthetic storage abort'); END"
        )
        connection.commit()
    finally:
        connection.close()
    later = RECEIVED + timedelta(hours=1)
    with pytest.raises(sqlite3.IntegrityError, match="synthetic storage abort"):
        save_observations(db, [valuation(later, consensus_target=1300), rating(later, rating=4)])
    history = reader.read_observations(db, "1234", later)
    assert history.model_valuations[0].latest == first_valuation
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute(f"SELECT rating FROM {ANALYST_RATING_TABLE}").fetchall() == [
            (first_rating.rating,)
        ]
    assert history.model_valuations[0].previous is None


def test_single_cli_and_multiple_company_reads_do_not_scan_unrelated_history(
    tmp_path, capsys, monkeypatch
):
    db = tmp_path / "market.sqlite"
    later = RECEIVED + timedelta(hours=1)
    save_observations(db, [valuation(), valuation(later, consensus_target=1300)])
    connect = reader.connect_read_only
    work = 0

    def measured_connect(path):
        connection = connect(path)

        def count():
            nonlocal work
            work += 1
            return 0

        connection.set_progress_handler(count, 100)
        return connection

    monkeypatch.setattr(reader, "connect_read_only", measured_connect)
    command = ["show", "--db", str(db), "--ticker", "1234", "--cutoff", later.isoformat()]
    assert external_assessment.main(command) == 0
    baseline = capsys.readouterr()
    cli_work, work = work, 0
    pair = ("1234", "4999")
    selected = reader.read_observation_population(db, tickers=pair, cutoff=later)
    pair_work, work = work, 0
    with closing(open_connection(db)) as connection, connection:
        # Use the same owner schema and many unrelated companies, without changing the
        # target's history. Count SQLite operations instead of asserting wall time.
        connection.execute(
            f"""
            WITH RECURSIVE companies(n) AS (
                VALUES(5000) UNION ALL SELECT n+1 FROM companies WHERE n<6999
            )
            INSERT INTO {MODEL_VALUATION_TABLE}
              (ticker, fetched_at_utc, snapshot_date, distributor, source_url,
               parser_version, contract_version)
            SELECT CAST(n AS TEXT), fetched_at_utc, snapshot_date, distributor, source_url,
                   parser_version, contract_version
            FROM companies JOIN {MODEL_VALUATION_TABLE} selected ON selected.ticker='1234'
            """
        )
    assert external_assessment.main(command) == 0
    assert capsys.readouterr() == baseline
    assert work <= cli_work + 5
    work = 0
    assert reader.read_observation_population(db, tickers=pair, cutoff=later) == selected
    assert work <= pair_work + 5
