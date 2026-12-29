"""Independent financial_summaries L1 contract; no L2 or release dependency."""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from contextlib import AbstractContextManager
from datetime import date
from typing import Any

from baibai_engine.data_collection.providers.jquants.contracts import RetainedRequest
from baibai_engine.data_collection.providers.jquants.full_day_native import (
    MAX_COMPRESSED_PACK_BYTES,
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
from baibai_engine.storage.objects.r2 import ObjectStore

PREFIX = "l1/jquants/financial-summaries/v1/"
HEAD_KEY = PREFIX + "head.json"
FORMAT = "jquants-financial-native-v1"
_CONTRACT = FullDayContract("financial_summaries", PREFIX, FORMAT, response_day_key="DiscDate")
FinancialObjectStore = FullDayObjectStore


class FinancialAttempt(FullDayAttempt):
    source = "financial_summaries"


class FixedFinancialL1(FixedFullDayL1):
    contract = _CONTRACT
    attempt_type = FinancialAttempt


def read_financial_requests(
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
        attempt_type=FinancialAttempt,
        consume=consume,
        read_pack=read_pack,
    )


def financial_pack_read_order(
    *, scopes: dict[str, Any], receipts: dict[str, Any], days: Sequence[date]
) -> tuple[str, ...]:
    # The financial projection reads all selected days in one batch.
    return tuple(
        dict.fromkeys(
            pack
            for day in days
            for _, pack in full_day_request_packs(scopes.get(day.isoformat(), {}), receipts)
        )
    )


def prefetch_financial_packs(
    store: ObjectStore, *, digests: Sequence[str], width: int
) -> AbstractContextManager[ReadFixedPack]:
    return prefetch_fixed_packs(
        store, _CONTRACT, digests=digests, width=width, max_bytes=MAX_COMPRESSED_PACK_BYTES
    )


class FinancialL1(FullDayL1[FinancialAttempt, FixedFinancialL1]):
    fixed_type = FixedFinancialL1
