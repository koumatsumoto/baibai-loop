"""Own price-to-current-metadata ordering for each market's native L1 jobs."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal


@dataclass(frozen=True, slots=True)
class L1PriceStage[T]:
    handoff: T
    resolution: Literal["not_due", "ready", "retry", "no_observations"]
    stop: Literal["provider", "store"] | None = None

    @property
    def succeeded(self) -> bool:
        return self.stop is None and self.resolution in {"not_due", "ready"}


def run_market_l1_cycle[P, M](
    *,
    acquire_prices: Callable[[], L1PriceStage[P]],
    refresh_current: Callable[[], M],
) -> tuple[L1PriceStage[P], M | None]:
    """Settle the native attempt before refreshing the independent current targets."""
    price = acquire_prices()
    if price.stop is not None:
        return price, None
    return price, refresh_current()
