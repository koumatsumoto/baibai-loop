"""Independent disclosure-day originals for investor-level short-position reports."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator, Mapping, Sequence
from datetime import date
from typing import Any

from baibai_engine.data_collection.providers.jquants.contracts import RetainedRequest
from baibai_engine.data_collection.providers.jquants.full_day_native import (
    FixedFullDayL1,
    FullDayAttempt,
    FullDayContract,
    FullDayL1,
    read_full_day_requests,
    verify_migrated_full_day_receipts,
)
from baibai_engine.storage.objects.r2 import ObjectStore

PREFIX = "l1/jquants/short-sale-reports/v1/"
HEAD_KEY = PREFIX + "head.json"
FORMAT = "jquants-short-sale-reports-native-v1"
_CONTRACT = FullDayContract(
    "short_sale_reports",
    PREFIX,
    FORMAT,
    query_date_format="%Y-%m-%d",
    query_date_key="disc_date",
)


class ShortSaleReportsAttempt(FullDayAttempt):
    source = "short_sale_reports"


class FixedShortSaleReportsL1(FixedFullDayL1):
    contract = _CONTRACT
    attempt_type = ShortSaleReportsAttempt


class ShortSaleReportsL1(FullDayL1[ShortSaleReportsAttempt, FixedShortSaleReportsL1]):
    fixed_type = FixedShortSaleReportsL1


def read_short_sale_requests(
    store: ObjectStore, *, scopes: dict[str, Any], receipts: dict[str, Any], days: Sequence[date]
) -> Iterator[RetainedRequest]:
    return read_full_day_requests(
        store,
        scopes=scopes,
        receipts=receipts,
        days=days,
        contract=_CONTRACT,
        attempt_type=ShortSaleReportsAttempt,
    )


def verify_migrated_short_sale_receipts(
    connection: sqlite3.Connection, request_ids: Sequence[str], fingerprints: Mapping[str, str]
) -> set[str]:
    """Skip old mixed-stage reports only when all disc_date pages were retained exactly."""
    return verify_migrated_full_day_receipts(
        connection,
        request_ids,
        fingerprints,
        attempt_type=ShortSaleReportsAttempt,
        query_date_key="disc_date",
    )
