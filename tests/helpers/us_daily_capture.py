"""Build synthetic raw SIP receipts with the current Alpaca plan and collector."""

from collections.abc import Callable
from datetime import date, datetime
from uuid import UUID

from baibai_engine.data_collection.providers.alpaca import BarsCapture, BarsResponse
from baibai_engine.data_collection.providers.alpaca_calendar import AlpacaCalendarReading
from baibai_engine.machine_analysis.observations.stocks.listing_master_file import (
    CurrentListingMarket,
)
from baibai_jobs.integration.us_daily_plan import plan_alpaca_current_roster_prices
from baibai_jobs.integration.us_daily_prices import (
    USDailyPriceCollection,
    collect_planned_us_daily_prices,
    latest_closed_us_session,
)


def collect_fixture_us_daily_prices(
    current: CurrentListingMarket | None,
    calendar: AlpacaCalendarReading,
    *,
    attempt_id: UUID,
    clock: Callable[[], datetime],
    transport: Callable[[str], BarsResponse],
    expected_price_session: date | None = None,
    wait_and_retry: Callable[[BarsCapture], bool] | None = None,
) -> USDailyPriceCollection | None:
    cutoff = clock()
    session = latest_closed_us_session(calendar, cutoff=cutoff)
    if session is None or (
        expected_price_session is not None and session.trading_date != expected_price_session
    ):
        return None
    plan = plan_alpaca_current_roster_prices(
        current, price_session=session.trading_date, closed_at=session.close_at, cutoff=cutoff
    )
    if plan is None:
        return None
    return collect_planned_us_daily_prices(
        plan,
        closed_at=session.close_at,
        cutoff=cutoff,
        attempt_id=attempt_id,
        clock=clock,
        transport=transport,
        wait_and_retry=wait_and_retry,
    )
