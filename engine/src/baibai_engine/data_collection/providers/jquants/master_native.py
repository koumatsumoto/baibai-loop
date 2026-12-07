"""Independent master L1 contract; no L2 or release dependency."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path

from baibai_engine.data_collection.providers.jquants.contracts import (
    JQuantsRequest,
    RetainedRequest,
)
from baibai_engine.data_collection.providers.jquants.full_day_native import (
    FixedFullDayL1,
    FullDayAttempt,
    FullDayContract,
    FullDayL1,
    FullDayObjectStore,
)
from baibai_engine.storage.objects.r2 import ObjectStore

PREFIX = "l1/jquants/master/v1/"
HEAD_KEY = PREFIX + "head.json"
FORMAT = "jquants-master-native-v1"
MAX_PACK_BYTES = 16 * 1024 * 1024
_CONTRACT = FullDayContract("master", PREFIX, FORMAT)
MasterObjectStore = FullDayObjectStore


class MasterAttempt(FullDayAttempt):
    source = "master"


class FixedMasterL1(FixedFullDayL1):
    contract = _CONTRACT
    attempt_type = MasterAttempt


@dataclass(frozen=True, slots=True)
class ExactMasterReceipt:
    fixed: FixedMasterL1
    original: RetainedRequest


def is_master_for_day(request: JQuantsRequest, day: date) -> bool:
    return (
        request.source == "master"
        and set(request.params) == {"date"}
        and request.params["date"] in {day.isoformat(), day.strftime("%Y%m%d")}
    )


class MasterL1(FullDayL1[MasterAttempt, FixedMasterL1]):
    def __init__(self, store: MasterObjectStore, directory: Path) -> None:
        super().__init__(
            store,
            directory,
            contract=_CONTRACT,
            attempt_type=MasterAttempt,
            fixed_type=FixedMasterL1,
            max_pack_bytes=lambda: MAX_PACK_BYTES,
        )


def master_date_range(start: date, end: date) -> tuple[date, ...]:
    if start > end:
        raise ValueError("invalid master snapshot interval")
    return tuple(start + timedelta(days=offset) for offset in range((end - start).days + 1))


def plan_master_days(
    store: ObjectStore, fixed: FixedMasterL1, *, start: date, end: date
) -> tuple[date, ...]:
    """Request only explicit missing/unresolved or empty snapshot dates.

    Master collection is sparse, not a calendar-gap backfill. Nonempty is the
    existing acquisition criterion; date/population/field validation belongs to
    the observation consumer and never discards received raw bytes.
    """
    missing, _ = inspect_master_days(store, fixed, days=master_date_range(start, end))
    return missing


def inspect_master_days(
    store: ObjectStore, fixed: FixedMasterL1, *, days: Iterable[date]
) -> tuple[tuple[date, ...], ExactMasterReceipt | None]:
    """Leave missing or empty dates open; a single-date handoff also needs its original."""
    scopes = fixed.value()["scopes"]
    requested = tuple(sorted(set(days)))
    missing = set(requested)
    exact = None
    for item in fixed.requests(store, days=requested):
        if (request := item.request) is None:
            continue
        day = date.fromisoformat(request.params["date"])
        scope = scopes.get(day.isoformat(), {})
        # A verified pack cannot make one date's member satisfy a different date.
        if (
            day in missing
            and scope.get("adopted") == item.request_id
            and not (scope.get("failure") or scope.get("held"))
            and request.records()
        ):
            missing.remove(day)
            if len(requested) == 1:
                exact = ExactMasterReceipt(fixed, item)
    return tuple(day for day in requested if day in missing), exact
