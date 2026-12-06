"""Independent daily_bars L1 contract; no L2 or release dependency."""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from contextlib import AbstractContextManager
from datetime import date, datetime
from pathlib import Path
from typing import Any

from baibai_engine.data_collection.providers.jquants.contracts import (
    JQuantsAcquisitionError,
    JQuantsRequest,
    RetainedRequest,
)
from baibai_engine.data_collection.providers.jquants.full_day_native import (
    FixedFullDayL1,
    FullDayAttempt,
    FullDayContract,
    FullDayL1,
    FullDayObjectStore,
    ReadFixedPack,
    VerifiedDayRows,
    full_day_request_packs,
    prefetch_fixed_packs,
    read_full_day_requests,
)
from baibai_engine.primitives.jquants_calendar import cash_equity_close_time
from baibai_engine.primitives.time import JST
from baibai_engine.storage.objects.r2 import ObjectStore

PREFIX = "l1/jquants/daily-bars/v1/"
HEAD_KEY = PREFIX + "head.json"
FORMAT = "jquants-price-native-v1"
MAX_PACK_BYTES = 16 * 1024 * 1024
# A v1 writer bounds uncompressed JSON; incompressible gzip has a little overhead.
_MAX_COMPRESSED_PACK_BYTES = MAX_PACK_BYTES + 128 * 1024
_CONTRACT = FullDayContract("daily_bars", PREFIX, FORMAT, response_day_key="Date")
PriceObjectStore = FullDayObjectStore


class PriceAttempt(FullDayAttempt):
    source = "daily_bars"

    @property
    def started_after_close(self) -> bool:
        close = datetime.combine(self.day, cash_equity_close_time(self.day), JST)
        return (self.attempted_at or self.pages[0].received_at) >= close

    def complete(self) -> JQuantsRequest:
        request = super().complete()
        if not _same_session_side(self):
            raise JQuantsAcquisitionError("daily bars request crossed the cash-equity close")
        return request


class FixedPriceL1(FixedFullDayL1):
    contract = _CONTRACT
    attempt_type = PriceAttempt


def _same_session_side(item: FullDayAttempt) -> bool:
    # Keep genuine intraday originals as intraday. A chain spanning the close
    # is neither one intraday observation nor a finalized daily response.
    if not item.pages:
        return False
    close = datetime.combine(item.day, cash_equity_close_time(item.day), JST)
    return not (item.attempted_at or item.pages[0].received_at) < close <= item.order_time


def read_price_requests(
    store: ObjectStore,
    *,
    scopes: dict[str, Any],
    receipts: dict[str, Any],
    days: Sequence[date],
    consume: VerifiedDayRows | None = None,
    read_pack: ReadFixedPack | None = None,
) -> Iterator[RetainedRequest]:
    return read_full_day_requests(
        store,
        scopes=scopes,
        receipts=receipts,
        days=days,
        contract=_CONTRACT,
        attempt_type=PriceAttempt,
        consume=consume,
        read_pack=read_pack,
        accept=_same_session_side,
    )


def prefetch_price_packs(
    store: ObjectStore,
    *,
    scopes: dict[str, Any],
    receipts: dict[str, Any],
    batches: Sequence[Sequence[date]],
    width: int,
) -> AbstractContextManager[ReadFixedPack]:
    digests = [
        digest
        for batch in batches
        for digest in dict.fromkeys(
            pack
            for day in batch
            for _, pack in full_day_request_packs(scopes.get(day.isoformat(), {}), receipts)
        )
    ]
    return prefetch_fixed_packs(
        store, _CONTRACT, digests=digests, width=width, max_bytes=_MAX_COMPRESSED_PACK_BYTES
    )


class PriceL1(FullDayL1[PriceAttempt, FixedPriceL1]):
    def _reuse_adopted(
        self,
        item: PriceAttempt,
        scope: dict[str, Any],
        receipts: dict[str, Any],
        pending: PriceAttempt | None,
    ) -> bool:
        if not item.started_after_close:
            return True
        if pending is not None:
            return pending.started_after_close
        close = datetime.combine(item.day, cash_equity_close_time(item.day), JST)
        prior_at = datetime.fromisoformat(scope["changed_at"]).astimezone(JST)
        if prior_at < close:
            return False
        if prior_at.date() > item.day:
            return True
        # For a same-session original the end clock alone cannot distinguish a
        # paginated response that began before close. Inspect only this adopted pack.
        day = item.day.isoformat()
        (prior,) = read_price_requests(
            self.store,
            scopes={day: {"adopted": scope["adopted"]}},
            receipts=receipts,
            days=(item.day,),
        )
        return prior.request is not None

    def __init__(self, store: PriceObjectStore, directory: Path) -> None:
        super().__init__(
            store,
            directory,
            contract=_CONTRACT,
            attempt_type=PriceAttempt,
            fixed_type=FixedPriceL1,
            max_pack_bytes=lambda: MAX_PACK_BYTES,
        )
