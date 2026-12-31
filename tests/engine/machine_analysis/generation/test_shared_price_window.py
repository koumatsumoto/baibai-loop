"""Bound market reads and 60-session inputs without changing fixed generation output."""

import sqlite3
from contextlib import closing
from datetime import UTC, date, datetime, timedelta

import pytest
from tests.helpers.financial_native import fixed_empty_financial_input
from tests.helpers.lake_release import market_store
from tests.helpers.master_calendar_native import pinned_jp_listing
from tests.helpers.model_generation import materialize_generation

from baibai_engine.machine_analysis.generation import inputs
from baibai_engine.machine_analysis.models.company_financials.metrics.models import (
    DEFAULT_TTM_RULES,
)
from baibai_engine.machine_analysis.models.company_growth.models import InputRelease
from baibai_engine.machine_analysis.models.market_context.snapshot import (
    SECURITY_LOOKBACK_CALENDAR_DAYS,
)
from baibai_engine.machine_analysis.models.market_context.us_industry import (
    calculate_us_industry_market_observation,
)
from baibai_engine.storage.snapshots.writer import sealed_sqlite_snapshot


@pytest.mark.parametrize("has_nikkei", [True, False], ids=["both-etfs", "no-nikkei"])
def test_shared_price_window_keeps_models_exact_on_same_held_source(
    tmp_path, monkeypatch, has_nikkei
):
    as_of = date(2026, 4, 13)
    evaluated_at = datetime(2026, 4, 14, tzinfo=UTC)
    floor = as_of - timedelta(days=SECURITY_LOOKBACK_CALENDAR_DAYS)
    split_days = (floor - timedelta(days=1), floor + timedelta(days=3))
    issuers = ("2000", "2001", "2002")
    symbols = (*issuers, "1306", "1321") if has_nikkei else (*issuers, "1306")
    days = tuple(floor + timedelta(days=i) for i in range(-40, (as_of - floor).days + 1))
    market = market_store(
        tmp_path / "market.sqlite",
        daily_bars=tuple(
            (
                ticker,
                day.isoformat(),
                (110 + (day - floor).days % 17) * 2.0 ** sum(day < split for split in split_days),
                50,
            )
            for ticker in symbols
            for day in days
            if day.weekday() < 5
            and (ticker != "2002" or day >= as_of - timedelta(days=12))  # new listing
            and (ticker != "1306" or day != as_of - timedelta(days=4))  # an ETF price gap
        ),
        short_sale_reports=(),
    )
    with closing(sqlite3.connect(market)) as db, db:
        db.executemany(
            "INSERT INTO jquants_market_calendar(day,holiday_division) VALUES(?,?)",
            [(day.isoformat(), "1" if day.weekday() < 5 else "0") for day in days],
        )
        db.execute(
            "UPDATE jquants_daily_bars SET open=close,high=close,low=close,"
            "turnover_value=volume*close,adjustment_factor=CASE WHEN traded_at IN (?,?) "
            "THEN 0.5 ELSE 1.0 END",
            tuple(day.isoformat() for day in split_days),
        )

    previous, latest = date(2026, 4, 9), date(2026, 4, 10)
    industry = calculate_us_industry_market_observation(
        previous_session=previous,
        latest_session=latest,
        us_session_close_at=datetime(2026, 4, 10, 20, tzinfo=UTC),
        received_at=datetime(2026, 4, 10, 22, tzinfo=UTC),
        split_sha256="b" * 64,
        closes={"SPY": {previous: 500, latest: 501}, "SOXX": {previous: 200, latest: 210}},
        cutoff_at=evaluated_at,
    )
    assert industry is not None
    finance = fixed_empty_financial_input(tmp_path / "finance", as_of)
    original = inputs.iter_price_bar_batches
    starts = []
    shared_prices = {}

    with sealed_sqlite_snapshot(sqlite_path=market, mirror_root=tmp_path / "lake") as seal:
        # A later live cache write must not affect either pass.
        with closing(sqlite3.connect(market)) as db, db:
            db.execute("DELETE FROM jquants_daily_bars WHERE traded_at=?", (as_of.isoformat(),))
        before = seal.path.read_bytes()

        def read(*, full_prepass):
            def inspect(path, *, start, end, tickers=None, include_adjustment_events=False):
                assert (path, end) == (seal.path, as_of)
                starts.append((start != date.min, start))
                actual_start = date.min if full_prepass else start
                for batch in original(
                    path,
                    start=actual_start,
                    end=end,
                    tickers=tickers,
                    include_adjustment_events=include_adjustment_events,
                ):
                    if start != date.min:
                        shared_prices.update(
                            (bar.traded_at, bar.price) for bar in batch.bars.get("2000", ())
                        )
                    yield batch

            monkeypatch.setattr(inputs, "iter_price_bar_batches", inspect)
            return materialize_generation(
                inputs.read_and_generate_models(
                    generation_id="exact-market-price-window",
                    market_snapshot=seal,
                    market_release=InputRelease(release_id="fixed", manifest_sha256="a" * 64),
                    economic_input=None,
                    financial_input=finance,
                    current_master=pinned_jp_listing(as_of=as_of, tickers=issuers),
                    tickers=issuers,
                    as_of=as_of,
                    evaluation_time=evaluated_at,
                    ttm_rules=DEFAULT_TTM_RULES,
                    us_industry=industry,
                )
            )

        with monkeypatch.context() as baseline_inputs:
            baseline_inputs.setattr(
                inputs,
                "_activity_prices",
                lambda bars, calendar: {b.traded_at: b.price for b in bars},
            )
            baseline = read(full_prepass=True)
        assert split_days[0] in shared_prices
        assert shared_prices[floor] == 110
        starts.clear()
        shared_prices.clear()
        activity_prices = inputs._activity_prices
        window = tuple(day for day in days if day.weekday() < 5)[-61:]
        lengths = []

        def bounded(bars, calendar):
            prices = activity_prices(bars, calendar)
            assert prices == {b.traded_at: b.price for b in bars if b.traded_at in window}
            lengths.append(len(prices))
            return prices

        monkeypatch.setattr(inputs, "_activity_prices", bounded)
        result = read(full_prepass=False)
        assert sorted(lengths) == sorted([61, 61, 9, 60, 61 if has_nikkei else 0])
        assert result.model_dump_json() == baseline.model_dump_json()
        assert starts == [(True, floor), (False, date.min)]
        assert min(shared_prices) == floor
        assert shared_prices[floor] == 110
        assert result.inputs["market_snapshot"].sha256 == seal.ref.sha256
        common = result.result("market_context", "market")
        assert common is not None
        assert common.payload["us_industry"] == industry.to_dict()
        assert seal.path.read_bytes() == before
