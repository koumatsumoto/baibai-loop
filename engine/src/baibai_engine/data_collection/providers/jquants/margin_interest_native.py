"""All-issues margin originals, with source-specific weekly/daily fulfillment."""

from __future__ import annotations

import re
from collections.abc import Iterator, Sequence
from datetime import date, datetime, timedelta, timezone
from typing import Any

from baibai_engine.data_collection.providers.jquants.contracts import RetainedRequest
from baibai_engine.data_collection.providers.jquants.full_day_native import (
    FixedFullDayL1,
    FullDayAttempt,
    FullDayContract,
    FullDayL1,
    read_full_day_requests,
    require_visible_full_day_scopes,
)
from baibai_engine.data_collection.providers.jquants.market_rules import (
    ALL_ISSUES_DAILY_FIRST_BALANCE_DATE,
    WEEKLY_BALANCE_LOOKBACK_DAYS,
    WEEKLY_SERIES_LAST_BALANCE_DATE,
    WEEKLY_SERIES_LAST_PUBLICATION_DATE,
)
from baibai_engine.data_collection.providers.jquants.native_index import (
    IncompleteReceipt,
    MarginAcquisitionPlan,
    NativeMarketIndex,
    ReceiptEvidence,
    calendar_sessions,
    plan_daily_margin,
    plan_required_days,
    plan_weekly_margin,
)
from baibai_engine.storage.objects.r2 import ObjectStore

PREFIX = "l1/jquants/margin-interest/v1/"
HEAD_KEY = PREFIX + "head.json"
FORMAT = "jquants-margin-interest-native-v1"
_CONTRACT = FullDayContract("margin_interest", PREFIX, FORMAT, response_day_key="Date")


class MarginInterestAttempt(FullDayAttempt):
    source = "margin_interest"


class FixedMarginInterestL1(FixedFullDayL1):
    contract = _CONTRACT
    attempt_type = MarginInterestAttempt

    def index(self) -> NativeMarketIndex:
        """Use real confirmations, not retimed pages or L2 row counts."""
        receipts, failures = [], []
        for raw_day, scope in sorted(self.value()["scopes"].items()):
            day = date.fromisoformat(raw_day)
            if identity := scope.get("adopted"):
                receipts.append(
                    ReceiptEvidence(
                        identity,
                        "margin_interest",
                        day,
                        day,
                        datetime.fromisoformat(scope["confirmed_at"]),
                        int(scope["record_count"]),
                    )
                )
            if identity := scope.get("failure") or scope.get("held"):
                failures.append(
                    IncompleteReceipt(
                        identity,
                        (("date", raw_day),),
                        datetime.fromisoformat(scope["last_attempt_at"]),
                    )
                )
        return NativeMarketIndex("margin_interest", tuple(receipts), tuple(failures))


class MarginInterestL1(FullDayL1[MarginInterestAttempt, FixedMarginInterestL1]):
    fixed_type = FixedMarginInterestL1

    def read_code(self, *, day: date, code: str, evaluated_at: datetime) -> dict[str, Any]:
        """Read one code from the currently adopted original, not a historical replay."""
        if re.fullmatch(r"[0-9A-Z]{5}", code) is None:
            raise ValueError("margin interest requires the exact five-character native code")
        fixed = self.fixed()
        value = fixed.value()
        scope = value["scopes"].get(day.isoformat(), {})
        require_visible_full_day_scopes([scope], evaluated_at)
        result = {
            "code": code,
            "balance_date": day.isoformat(),
            "head_sha256": fixed.content_id,
            "confirmed_at": scope.get("confirmed_at"),
            "record_count": scope.get("record_count"),
            "record": None,
        }
        if scope.get("failure") or scope.get("held"):
            return {**result, "status": "unresolved"}
        if not (identity := scope.get("adopted")):
            return {**result, "status": "unavailable"}

        (item,) = fixed.requests(self.store, days=[day])
        request = item.request
        if (
            item.request_id != identity
            or request is None
            or item.error is not None
            or request.source != "margin_interest"
            or set(request.params) != {"date"}
            or date.fromisoformat(request.params["date"]) != day
        ):
            raise ValueError("margin original differs from its adopted balance day")
        rows = request.records()
        if len(rows) != scope["record_count"]:
            raise ValueError("margin original differs from its adopted record count")
        matches = [row for row in rows if row.get("Code") == code]
        if len(matches) > 1 or (matches and date.fromisoformat(matches[0]["Date"]) != day):
            raise ValueError("margin original code is ambiguous or differs from its balance day")
        return {
            **result,
            "status": "observed" if matches else "not_observed",
            "receipt_id": identity,
            "pack_sha256": value["receipts"][identity]["pack"],
            "received_at": item.last_received_at.isoformat() if item.last_received_at else None,
            "record": matches[0] if matches else None,
        }


def balance_calendar_end(end: date) -> date:
    """A weekly balance may need the rest of its business week for evidence."""
    if end <= WEEKLY_SERIES_LAST_BALANCE_DATE and end.weekday() < 4:
        return min(end + timedelta(days=4 - end.weekday()), WEEKLY_SERIES_LAST_BALANCE_DATE)
    return end


def balance_days(
    calendar: NativeMarketIndex, *, start: date, end: date
) -> tuple[tuple[date, ...], tuple[date, ...], tuple[str, ...]]:
    """Finite backfill includes its last balance day, unlike a live publication plan."""
    if start > end:
        raise ValueError("invalid margin balance interval")
    sessions, unknown = calendar_sessions(calendar, start=start, end=balance_calendar_end(end))
    missing = {day for day, opened in sessions.items() if day <= end and opened is None}
    weeks: dict[tuple[int, int], list[date]] = {}
    daily = []
    for day, opened in sessions.items():
        if day <= WEEKLY_SERIES_LAST_BALANCE_DATE:
            weeks.setdefault(day.isocalendar()[:2], []).append(day)
        elif ALL_ISSUES_DAILY_FIRST_BALANCE_DATE <= day <= end and opened is True:
            daily.append(day)
    weekly = []
    for days in weeks.values():
        if any(day <= end and sessions[day] is None for day in days):
            continue
        opened_days = [day for day in days if sessions[day] is True]
        if not opened_days or opened_days[-1] > end:
            continue
        # Unknown later weekdays can matter only if no later open day already
        # rules out the in-range candidate.
        if gaps := {day for day in days if day > end and sessions[day] is None}:
            missing.update(gaps)
        else:
            weekly.append(opened_days[-1])
    return tuple(sorted(weekly + daily)), tuple(sorted(missing)), unknown


def _weekly_empty_rechecks(
    index: NativeMarketIndex,
    calendar: NativeMarketIndex,
    *,
    days: Sequence[date],
    asof: date,
) -> MarginAcquisitionPlan:
    """An explicit backfill may not certify an empty fetched before publication.

    Two known later sessions strictly before the actual JST confirmation prove
    that a skipped week's empty is final. Missing days cannot move publication
    later than that proof. If proof is unavailable, keep the balance unresolved
    and report the first calendar gaps needed to establish those two sessions,
    rather than requiring every date between an old backfill and today's asof.
    """
    receipts = {item.start: item for item in index.receipts}
    rechecks: set[date] = set()
    missing: set[date] = set()
    unknown: set[str] = set()
    jst = timezone(timedelta(hours=9))
    for day in days:
        receipt = receipts.get(day)
        if receipt is None or receipt.records:
            continue
        if day == WEEKLY_SERIES_LAST_BALANCE_DATE and asof >= WEEKLY_SERIES_LAST_PUBLICATION_DATE:
            rechecks.add(day)
            continue
        confirmed = receipt.received_at.astimezone(jst).date()
        last = min(asof, confirmed - timedelta(days=1))
        sessions, incomplete = (
            calendar_sessions(calendar, start=day + timedelta(days=1), end=last)
            if last > day
            else ({}, ())
        )
        known = sum(opened is True for opened in sessions.values())
        if known >= 2:
            continue
        rechecks.add(day)
        missing.update([day for day, opened in sessions.items() if opened is None][: 2 - known])
        unknown.update(incomplete)
    return MarginAcquisitionPlan(
        tuple(sorted(rechecks)), tuple(sorted(missing)), tuple(sorted(unknown))
    )


def plan_margin_interest_days(
    fixed: FixedMarginInterestL1,
    calendar: NativeMarketIndex,
    *,
    asof: date,
    start: date | None = None,
    end: date | None = None,
    force: bool = False,
) -> MarginAcquisitionPlan:
    """Keep the existing 230-day weekly and full post-transition daily plan.

    A paired start/end is an explicit historical backfill, including the endpoint.
    It may recheck adopted dates with force; normal acquisition never turns L2
    projection quality into a fetch condition. The calendar is fixed by the caller.
    """
    if (start is None) != (end is None) or (force and start is None):
        raise ValueError("backfill requires --start and --end; force requires a finite backfill")
    if end is not None and (start is None or start > end or end > asof):
        raise ValueError("invalid historical margin interval")
    index = NativeMarketIndex("margin_interest", (), ()) if force else fixed.index()
    if start is not None and end is not None:
        candidates, missing, unknown = balance_days(calendar, start=start, end=end)
        weekly_days = [day for day in candidates if day <= WEEKLY_SERIES_LAST_BALANCE_DATE]
        old = plan_required_days(
            index,
            days=weekly_days,
            require_nonempty=False,
        )
        new = plan_required_days(
            index,
            days=[day for day in candidates if day >= ALL_ISSUES_DAILY_FIRST_BALANCE_DATE],
            require_nonempty=True,
        )
        empty = _weekly_empty_rechecks(index, calendar, days=weekly_days, asof=asof)
        return MarginAcquisitionPlan(
            tuple(sorted(set(old.days) | set(new.days) | set(empty.days))),
            tuple(sorted(set(missing) | set(empty.unknown_calendar_days))),
            tuple(
                sorted(
                    set(unknown)
                    | set(old.unknown_incomplete_requests)
                    | set(new.unknown_incomplete_requests)
                    | set(empty.unknown_incomplete_requests)
                )
            ),
        )
    weekly = plan_weekly_margin(
        index,
        calendar,
        start=asof - timedelta(days=WEEKLY_BALANCE_LOOKBACK_DAYS),
        asof=asof,
        final_balance_date=WEEKLY_SERIES_LAST_BALANCE_DATE,
        final_publication_date=WEEKLY_SERIES_LAST_PUBLICATION_DATE,
    )
    daily = plan_daily_margin(
        index,
        calendar,
        first_balance_date=ALL_ISSUES_DAILY_FIRST_BALANCE_DATE,
        asof=asof,
    )
    return MarginAcquisitionPlan(
        tuple(sorted(set(weekly.days) | set(daily.days))),
        tuple(sorted(set(weekly.unknown_calendar_days) | set(daily.unknown_calendar_days))),
        tuple(
            sorted(set(weekly.unknown_incomplete_requests) | set(daily.unknown_incomplete_requests))
        ),
    )


def read_margin_interest_requests(
    store: ObjectStore, *, scopes: dict[str, Any], receipts: dict[str, Any], days: Sequence[date]
) -> Iterator[RetainedRequest]:
    return read_full_day_requests(
        store,
        scopes=scopes,
        receipts=receipts,
        days=days,
        contract=_CONTRACT,
        attempt_type=MarginInterestAttempt,
    )
