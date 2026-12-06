"""Market L1 order and states shared by the native JP and US runs."""

import pytest

from baibai_jobs.integration.market_l1_cycle import L1PriceStage, run_market_l1_cycle


@pytest.mark.parametrize(
    ("resolution", "stop", "succeeded", "expected"),
    [
        ("not_due", None, True, ["price", "current"]),
        ("no_observations", None, False, ["price", "current"]),
        ("retry", None, False, ["price", "current"]),
        ("ready", None, True, ["price", "current"]),
        ("retry", "provider", False, ["price"]),
        ("retry", "store", False, ["price"]),
    ],
)
def test_market_l1_terminal_empty_retry_and_stop_are_distinct(
    resolution, stop, succeeded, expected
):
    events = []
    attempt = L1PriceStage(object(), resolution, stop)

    def acquire():
        events.append("price")
        return attempt

    def refresh():
        events.append("current")
        return "current receipt"

    result, current = run_market_l1_cycle(acquire_prices=acquire, refresh_current=refresh)
    assert result is attempt
    assert result.succeeded is succeeded
    assert current == ("current receipt" if stop is None else None)
    assert events == expected
