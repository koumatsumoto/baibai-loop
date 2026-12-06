"""Cash-equity session date boundaries, separate from source observation times."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from sqlite3 import Connection

from baibai_engine.primitives.jquants_calendar import (
    cash_equity_close_time,
)
from baibai_engine.primitives.time import JST


def latest_eligible_close_date(at: datetime) -> date:
    """Apply the JST session cutoff without inventing a source observation timestamp."""
    if at.tzinfo is None or at.utcoffset() is None:
        raise ValueError("market instant requires a timezone")
    local = at.astimezone(JST)
    return local.date() - timedelta(days=local.time() < cash_equity_close_time(local.date()))


def available_price_through(connection: Connection, *, through: date, at: datetime) -> date:
    """Use the newest received close, never another date per issuer.

    For a live session, the source's confirmation clock distinguishes a complete
    post-close response from pre-close rows followed by an unsuccessful retry.
    """
    key = through.isoformat()
    receipts = connection.execute(
        "SELECT c.coverage_end, c.status, c.record_count, c.fetched_at_utc FROM source_coverage c "
        "WHERE c.source='jquants_daily_bars' "
        "AND c.coverage_key BETWEEN 'native:' AND ? "
        "ORDER BY c.coverage_key DESC",
        ("native:" + key,),
    )
    before_window = through
    for day, status, count, fetched in receipts:
        session = date.fromisoformat(day)
        before_window = session - timedelta(days=1)
        if status in ("ok", "partial") and count:
            confirmed = datetime.fromisoformat(fetched)
            if datetime.combine(session, cash_equity_close_time(session), JST) <= confirmed <= at:
                return session
    # Bare observations have no native selection. For an entirely unconfirmed
    # native window stop before it, so provisional bars are not used as closes.
    return before_window
