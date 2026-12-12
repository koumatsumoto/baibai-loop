"""Independent publication-day originals for the designated-issue margin subset."""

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

PREFIX = "l1/jquants/margin-alerts/v1/"
HEAD_KEY = PREFIX + "head.json"
FORMAT = "jquants-margin-alerts-native-v1"
_CONTRACT = FullDayContract("margin_alerts", PREFIX, FORMAT, query_date_format="%Y-%m-%d")


class MarginAlertsAttempt(FullDayAttempt):
    source = "margin_alerts"


class FixedMarginAlertsL1(FixedFullDayL1):
    contract = _CONTRACT
    attempt_type = MarginAlertsAttempt


class MarginAlertsL1(FullDayL1[MarginAlertsAttempt, FixedMarginAlertsL1]):
    fixed_type = FixedMarginAlertsL1


def read_margin_alert_requests(
    store: ObjectStore, *, scopes: dict[str, Any], receipts: dict[str, Any], days: Sequence[date]
) -> Iterator[RetainedRequest]:
    return read_full_day_requests(
        store,
        scopes=scopes,
        receipts=receipts,
        days=days,
        contract=_CONTRACT,
        attempt_type=MarginAlertsAttempt,
    )


def verify_migrated_margin_alert_receipts(
    connection: sqlite3.Connection, request_ids: Sequence[str], fingerprints: Mapping[str, str]
) -> set[str]:
    """Mixed old stages may skip only alert originals preserved byte-for-byte."""
    return verify_migrated_full_day_receipts(
        connection, request_ids, fingerprints, attempt_type=MarginAlertsAttempt
    )
