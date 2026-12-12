"""不正価格を旧日へずらさず、依存する端点・窓だけを欠測にする。"""

from datetime import date, timedelta

import pytest

from baibai_engine.machine_analysis.models.market_context.benchmark import (
    benchmark_trend_from_series,
)
from baibai_engine.machine_analysis.models.market_context.history import (
    price_return,
    trailing_return,
)
from baibai_engine.machine_analysis.models.market_context.security import (
    calculate_security_market_context,
)
from baibai_engine.machine_analysis.models.market_context.snapshot import (
    _Series,
    calculate_market_snapshot,
)
from baibai_engine.machine_analysis.observations.prices.price_models import PriceBar
from baibai_engine.machine_analysis.observations.prices.price_observation import price_calendar

DAY = date(2026, 11, 2)
DAYS = tuple(DAY - timedelta(days=20 - index) for index in range(21))


def test_a_52_week_price_extreme_uses_252_observed_closes_not_252_calendar_days():
    days = [DAY - timedelta(days=2 * n) for n in reversed(range(253))]
    values = [1.0, 50.0, *([100.0] * 250), 120.0]
    result = calculate_security_market_context(
        ticker="1301",
        bars=[PriceBar(day, value, None) for day, value in zip(days, values, strict=True)],
        calendar=price_calendar({}, as_of=DAY),
        master=None,
        benchmark_ticker="1321",
        benchmark_prices={},
        peer_returns=(),
    )["price"]
    assert (result["low_52w"], result["high_52w"], result["bar_count"]) == (50.0, 120.0, 253)
    assert result["high_low_window"] == {"start_date": days[1].isoformat(), "bar_count": 252}
    assert result["resolved_date"] == days[-1].isoformat()
    assert result["return_60d"] == pytest.approx(0.2)
    assert result["realized_vol_20d"] is None


@pytest.mark.parametrize("invalid", [0.0, -100.0, float("nan"), float("inf")])
def test_invalid_endpoint_cannot_become_a_market_return(invalid):
    assert trailing_return([100.0, invalid], 1) is None
    assert trailing_return([invalid, 100.0], 1) is None
    assert trailing_return([100.0, invalid, 110.0], 2) == pytest.approx(0.1)


@pytest.mark.parametrize("invalid", [0.0, -100.0, float("nan"), float("inf")])
def test_individual_market_keeps_invalid_latest_date_and_independent_peer(invalid):
    bars = [PriceBar(day, 100.0 if day != DAY else invalid, 2e8) for day in DAYS]
    # The sector comparison uses the same target dates; it does not seek an older peer.
    from baibai_engine.machine_analysis.observations.stocks.contracts import MasterSnapshot
    from baibai_engine.machine_analysis.observations.stocks.models import SecurityMaster

    master = MasterSnapshot(
        DAY,
        {"1301": SecurityMaster("1301", "synthetic", "Prime", "機械", True)},
    )
    result = calculate_security_market_context(
        ticker="1301",
        bars=bars,
        calendar=price_calendar(dict.fromkeys(DAYS, True), as_of=DAY),
        master=master,
        benchmark_ticker="1321",
        benchmark_prices=dict.fromkeys(DAYS, 100.0),
        peer_returns=[
            value for end in (110.0, invalid) if (value := price_return(100.0, end)) is not None
        ],
    )
    price = result["price"]
    assert price["resolved_date"] == DAY.isoformat()
    assert price["close"] is None
    assert price["return_20d"] is None
    assert price["high_52w"] is None
    assert price["low_52w"] is None
    assert price["realized_vol_20d"] is None
    assert price["avg_turnover_20d_oku"] == 2.0
    relative = result["relative"]
    assert relative["relative_20d"] is None
    assert relative["sector"]["peer_count"] == 1
    assert relative["sector"]["peer_median_return_20d"] == pytest.approx(0.1)
    assert relative["sector"]["relative_return_20d"] is None


def test_invalid_interior_price_does_not_cancel_independent_endpoint_return():
    bars = [PriceBar(day, 0.0 if index == 10 else 100.0, None) for index, day in enumerate(DAYS)]
    result = calculate_security_market_context(
        ticker="1301",
        bars=bars,
        calendar=price_calendar(dict.fromkeys(DAYS, True), as_of=DAY),
        master=None,
        benchmark_ticker="1321",
        benchmark_prices=dict.fromkeys(DAYS, 100.0),
        peer_returns=(),
    )
    assert result["price"]["close"] == 100.0
    assert result["price"]["return_20d"] == 0.0
    assert result["relative"]["relative_20d"] == 0.0
    assert result["price"]["high_52w"] is None
    assert result["price"]["realized_vol_20d"] is None


@pytest.mark.parametrize("invalid", [0.0, -100.0, float("nan"), float("inf")])
def test_invalid_benchmark_retains_its_target_date_without_a_false_trend(invalid):
    series = [(day, 100.0 if day != DAY else invalid) for day in DAYS]
    trend = benchmark_trend_from_series(series, asof_date=DAY, benchmark_ticker="1321")
    assert trend is not None
    assert trend.observation_date == DAY
    assert trend.benchmark_return_20d is None
    assert trend.benchmark_gap_from_high is None
    assert trend.trend_state == "unknown"
    point = calculate_market_snapshot(
        asof_date=DAY,
        history_weeks=1,
        benchmark_ticker="1321",
        min_breadth_sample=1,
        master=None,
        series_by_ticker={"1321": _Series(list(DAYS), [price for _, price in series])},
    )["points"][0]
    assert point["observation_date"] == DAY.isoformat()
    assert point["benchmark_return_20d"] is None
    assert point["benchmark_trend"] == "unknown"


@pytest.mark.parametrize("invalid", [-2e8, float("nan"), float("inf"), float("-inf"), None])
@pytest.mark.parametrize("valid_count", [9, 10])
@pytest.mark.parametrize("valid_turnover", [0.0, 2e8])
def test_turnover_average_counts_only_finite_nonnegative_observations(
    invalid, valid_count, valid_turnover
):
    # The oldest valid bar is outside the 20-bar window and cannot fill a gap.
    turnovers = [2e8] + [valid_turnover] * valid_count + [invalid] * (20 - valid_count)
    bars = [PriceBar(day, 100.0, value) for day, value in zip(DAYS, turnovers, strict=True)]
    result = calculate_security_market_context(
        ticker="1301",
        bars=bars,
        calendar=price_calendar(dict.fromkeys(DAYS, True), as_of=DAY),
        master=None,
        benchmark_ticker="1321",
        benchmark_prices=dict.fromkeys(DAYS, 100.0),
        peer_returns=(),
    )
    price = result["price"]
    assert price["avg_turnover_20d_oku"] == (valid_turnover / 1e8 if valid_count == 10 else None)
    assert price["resolved_date"] == DAY.isoformat()
    assert price["return_20d"] == 0.0
    assert price["bar_count"] == 21
    assert price["turnover_window"] == {
        "start_date": DAYS[1].isoformat(),
        "end_date": DAY.isoformat(),
        "price_bar_count": 20,
        "valid_turnover_count": valid_count,
        "median_yen": valid_turnover if valid_count == 10 else None,
    }


@pytest.mark.parametrize("bar_count", [0, 5, 10, 20])
def test_turnover_window_keeps_sparse_dates_and_outlier_separate_from_median(bar_count):
    # 疎な実在barを共通営業日へ詰めず、一日の急増を通常の規模にしない。
    bars = tuple(
        PriceBar(
            DAY - timedelta(days=3 * (bar_count - index - 1)), 100.0, 1e7 if index == 0 else 1e5
        )
        for index in range(bar_count)
    )
    price = calculate_security_market_context(
        ticker="1301",
        bars=bars,
        calendar=price_calendar(dict.fromkeys(DAYS, True), as_of=DAY),
        master=None,
        benchmark_ticker="1321",
        benchmark_prices={},
        peer_returns=(),
    )["price"]
    if not bars:
        assert price is None
        return
    assert price["turnover_window"] == {
        "start_date": bars[0].traded_at.isoformat(),
        "end_date": DAY.isoformat(),
        "price_bar_count": bar_count,
        "valid_turnover_count": bar_count,
        "median_yen": 1e5 if bar_count >= 10 else None,
    }
    assert price["avg_turnover_20d_oku"] == (
        pytest.approx((1e7 + 1e5 * (bar_count - 1)) / bar_count / 1e8) if bar_count >= 10 else None
    )
