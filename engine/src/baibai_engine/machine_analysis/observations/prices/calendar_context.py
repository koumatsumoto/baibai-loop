"""保存済みの取引日カレンダーを株価モデル用に読む。"""

import sqlite3
from datetime import date

from baibai_engine.primitives.jquants_calendar import (
    CASH_EQUITY_KNOWN_DIVISIONS,
    CASH_EQUITY_OPEN_DIVISIONS,
)


def read_price_calendar(connection: sqlite3.Connection, *, as_of: date) -> dict[date, bool]:
    """Share the saved calendar without applying another indicator's history requirement."""
    return {
        date.fromisoformat(row[0]): bool(row[1])
        for row in connection.execute(
            "SELECT day, holiday_division IN (?, ?) FROM jquants_market_calendar "
            "WHERE day<=? AND holiday_division IN (?, ?, ?, ?) ORDER BY day",
            (*CASH_EQUITY_OPEN_DIVISIONS, as_of.isoformat(), *CASH_EQUITY_KNOWN_DIVISIONS),
        )
    }
