"""Read one Japanese cash-equity close, from J-Quants or an already retained attempt."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from datetime import UTC, date, datetime
from math import isfinite
from pathlib import Path
from typing import Any

import requests

from baibai_engine.data_collection.providers.jquants.contracts import (
    JQuantsAcquisitionError,
    JQuantsPage,
    complete_request_with_records,
    page_records,
)
from baibai_engine.data_collection.providers.jquants.http import JQuantsHTTP
from baibai_engine.primitives.jquants_calendar import cash_equity_close_at
from baibai_engine.primitives.json import unique_json_object
from baibai_engine.primitives.stocks import normalize_ticker


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="baibai-jobs jquants-observe-close",
        description=(
            "Read one J-Quants row after the scheduled close. Does not retain a new body "
            "or establish listing class, screening adoption, or a trade."
        ),
    )
    parser.add_argument(
        "--ticker", type=normalize_ticker, required=True, help="four-character JP code"
    )
    parser.add_argument(
        "--session", type=date.fromisoformat, required=True, help="JPX session date (YYYY-MM-DD)"
    )
    parser.add_argument(
        "--retained-attempt",
        nargs=2,
        metavar=("FILE", "SHA256"),
        help="read the existing full-day attempt with this pinned SHA-256, without network",
    )
    return parser


def _live_row(ticker: str, day: str, target: datetime) -> tuple[JQuantsPage, dict[str, Any]]:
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
    return page, _exact_row(rows, ticker + "0", (day,))


def _exact_row(rows: list[dict[str, Any]], code: str, dates: tuple[str, ...]) -> dict[str, Any]:
    if not rows:
        raise JQuantsAcquisitionError("J-Quants returned no row for the requested session")
    if len(rows) != 1 or rows[0].get("Date") not in dates or rows[0].get("Code") != code:
        raise JQuantsAcquisitionError("J-Quants response lacks one exact requested row")
    return rows[0]


def _retained_row(
    path: Path, pinned_sha256: str, ticker: str, session: date
) -> tuple[JQuantsPage, dict[str, Any], datetime]:
    from baibai_engine.data_collection.providers.jquants.full_day_native import (
        complete_full_day_content,
    )
    from baibai_engine.data_collection.providers.jquants.price_native import (
        FixedPriceL1,
        PriceAttempt,
    )

    try:
        raw = path.read_bytes()
        if hashlib.sha256(raw).hexdigest() != pinned_sha256:
            raise JQuantsAcquisitionError("retained attempt does not match its pinned SHA-256")
        attempt = PriceAttempt.from_value(json.loads(raw, object_pairs_hook=unique_json_object))
    except (OSError, KeyError, TypeError, ValueError) as error:
        raise JQuantsAcquisitionError("unable to read the retained J-Quants attempt") from error
    wrong_scope = (
        "retained J-Quants file is not a successful full-day attempt for the requested session"
    )
    if attempt.day != session or attempt.failure is not None:
        raise JQuantsAcquisitionError(wrong_scope)
    try:
        _, (request, rows, _) = complete_full_day_content(attempt, FixedPriceL1.contract)
    except ValueError as error:
        raise JQuantsAcquisitionError(wrong_scope) from error
    if not attempt.started_after_close:
        raise JQuantsAcquisitionError(wrong_scope)
    code = ticker + "0"
    day = session.isoformat()
    # The native price projection also accepts this exact midnight representation.
    row = _exact_row([r for r in rows if r.get("Code") == code], code, (day, day + "T00:00:00"))
    # The requested row is unique across the complete chain. The receipt of the
    # containing page can precede completion of the full request.
    page = (
        request.pages[0]
        if len(request.pages) == 1
        else next(p for p in request.pages if any(r.get("Code") == code for r in page_records(p)))
    )
    return page, row, request.received_at


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    target = cash_equity_close_at(args.session)
    if datetime.now(UTC) < target:
        parser.error("requested session has not reached the scheduled close")
    day, ticker = args.session.isoformat(), args.ticker
    trace: dict[str, str] = {}
    try:
        if args.retained_attempt is None:
            page, row = _live_row(ticker, day, target)
        else:
            path, pin = args.retained_attempt
            page, row, completed = _retained_row(Path(path), pin, ticker, args.session)
            trace = {
                "retained_attempt_sha256": pin,
                "request_completed_at_utc": completed.isoformat(),
            }
        close, volume = row.get("C"), row.get("Vo")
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
                "source_code": ticker + "0",
                "session": day,
                "close_yen": close,
                "volume": volume,
                "price_basis": "unadjusted_daily_close",
                "source": "jquants.daily_bars",
                "received_at_utc": page.received_at.isoformat(),
                "response_body_sha256": hashlib.sha256(page.body).hexdigest(),
                **trace,
            },
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
