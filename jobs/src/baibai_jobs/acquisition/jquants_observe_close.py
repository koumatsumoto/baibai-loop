"""Observe one Japanese cash-equity close without retaining it."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from datetime import UTC, date, datetime
from math import isfinite

import requests

from baibai_engine.data_collection.providers.jquants.contracts import (
    JQuantsAcquisitionError,
    complete_request_with_records,
)
from baibai_engine.data_collection.providers.jquants.http import JQuantsHTTP
from baibai_engine.primitives.jquants_calendar import cash_equity_close_at
from baibai_engine.primitives.stocks import normalize_ticker


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="baibai-jobs jquants-observe-close",
        description=(
            "Read one J-Quants row once after the scheduled close. "
            "Does not retain the body or establish listing class, screening adoption, or a trade."
        ),
    )
    parser.add_argument(
        "--ticker", type=normalize_ticker, required=True, help="four-character JP code"
    )
    parser.add_argument(
        "--session", type=date.fromisoformat, required=True, help="JPX session date (YYYY-MM-DD)"
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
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
        print(f"jquants-observe-close: {error}", file=sys.stderr)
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


if __name__ == "__main__":
    raise SystemExit(main())
