"""Acquire and publish complete EDINET list receipts without a market/L2 input."""

from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, timedelta
from typing import Protocol
from zoneinfo import ZoneInfo

from baibai_engine.data_collection.providers.edinet.list_native import (
    EdinetListL1,
    NativeListReceipt,
)
from baibai_engine.data_collection.providers.edinet.list_projection import (
    document_list_rechecker,
    project_document_list,
)
from baibai_engine.data_collection.providers.edinet.models import (
    EdinetAcquisitionError,
    EdinetResponse,
)
from baibai_engine.data_collection.providers.edinet.receipts import EdinetListReceipt
from baibai_engine.data_collection.transport.http import AcquisitionDeadlineExceeded

_JST = ZoneInfo("Asia/Tokyo")


class ListClient(Protocol):
    def fetch_list(self, on_date: date) -> EdinetResponse: ...


def acquire_lists(
    owner: EdinetListL1,
    client: ListClient,
    *,
    start: date,
    end: date,
    today: date | None = None,
    force_history: bool = False,
) -> dict[str, object]:
    """Retain raw first, preserve the existing today→history proof and request scope."""
    if start > end:
        raise ValueError("EDINET list start must be on or before end")
    today = today or datetime.now(_JST).date()
    if end > today:
        raise ValueError("EDINET list acquisition cannot request a future day")
    owner.require_clean_work()
    fixed = owner.freeze()
    received: dict[date, list[EdinetListReceipt]] = defaultdict(list)
    # A list after end may prove a historical request in this window. A list
    # before start cannot prove any requested day, so do not read its body.
    start_day = start.isoformat()
    retained_days = {
        date.fromisoformat(entry["doc_date"])
        for entry in fixed.value()["receipts"]
        if entry["doc_date"] >= start_day
    }
    for item in fixed.iter_receipts(retained_days):
        received[item.doc_date].append(item.decoded())
    fetched: set[date] = set()
    rechecked_rows: dict[date, int] = {}
    failed: list[dict[str, str]] = []
    rows = 0

    def obtain(day: date) -> int:
        response = client.fetch_list(day)
        retained = NativeListReceipt.from_response(day, response)
        # Each day is an independently completed source request. Confirm its
        # original before decoding or making another HTTP request.
        owner.publish([retained])
        fetched.add(day)
        received[day].append(retained.decoded())
        projection = project_document_list(received[day])
        if projection.error is not None:
            # The provider body remains a receipt, including malformed JSON.
            raise ValueError("EDINET list response is not eligible")
        return len(projection.documents)

    active = today
    try:
        # The real current-day response precedes historical rechecks, including
        # an explicit past asof. A saved L2 clock cannot substitute for this GET.
        today_rows = obtain(today)
        active = end
        rows += today_rows if end == today else obtain(end)
        rechecked_asof = document_list_rechecker(received.get)
        for day in sorted(received):
            if day >= end:
                break
            projection = project_document_list(received[day])
            if rechecked_asof(projection) is None:
                active = day
                rows += obtain(day)
            elif not force_history:
                # The count is from the same receipts already proved here.
                # Report it only when the requested-day pass reaches this date.
                rechecked_rows[day] = len(projection.documents)
        cursor = start
        while cursor <= end:
            if cursor not in fetched:
                active = cursor
                rows += rechecked_rows[cursor] if cursor in rechecked_rows else obtain(cursor)
            cursor += timedelta(days=1)
    except (EdinetAcquisitionError, AcquisitionDeadlineExceeded, ValueError, OSError) as error:
        failed.append({"day": active.isoformat(), "reason": type(error).__name__})
    published = owner.freeze()
    return {
        "source": "edinet-list",
        "start": start.isoformat(),
        "asof": end.isoformat(),
        "status": "failed" if failed else "received",
        "received_count": len(fetched),
        "documents": rows,
        "failed": failed,
        "l1_identity": published.identity,
    }
