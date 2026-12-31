"""Cash-equity session date boundaries, separate from source observation times."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from sqlite3 import Connection

from baibai_engine.primitives.jquants_calendar import cash_equity_close_at
from baibai_engine.primitives.time import JST


def latest_eligible_close_date(at: datetime) -> date:
    """Apply the JST session cutoff without inventing a source observation timestamp."""
    if at.tzinfo is None or at.utcoffset() is None:
        raise ValueError("market instant requires a timezone")
    local = at.astimezone(JST)
    day = local.date()
    return day - timedelta(days=local < cash_equity_close_at(day))


@dataclass(frozen=True, slots=True)
class PriceSessionAvailability:
    available_through: date
    confirmed_full_session: date | None


def price_session_availability(
    connection: Connection, *, through: date, at: datetime, confirm_session: date | None = None
) -> PriceSessionAvailability:
    """Select the common price cutoff and, optionally, prove one full-day receipt.

    The requested session may come from a separately fixed listing master.
    A partial response, pre-close receipt or an inferred cutoff is not that proof.
    """
    key = through.isoformat()
    receipts = connection.execute(
        "SELECT c.coverage_end, c.status, c.record_count, c.fetched_at_utc, "
        "c.coverage_key, c.coverage_start, c.error FROM source_coverage c "
        "WHERE c.source='jquants_daily_bars' "
        "AND c.coverage_key BETWEEN 'native:' AND ? "
        "ORDER BY c.coverage_key DESC",
        ("native:" + key,),
    )
    before_window = through
    available: date | None = None
    full_session: date | None = None
    for day, status, count, fetched, coverage_key, start, error in receipts:
        session = date.fromisoformat(day)
        before_window = session - timedelta(days=1)
        if status in ("ok", "partial") and count:
            confirmed = datetime.fromisoformat(fetched)
            if cash_equity_close_at(session) <= confirmed <= at:
                if available is None:
                    available = session
                if (
                    session == confirm_session
                    and status == "ok"
                    and coverage_key == "native:" + day
                    and start == day
                    and error is None
                ):
                    full_session = session
        if available is not None and (confirm_session is None or session <= confirm_session):
            break
    # Bare observations have no native selection. For an entirely unconfirmed
    # native window stop before it, so provisional bars are not used as closes.
    return PriceSessionAvailability(available or before_window, full_session)


def available_price_through(connection: Connection, *, through: date, at: datetime) -> date:
    """Use the newest received close, never another date per issuer."""
    return price_session_availability(connection, through=through, at=at).available_through
