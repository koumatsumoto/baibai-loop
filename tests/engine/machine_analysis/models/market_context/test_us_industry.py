"""Adjacent official NY sessions only; observation is not a JP pre-open signal."""

from datetime import UTC, date, datetime, timedelta
from math import log

import pytest

from baibai_engine.machine_analysis.models.market_context.us_industry import (
    calculate_us_industry_market_observation,
    read_saved_us_industry_market_observation,
)

PREVIOUS = date(2025, 11, 26)
LATEST = date(2025, 11, 28)
CLOSE = datetime(2025, 11, 28, 18, tzinfo=UTC)  # NY 13:00 shortened session after a holiday.
RECEIPT = CLOSE + timedelta(minutes=40)
DIGEST = "a" * 64


def _observation(**changes):
    args = {
        "previous_session": PREVIOUS,
        "latest_session": LATEST,
        "us_session_close_at": CLOSE,
        "received_at": RECEIPT,
        "cutoff_at": RECEIPT,
        "split_sha256": DIGEST,
        "closes": {
            "SPY": {PREVIOUS: 100.0, LATEST: 101.0},
            "SOXX": {PREVIOUS: 200.0, LATEST: 204.0},
        },
    }
    return calculate_us_industry_market_observation(**(args | changes))


def test_exact_official_sessions_expose_log_units_and_distinct_receipt() -> None:
    observed = _observation()
    assert observed is not None
    assert observed.to_dict() == {
        "previous_session": PREVIOUS.isoformat(),
        "latest_session": LATEST.isoformat(),
        "us_session_close_at": "2025-11-28T13:00:00-05:00",
        "received_at": RECEIPT.isoformat(),
        "split_sha256": DIGEST,
        "price_source": "alpaca_sip_daily_split",
        "price_basis": "split_adjusted_close_not_total_return",
        "return_basis": "log_close_to_close",
        "spy_log_return_pct": pytest.approx(log(1.01) * 100),
        "soxx_log_return_pct": pytest.approx(log(1.02) * 100),
        "soxx_minus_spy_log_pp": pytest.approx((log(1.02) - log(1.01)) * 100),
        "jp_preopen_proven": False,
    }


def test_saved_observation_round_trip_preserves_clocks_and_values():
    observed = _observation()
    assert observed is not None
    payload = observed.to_dict()
    assert read_saved_us_industry_market_observation(payload, cutoff_at=RECEIPT) == observed
    assert (
        read_saved_us_industry_market_observation(
            payload, cutoff_at=RECEIPT - timedelta(microseconds=1)
        )
        is None
    )


@pytest.mark.parametrize(
    "changes",
    [
        {"price_basis": "total_return"},
        {"jp_preopen_proven": True},
        {"jp_preopen_proven": 0},
        {"latest_session": PREVIOUS.isoformat()},
        {"received_at": RECEIPT.replace(tzinfo=None).isoformat()},
        {"split_sha256": "wrong digest"},
        {"spy_log_return_pct": float("nan")},
        {"soxx_minus_spy_log_pp": 100.0},
    ],
)
def test_saved_observation_does_not_invent_missing_or_changed_scope(changes):
    observed = _observation()
    assert observed is not None
    assert (
        read_saved_us_industry_market_observation(observed.to_dict() | changes, cutoff_at=RECEIPT)
        is None
    )


@pytest.mark.parametrize("symbol", ["SPY", "SOXX"])
@pytest.mark.parametrize("missing", [PREVIOUS, LATEST])
def test_never_substitutes_a_nearby_close_or_other_symbol(symbol, missing) -> None:
    nearby = PREVIOUS - timedelta(days=1)
    closes = {name: {nearby: 40.0, PREVIOUS: 100.0, LATEST: 100.0} for name in ("SPY", "SOXX")}
    closes[symbol].pop(missing)
    closes["QQQ"] = {PREVIOUS: 1.0, LATEST: 1.0}
    assert _observation(closes=closes) is None


@pytest.mark.parametrize("price", [0.0, -1.0, float("nan"), float("inf"), float("-inf")])
def test_invalid_endpoint_is_unavailable(price) -> None:
    assert (
        _observation(
            closes={
                "SPY": {PREVIOUS: 100.0, LATEST: 101.0},
                "SOXX": {PREVIOUS: price, LATEST: 100.0},
            }
        )
        is None
    )


@pytest.mark.parametrize(
    "changes",
    [
        {"previous_session": LATEST},
        {"us_session_close_at": CLOSE - timedelta(days=1)},
        {"us_session_close_at": CLOSE.replace(tzinfo=None)},
        {"received_at": CLOSE - timedelta(microseconds=1)},
        {"received_at": RECEIPT.replace(tzinfo=None)},
        {"cutoff_at": RECEIPT.replace(tzinfo=None)},
        {"cutoff_at": RECEIPT - timedelta(microseconds=1)},
        {"split_sha256": "wrong digest"},
    ],
)
def test_rejects_mismatched_session_clock_or_evidence(changes) -> None:
    assert _observation(**changes) is None


def test_flat_spread_is_a_present_observation_not_missing() -> None:
    observed = _observation(
        closes={
            "SPY": {PREVIOUS: 100.0, LATEST: 100.0},
            "SOXX": {PREVIOUS: 200.0, LATEST: 200.0},
        }
    )
    assert observed is not None
    assert observed.soxx_minus_spy_log_pp == 0.0
    assert (
        read_saved_us_industry_market_observation(observed.to_dict(), cutoff_at=RECEIPT) == observed
    )
    assert (
        read_saved_us_industry_market_observation(
            observed.to_dict() | {"spy_log_return_pct": False}, cutoff_at=RECEIPT
        )
        is None
    )
