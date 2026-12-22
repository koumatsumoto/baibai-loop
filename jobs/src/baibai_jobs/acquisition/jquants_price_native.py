"""Acquire price originals without a prior L2 store or release."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time
from collections.abc import Callable
from datetime import UTC, date, datetime
from math import isfinite

import requests

from baibai_engine.data_collection.providers.jquants.contracts import (
    JQuantsAcquisitionError,
    complete_request_with_records,
)
from baibai_engine.data_collection.providers.jquants.http import JQuantsHTTP
from baibai_engine.data_collection.providers.jquants.price_native import (
    PriceAttempt,
    PriceL1,
)
from baibai_engine.primitives.jquants_calendar import cash_equity_close_at
from baibai_engine.primitives.stocks import normalize_ticker
from baibai_engine.storage.objects.r2 import Boto3R2Store
from baibai_jobs.acquisition.jquants_full_day_native import (
    acquire_full_day_native,
    native_main,
)
from baibai_jobs.acquisition.jquants_full_day_native import (
    build_parser as build_full_day_parser,
)


def acquire_price_native(
    owner: PriceL1,
    *,
    start: date,
    end: date,
    revision_overlap_days: int,
    client: JQuantsHTTP,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    sleep: Callable[[float], None] = time.sleep,
    current_target_first: bool = False,
) -> dict[str, int]:
    return acquire_full_day_native(
        owner,
        start=start,
        end=end,
        revision_overlap_days=revision_overlap_days,
        client=client,
        clock=clock,
        sleep=sleep,
        current_target_first=current_target_first,
    )


def build_parser() -> argparse.ArgumentParser:
    parser = build_full_day_parser(__doc__ or "", prog="baibai-jobs jquants-price-native")
    parser.epilog = "For one unstored after-close observation, see observe-close --help."
    return parser


def _observe_close(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="baibai-jobs jquants-price-native observe-close",
        description=(
            "Read one J-Quants row once after the scheduled close. "
            "Does not retain the body or establish listing class, screening adoption, or a trade."
        ),
    )
    parser.add_argument(
        "--ticker", type=normalize_ticker, required=True, help="four-character JP code"
    )
    parser.add_argument("--session", type=date.fromisoformat, required=True)
    args = parser.parse_args(argv)
    target = cash_equity_close_at(args.session)
    if datetime.now(UTC) < target:
        parser.error("requested session has not reached the scheduled close")
    day, ticker = args.session.isoformat(), args.ticker
    code = ticker + "0"
    try:
        # A plain Requests session has no retries, unlike the normal batch client.
        with requests.Session() as session:
            client = JQuantsHTTP(
                os.environ.get("JQUANTS_API_KEY", ""),
                session=session,
                clock=lambda: datetime.now(UTC),
            )
            page = next(client.pages("daily_bars", {"code": ticker, "date": day}))
        # Validate that this one page completes the request. Never fetch a cursor.
        _, rows = complete_request_with_records((page,))
        if page.received_at < target:
            raise JQuantsAcquisitionError("J-Quants response clock precedes the scheduled close")
        if not rows:
            raise JQuantsAcquisitionError("J-Quants returned no row for the requested session")
        if len(rows) != 1 or rows[0].get("Date") != day or rows[0].get("Code") != code:
            raise JQuantsAcquisitionError("J-Quants response lacks one exact requested row")
        close, volume = rows[0].get("C"), rows[0].get("Vo")
        if not (
            (
                (type(close) is int and close > 0)
                or (type(close) is float and isfinite(close) and close > 0)
            )
            and (
                (type(volume) is int and volume > 0)
                or (type(volume) is float and volume > 0 and volume.is_integer())
            )
        ):
            raise JQuantsAcquisitionError("J-Quants row has no usable close and volume")
    except JQuantsAcquisitionError as error:
        print(f"observe-close: {error}", file=sys.stderr)
        return 1
    print(
        json.dumps(
            {
                "market": "JP",
                "ticker": ticker,
                "source_code": code,
                "session": day,
                "close_yen": close,
                "volume": volume,
                "price_basis": "unadjusted_daily_close",
                "source": "jquants.daily_bars",
                "received_at_utc": page.received_at.isoformat(),
                "response_body_sha256": hashlib.sha256(page.body).hexdigest(),
            },
        )
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if args[:1] == ["observe-close"]:
        return _observe_close(args[1:])
    return native_main(
        args,
        parser=build_parser(),
        owner_type=PriceL1,
        attempt_type=PriceAttempt,
        store_factory=Boto3R2Store,
        client_factory=JQuantsHTTP,
    )


if __name__ == "__main__":
    raise SystemExit(main())
