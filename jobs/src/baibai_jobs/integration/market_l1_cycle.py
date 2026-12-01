"""Own price-to-current-metadata ordering for each market's native L1 jobs."""

from collections.abc import Callable
from dataclasses import dataclass, replace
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
    retain_before_refresh: Callable[[L1PriceStage[P]], Literal["store"] | None] | None = None,
) -> tuple[L1PriceStage[P], M | None]:
    """Settle the native attempt before advancing the metadata that may pin it.

    Providers own the plan, durable handoff, and whether their stop also applies
    to the following writer. A missing or partial attempt alone is not a stop;
    preserve its restart input before letting a rotating owner replace that input.
    """
    price = acquire_prices()
    if price.stop is not None:
        return price, None
    if (
        retain_before_refresh is not None
        and price.resolution in {"retry", "ready"}
        and retain_before_refresh(price) == "store"
    ):
        return replace(price, stop="store"), None
    return price, refresh_current()
