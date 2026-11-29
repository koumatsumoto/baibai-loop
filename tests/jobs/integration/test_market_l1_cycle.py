"""Market L1 order and states shared by the native JP and US runs."""

import pytest

from baibai_jobs.integration.market_l1_cycle import L1PriceStage, run_market_l1_cycle


@pytest.mark.parametrize(
    ("resolution", "stop", "succeeded", "expected"),
    [
        ("not_due", None, True, ["price", "current"]),
        ("no_observations", None, False, ["price", "current"]),
        ("retry", None, False, ["price", "retain", "current"]),
        ("ready", None, True, ["price", "retain", "current"]),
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

    def retain(value):
        assert value is attempt
        events.append("retain")

    def refresh():
        events.append("current")
        return "current receipt"

    result, current = run_market_l1_cycle(
        acquire_prices=acquire, refresh_current=refresh, retain_before_refresh=retain
    )
    assert result is attempt
    assert result.succeeded is succeeded
    assert current == ("current receipt" if stop is None else None)
    assert events == expected


def test_store_stop_retaining_basis_keeps_the_price_handoff_but_skips_master():
    original = L1PriceStage("already saved prices", "ready")
    price, current = run_market_l1_cycle(
        acquire_prices=lambda: original,
        refresh_current=lambda: pytest.fail("store halted while retaining the basis"),
        retain_before_refresh=lambda _: "store",
    )
    assert price.handoff == original.handoff
    assert price.resolution == "ready"
    assert price.stop == "store"
    assert current is None
