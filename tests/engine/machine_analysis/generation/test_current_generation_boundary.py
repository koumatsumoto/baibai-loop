"""The V53 runtime consumes current classification or truthfully reports its absence."""

from __future__ import annotations

from contextlib import closing
from dataclasses import replace
from datetime import date, datetime, timedelta

import pytest
from tests.helpers.financial_native import fixed_empty_financial_input
from tests.helpers.model_generation import materialize_generation
from tests.helpers.screening_sqlite import insert_daily_bars_from_closes

from baibai_engine.machine_analysis.generation.inputs import (
    PinnedGenerationMaster,
    read_and_generate_models,
)
from baibai_engine.machine_analysis.generation.runners.market_snapshot import (
    build_market_snapshot,
    prepare_market_context_from_bars,
)
from baibai_engine.machine_analysis.models.company_financials.metrics.models import (
    DEFAULT_TTM_RULES,
)
from baibai_engine.machine_analysis.models.company_growth.models import InputRelease
from baibai_engine.machine_analysis.observations.prices.adjusted_prices import read_price_bars
from baibai_engine.machine_analysis.observations.stocks.current_reader import read_current_jp_master
from baibai_engine.machine_analysis.observations.stocks.listing_master import (
    JapanListingAttributes,
    ListingMasterRow,
    ListingSlice,
)
from baibai_engine.machine_analysis.observations.stocks.listing_master_file import (
    CurrentListingMarket,
)
from baibai_engine.machine_analysis.screening.policies.discovery import project_discovery_row
from baibai_engine.primitives.time import JST
from baibai_engine.storage.snapshots.writer import sealed_sqlite_snapshot
from baibai_engine.storage.sqlite.source_cache.schema import open_connection

_FRI = date(2026, 10, 23)
_SUN = _FRI + timedelta(days=2)
_FRI_CLOSE = datetime(2026, 10, 23, 18, tzinfo=JST)


def _market(path, *, lagging=False):
    close_day = _FRI - timedelta(days=lagging)
    for ticker in ("1321", "1234"):
        insert_daily_bars_from_closes(path, ticker, [100.0] * 65 + [150.0], end_date=close_day)
    with closing(open_connection(path)) as db, db:
        db.executemany(
            "INSERT OR REPLACE INTO jquants_market_calendar VALUES (?, ?)",
            [(str(_FRI), "1"), (str(_FRI + timedelta(days=1)), "0"), (str(_SUN), "3")],
        )
        assert (
            db.execute(
                "SELECT 1 FROM sqlite_schema WHERE name='jquants_master_snapshots'"
            ).fetchone()
            is None
        )
    return path


def _section(*, session=_FRI, received_at=_FRI_CLOSE):
    return CurrentListingMarket(
        ListingSlice(
            "JP",
            session,
            (
                ListingMasterRow(
                    ("XTKS", "12340"),
                    "合成企業",
                    "common_stock",
                    "listed",
                    japan=JapanListingAttributes("011", "プライム", "機械"),
                ),
            ),
        ),
        "jquants",
        received_at,
        1,
    )


def test_explicit_subjects_keep_current_quotes_when_classification_is_unavailable(tmp_path, caplog):
    market = _market(tmp_path / "market.sqlite")
    financial = fixed_empty_financial_input(tmp_path / "financial", _FRI)
    with sealed_sqlite_snapshot(sqlite_path=market, mirror_root=tmp_path / "mirror") as seal:
        arguments = dict(
            as_of=_FRI,
            evaluation_time=_FRI_CLOSE,
            market_snapshot=seal,
            generation_id="current-fixture",
            market_release=InputRelease(release_id="same", manifest_sha256="a" * 64),
            economic_input=None,
            financial_input=financial,
            ttm_rules=DEFAULT_TTM_RULES,
            tickers=("1234",),
        )
        older = _FRI - timedelta(days=1)
        late = _FRI_CLOSE + timedelta(microseconds=1)
        for invalid in (
            None,
            PinnedGenerationMaster(_section(session=_FRI + timedelta(days=1)), "fixture:future"),
            PinnedGenerationMaster(_section(received_at=late), "fixture:late"),
            PinnedGenerationMaster(_section(session=older, received_at=late), "fixture:late-old"),
        ):
            result = materialize_generation(
                read_and_generate_models(**arguments, current_master=invalid)
            )
            assert "master" not in result.inputs
            evidence = result.result("market_context", "1234").payload
            assert evidence["master"] is None
            assert evidence["price"]["resolved_date"] == _FRI.isoformat()
            assert evidence["price"]["close"] == 150.0
        for section in (
            _section(),
            _section(session=older, received_at=_FRI_CLOSE - timedelta(days=1)),
        ):
            caplog.clear()
            pinned = PinnedGenerationMaster(section, "market/current#JP")
            result = materialize_generation(
                read_and_generate_models(**arguments, current_master=pinned)
            )
            assert result.inputs["master"] == pinned.input_identity()
            assert result.as_of == _FRI
            classification = result.result("market_context", "1234").payload["master"]
            assert classification["sector_33"] == "機械"
            assert classification["snapshot_date"] == section.slice.session.isoformat()
            assert ("older JP listing master used" in caplog.text) == (
                section.slice.session == older
            )


@pytest.mark.parametrize("lagging", [False, True])
def test_raw_and_prepared_market_context_use_current_list_with_observed_price_day(
    tmp_path, lagging
):
    market = _market(tmp_path / "market.sqlite", lagging=lagging)
    arguments = dict(
        sqlite_path=market,
        asof_date=_SUN,
        history_weeks=2,
        min_breadth_sample=1,
    )
    without = build_market_snapshot(**arguments)
    assert without["master_snapshot_date"] is None
    assert without["sectors"] == []
    assert without["points"][-1]["benchmark_return_20d"] == 0.5
    assert without["points"][-1]["breadth_pct_above_ma20"] is None

    now = _FRI_CLOSE + timedelta(days=2)

    def classification(_connection, day):
        return read_current_jp_master(_section(), as_of=day, evaluation_time=now)

    with closing(open_connection(market)) as db:
        current = classification(db, _SUN)
    prepared = prepare_market_context_from_bars(
        sqlite_path=market,
        asof_date=_SUN,
        master=current,
        bars_by_ticker=read_price_bars(market, start=date.min, end=_SUN).items(),
        subjects=("1234",),
        history_weeks=2,
    )
    raw = build_market_snapshot(**arguments, read_current_master=classification)
    assert raw == build_market_snapshot(**arguments, prepared=prepared)
    assert raw["master_snapshot_date"] == str(_FRI)
    assert raw["points"][0]["breadth_sample_size"] == 0
    assert raw["points"][-1]["benchmark_return_20d"] == 0.5
    assert raw["points"][-1]["breadth_pct_above_ma20"] == 1.0
    (sector,) = raw["sectors"]
    assert sector["observation_date"] == str(_FRI - timedelta(days=lagging))
    assert sector["pct_above_ma20"] == 1.0


def test_model_uses_listing_received_after_market_seal_but_before_evaluation(tmp_path):
    market = _market(tmp_path / "market.sqlite")
    financial = fixed_empty_financial_input(tmp_path / "financial", _FRI)
    with sealed_sqlite_snapshot(sqlite_path=market, mirror_root=tmp_path / "mirror") as seal:
        pinned = PinnedGenerationMaster(_section(), "market/current#JP")
        stream = read_and_generate_models(
            as_of=_FRI,
            evaluation_time=_FRI_CLOSE,
            market_snapshot=replace(seal, sealed_at=_FRI_CLOSE - timedelta(minutes=5)),
            generation_id="current-listing-after-prices",
            market_release=InputRelease(release_id="same", manifest_sha256="a" * 64),
            economic_input=None,
            financial_input=financial,
            ttm_rules=DEFAULT_TTM_RULES,
            current_master=pinned,
            tickers=("1234",),
        )
        saved = materialize_generation(stream)
    result = saved.result("market_context", "1234").payload
    assert saved.inputs["master"] == pinned.input_identity()
    assert result["master"]["name"] == "合成企業"
    assert result["price"]["resolved_date"] == str(_FRI)
    assert result["price"]["close"] == 150.0


@pytest.mark.parametrize(
    ("seal_minutes", "evaluation_minutes", "monday_quote", "friday_expected"),
    [
        (240, 240, False, True),  # ordinary Monday pre-open
        (929, 931, True, True),  # early seal: even a saved later row cannot enter
        (931, 929, True, True),  # early evaluation: the same cutoff applies
        (930, 930, False, False),  # after the close a missing Monday stays missing
        (930, 930, True, False),
    ],
)
def test_discovery_uses_only_completed_tokyo_closes(
    tmp_path, seal_minutes, evaluation_minutes, monday_quote, friday_expected
):
    monday = _SUN + timedelta(days=1)
    midnight = datetime(monday.year, monday.month, monday.day, tzinfo=JST)
    market = _market(tmp_path / "market.sqlite")
    if monday_quote:
        insert_daily_bars_from_closes(market, "1234", [90.0], end_date=monday)
    with closing(open_connection(market)) as db, db:
        db.execute("INSERT INTO jquants_market_calendar VALUES (?, '1')", (str(monday),))
        db.execute(
            "UPDATE jquants_daily_bars SET open=close, high=close, low=close, "
            "volume=10, turnover_value=10*close, market_cap_million_yen=1000, "
            "adjustment_factor=CASE WHEN traded_at=? THEN 0.5 ELSE 1 END",
            (str(monday),),
        )
    expected = _FRI if friday_expected else monday
    financial = fixed_empty_financial_input(tmp_path / "financial", monday)
    with sealed_sqlite_snapshot(sqlite_path=market, mirror_root=tmp_path / "mirror") as seal:
        result = materialize_generation(
            read_and_generate_models(
                as_of=monday,
                evaluation_time=midnight + timedelta(minutes=evaluation_minutes),
                market_snapshot=replace(seal, sealed_at=midnight + timedelta(minutes=seal_minutes)),
                generation_id="jp-session-cutoff",
                market_release=InputRelease(release_id="fixed", manifest_sha256="a" * 64),
                economic_input=None,
                financial_input=financial,
                current_master=PinnedGenerationMaster(_section(), "market/current#JP"),
                ttm_rules=DEFAULT_TTM_RULES,
            )
        )
    models = tuple(model for model in result.models if model.subject == "1234")
    row = project_discovery_row("1234", models=models, metadata=result)
    assert result.as_of == monday
    assert row["expected_price_date"] == str(expected)
    assert row["price_ready"] == (friday_expected or monday_quote)
    assert (row["price_date"], row["price"]) == (
        (str(monday), 90.0) if monday_quote and not friday_expected else (str(_FRI), 150.0)
    )
    finance = result.result("company_financials", "1234").payload
    assert finance["as_of"] == str(monday)
    assert finance["expected_price_date"] == str(expected)
    provider = finance["provider_capital_observation"]
    if row["price_ready"]:
        assert (provider["price_date"], provider["close_yen"]) == (str(expected), row["price"])
    else:
        assert provider is None
