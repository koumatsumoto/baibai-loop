import json
from datetime import UTC, date, datetime, timedelta

from baibai_engine.data_collection.providers.jquants.calendar_native import (
    CalendarAttempt,
    CalendarL1,
    interval,
)
from baibai_engine.data_collection.providers.jquants.contracts import JQuantsPage
from tests.helpers.r2_store import MemoryR2Store

DAY = date(2026, 11, 5)
AT = datetime(2026, 11, 5, tzinfo=UTC)


def attempt(identity, start=DAY, end=None, *, hour=0, rows=None, partial=False, query=None):
    end = end or start
    if rows is None:
        rows = [{"Date": day.isoformat(), "HolDiv": "1"} for day in interval(start, end)]
    envelope = {"data": rows, "unused": {"n": None, "z": 0, "f": False}}
    if partial:
        envelope["pagination_key"] = "more"
    page = JQuantsPage(
        "market_calendar",
        query or {"from": start.isoformat(), "to": end.isoformat()},
        AT + timedelta(hours=hour),
        json.dumps(envelope).encode(),
    )
    return CalendarAttempt(identity, start, end, None, (page,))


def owner(tmp_path):
    store = MemoryR2Store()
    result = CalendarL1(store, tmp_path)
    result.initialize()
    return store, result
