"""J-Quants cash-equity sessions: trading days and scheduled close."""

from datetime import date, time
from typing import Final

CASH_EQUITY_OPEN_DIVISIONS: Final = ("1", "2")
_CASH_EQUITY_CLOSED_DIVISIONS: Final = ("0", "3")
CASH_EQUITY_KNOWN_DIVISIONS: Final = (*CASH_EQUITY_OPEN_DIVISIONS, *_CASH_EQUITY_CLOSED_DIVISIONS)


def cash_equity_open(holiday_division: object) -> bool | None:
    """Half sessions are open; futures-only sessions are closed for cash equities."""
    if holiday_division in CASH_EQUITY_OPEN_DIVISIONS:
        return True
    if holiday_division in _CASH_EQUITY_CLOSED_DIVISIONS:
        return False
    return None


def cash_equity_close_time(day: date) -> time:
    """Use the scheduled close for the session, not today's trading hours.

    JPX extended the cash-equity afternoon session on 2024-11-05.
    https://www.jpx.co.jp/corporate/news/news-releases/1030/20241105-01.html
    """
    return time(15, 30) if day >= date(2024, 11, 5) else time(15)
