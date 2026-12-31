"""One current generation reader: bounded histories, held seal and transactional results."""

import sqlite3
from collections.abc import Iterator
from contextlib import closing
from dataclasses import replace
from datetime import UTC, date, datetime
from pathlib import Path

import pytest
from tests.helpers.financial_native import fixed_empty_financial_input
from tests.helpers.lake_release import market_store
from tests.helpers.master_calendar_native import pinned_jp_listing, seed_listing_session
from tests.helpers.model_generation import materialize_generation

from baibai_engine.machine_analysis.generation import assembly, inputs
from baibai_engine.machine_analysis.generation.contracts import GeneratedModel
from baibai_engine.machine_analysis.generation.store import ModelGenerationStore
from baibai_engine.machine_analysis.models.company_financials.metrics.models import (
    DEFAULT_TTM_RULES,
)
from baibai_engine.machine_analysis.models.company_growth.models import InputRelease
from baibai_engine.machine_analysis.observations.jquants_decode import JQuantsProviderError
from baibai_engine.machine_analysis.observations.prices import adjusted_prices
from baibai_engine.machine_analysis.observations.prices.price_basis import (
    cumulative_share_unit_factor_after,
)
from baibai_engine.machine_analysis.observations.prices.price_reader import (
    _adjustment_events_from_rows,
)
from baibai_engine.storage.snapshots.writer import SealedSQLiteSnapshot, sealed_sqlite_snapshot

_DAY = date(2026, 4, 14)
_AT = datetime(2026, 4, 15, tzinfo=UTC)
_SUBJECTS = tuple(f"{ticker:04}" for ticker in range(2000, 2065))


def _market(tmp_path: Path, subjects: tuple[str, ...]) -> Path:
    path = market_store(
        tmp_path / "market.sqlite",
        daily_bars=tuple((t, str(_DAY), 100.0, 1020.0) for t in (*subjects, "1321")),
        short_sale_reports=(),
    )
    seed_listing_session(path, _DAY)
    return path


def _generation(
    tmp_path: Path, seal: SealedSQLiteSnapshot, subjects: tuple[str, ...], *, tickers=None
):
    return inputs.read_and_generate_models(
        generation_id="bounded-price-proof",
        market_snapshot=seal,
        market_release=InputRelease(release_id="fixed", manifest_sha256="a" * 64),
        economic_input=None,
        financial_input=fixed_empty_financial_input(tmp_path / "finance", _DAY),
        current_master=pinned_jp_listing(as_of=_DAY, tickers=subjects),
        tickers=tickers,
        as_of=_DAY,
        evaluation_time=_AT,
        ttm_rules=DEFAULT_TTM_RULES,
    )


def test_batch_reader_delivers_ordered_full_series_and_no_open_connection(tmp_path, mocker):
    market = _market(tmp_path, _SUBJECTS)
    owner = mocker.spy(adjusted_prices, "_read_price_history")
    batches = tuple(
        adjusted_prices.iter_price_bar_batches(
            market,
            start=date.min,
            end=_DAY,
            tickers=("9999", *_SUBJECTS[::-1], _SUBJECTS[0]),
        )
    )
    assert tuple(len(batch.tickers) for batch in batches) == (64, 2)
    assert tuple(ticker for batch in batches for ticker in batch.tickers) == (*_SUBJECTS, "9999")
    assert tuple(ticker for batch in batches for ticker in batch.bars) == _SUBJECTS
    assert all(not batch.adjustment_events for batch in batches)
    assert all(
        call.kwargs["start"] == date.min and call.kwargs["end"] == _DAY
        for call in owner.call_args_list
    )
    for call in owner.call_args_list:
        with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
            call.args[0].execute("SELECT 1")


def test_full_batch_reuses_raw_rows_for_all_independent_actions(tmp_path, monkeypatch):
    market = _market(tmp_path, ("2000", "2001"))
    subjects = ("2000", "2001", "9999")
    with closing(sqlite3.connect(market)) as connection, connection:
        connection.executemany(
            "INSERT INTO jquants_daily_bars(ticker,traded_at,close,adjustment_factor,ex_right_type) "
            "VALUES (?,?,?,?,?)",
            [
                ("2000", "2015-01-01", None, 0.5, None),
                ("2000", "2016-02-01", None, None, "1"),
                ("2000", "2025-02-01", None, 1.0, "1"),
                ("2000", "2025-02-02", None, None, None),
                ("2001", "2024-01-01", 90.0, 0.5, "1"),
                ("2000", "2026-04-15", None, 0.5, "1"),
                ("8888", "2025-01-01", None, 0.5, "1"),
                ("2001", "0000-01-01", 5.0, 1.0, None),
            ],
        )
        expected_actions = _adjustment_events_from_rows(
            connection.execute(
                "SELECT ticker,traded_at,adjustment_factor,ex_right_type FROM jquants_daily_bars "
                "WHERE traded_at<=? AND (adjustment_factor!=1.0 OR ex_right_type IS NOT NULL) "
                "AND ticker IN (?,?,?) ORDER BY ticker,traded_at",
                (_DAY.isoformat(), *subjects),
            )
        )
        expected_bars = adjusted_prices.read_adjusted_bars(
            connection, tickers=subjects, start=date.min, end=_DAY
        )
    statements: list[str] = []
    original = adjusted_prices.connect_read_only

    def trace(path):
        conn = original(path)
        conn.set_trace_callback(statements.append)
        return conn

    monkeypatch.setattr(adjusted_prices, "connect_read_only", trace)
    (batch,) = adjusted_prices.iter_price_bar_batches(
        market, tickers=subjects, start=date.min, end=_DAY, include_adjustment_events=True
    )
    assert batch.tickers == subjects
    assert batch.bars == expected_bars
    assert [event for events in batch.adjustment_events.values() for event in events] == (
        expected_actions
    )
    assert len(expected_actions) == 4
    assert batch.adjustment_events["2000"][0].traded_at == date(2015, 1, 1)
    assert batch.adjustment_events["2000"][1].adjustment_factor is None
    assert sum("FROM jquants_daily_bars" in sql for sql in statements) == 1
    with closing(sqlite3.connect(market)) as connection, connection:
        connection.execute(
            "INSERT INTO jquants_daily_bars(ticker,traded_at,adjustment_factor) "
            "VALUES ('2001','0000-01-02',0.5)"
        )
    with pytest.raises(JQuantsProviderError, match="corrupt adjustment factor row"):
        tuple(
            adjusted_prices.iter_price_bar_batches(
                market, tickers=subjects, start=date.min, end=_DAY, include_adjustment_events=True
            )
        )


@pytest.mark.parametrize("factor", [1.0, 0.5], ids=["daily-close", "split"])
def test_unrelated_old_history_does_not_block_current_generation(tmp_path, factor):
    market = _market(tmp_path, ("2000",))

    def run():
        with sealed_sqlite_snapshot(sqlite_path=market, mirror_root=tmp_path / "lake") as seal:
            return materialize_generation(_generation(tmp_path, seal, ("2000",))).models

    expected = run()
    assert {model.subject for model in expected} == {"2000", "market"}
    with closing(sqlite3.connect(market)) as db, db:
        db.execute(
            "INSERT INTO jquants_daily_bars(ticker,traded_at,close,adjustment_factor) "
            "VALUES ('9999','2024-02-30',90.0,?)",
            (factor,),
        )
    assert run() == expected


@pytest.mark.parametrize("ticker", ["2000", "3000", "1321", "1306"])
def test_invalid_price_for_current_peer_selected_company_or_benchmark_is_still_rejected(
    tmp_path, ticker
):
    market = _market(tmp_path, ("2000", "3000"))
    with closing(sqlite3.connect(market)) as db, db:
        db.execute(
            "INSERT INTO jquants_daily_bars(ticker,traded_at,close,adjustment_factor) "
            "VALUES (?,'2024-02-30',90.0,1.0)",
            (ticker,),
        )
    # 2000 belongs to today's peer population; 3000 is an explicit subject outside the listing.
    with (
        sealed_sqlite_snapshot(sqlite_path=market, mirror_root=tmp_path / "lake") as seal,
        pytest.raises(ValueError, match=r"day.*(out of range|must be in range)"),
    ):
        materialize_generation(_generation(tmp_path, seal, ("2000",), tickers=("3000",)))


def test_selected_issuer_keeps_share_adjustments_older_than_shared_price_window(tmp_path, mocker):
    market = _market(tmp_path, ("2000",))
    with closing(sqlite3.connect(market)) as db, db:
        db.execute(
            "INSERT INTO jquants_daily_bars(ticker,traded_at,close,adjustment_factor,ex_right_type) "
            "VALUES ('2000','2016-02-01',NULL,NULL,'1')"
        )
    consumer = mocker.spy(assembly, "generate_financial_and_price_models")
    with sealed_sqlite_snapshot(sqlite_path=market, mirror_root=tmp_path / "lake") as seal:
        generation = materialize_generation(_generation(tmp_path, seal, ("2000",)))
    consumer.assert_called_once()
    events = consumer.call_args.kwargs["adjustment_events"]
    (event,) = events
    assert (event.ticker, event.traded_at, event.ex_right_type, event.adjustment_factor) == (
        "2000",
        date(2016, 2, 1),
        "1",
        None,
    )
    # A filing on the older share basis cannot cross the unknown split. A newer
    # filing and a current raw quote require no conversion across this boundary.
    assert cumulative_share_unit_factor_after(events, date(2016, 1, 31), _DAY) is None
    assert cumulative_share_unit_factor_after(events, date(2016, 2, 2), _DAY) == 1.0
    price = generation.result("market_context", "2000").payload["price"]
    assert (price["resolved_date"], price["close"]) == (_DAY.isoformat(), 100.0)


def test_expired_seal_refuses_runs_publication_without_a_header(tmp_path):
    market = _market(tmp_path, ("2000",))
    runs = tmp_path / "runs.sqlite"
    with sealed_sqlite_snapshot(sqlite_path=market, mirror_root=tmp_path / "lake") as seal:
        generation = _generation(tmp_path, seal, ("2000",))
        assert seal.path.is_file()
    assert not seal.path.exists()
    with pytest.raises(sqlite3.OperationalError, match="unable to open database file"):
        ModelGenerationStore(runs).publish_stream(generation)
    with closing(sqlite3.connect(runs)) as db:
        assert db.execute("SELECT count(*) FROM model_generation").fetchone() == (0,)


def test_later_price_batch_failure_rolls_back_staged_generation(tmp_path, monkeypatch):
    market = _market(tmp_path, _SUBJECTS)
    runs = tmp_path / "runs.sqlite"
    original = inputs.iter_price_bar_batches
    seen: list[str] = []

    def falling(
        path: Path, *, start: date, end: date, tickers=None, include_adjustment_events=False
    ):
        batches = original(
            path,
            start=start,
            end=end,
            tickers=tickers,
            include_adjustment_events=include_adjustment_events,
        )
        if start != date.min:
            yield from batches
        else:
            first = next(batches)
            assert len(first.tickers) == 64
            yield first
            raise ValueError("synthetic later price read failure")

    monkeypatch.setattr(inputs, "iter_price_bar_batches", falling)
    with sealed_sqlite_snapshot(sqlite_path=market, mirror_root=tmp_path / "lake") as seal:
        generation = _generation(tmp_path, seal, _SUBJECTS)

        def observed() -> Iterator[GeneratedModel]:
            for model in generation.models:
                seen.append(model.subject)
                yield model

        with pytest.raises(ValueError, match="synthetic later price read failure"):
            ModelGenerationStore(runs).publish_stream(replace(generation, models=observed()))
    assert set(seen) == set(_SUBJECTS[:64])
    with closing(sqlite3.connect(runs)) as db:
        assert db.execute("SELECT count(*) FROM model_generation").fetchone() == (0,)
        assert db.execute("SELECT count(*) FROM generated_model").fetchone() == (0,)
