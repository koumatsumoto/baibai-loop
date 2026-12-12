"""信用取引日々公表銘柄をL2やmarket releaseに依存せず差分取得する。"""

from __future__ import annotations

import argparse
import time
from collections.abc import Callable
from datetime import UTC, date, datetime

from baibai_engine.data_collection.providers.jquants.http import JQuantsHTTP
from baibai_engine.data_collection.providers.jquants.margin_alerts_native import (
    MarginAlertsAttempt,
    MarginAlertsL1,
)
from baibai_engine.data_collection.providers.jquants.market_rules import (
    MARKET_REVISION_OVERLAP_DAYS,
)
from baibai_engine.storage.objects.r2 import Boto3R2Store
from baibai_jobs.acquisition.jquants_full_day_native import (
    acquire_full_day_native,
    native_main,
)
from baibai_jobs.acquisition.jquants_full_day_native import (
    build_parser as build_full_day_parser,
)


def acquire_margin_alerts_native(
    owner: MarginAlertsL1,
    *,
    asof: date,
    client: JQuantsHTTP,
    start: date | None = None,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, int]:
    return acquire_full_day_native(
        owner,
        start=start,
        end=asof,
        revision_overlap_days=MARKET_REVISION_OVERLAP_DAYS,
        client=client,
        clock=clock,
        sleep=sleep,
    )


def build_parser() -> argparse.ArgumentParser:
    return build_full_day_parser(
        __doc__ or "", prog="baibai-jobs jquants-margin-alerts-native", publication_day=True
    )


def main(argv: list[str] | None = None) -> int:
    return native_main(
        argv,
        parser=build_parser(),
        owner_type=MarginAlertsL1,
        attempt_type=MarginAlertsAttempt,
        store_factory=Boto3R2Store,
        client_factory=JQuantsHTTP,
    )


if __name__ == "__main__":
    raise SystemExit(main())
