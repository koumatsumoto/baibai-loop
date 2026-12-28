"""Read Japanese cash-equity closes from J-Quants or one retained attempt."""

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
from baibai_engine.machine_analysis.observations.prices.price_models import (
    jquants_positive_number,
    jquants_session_range,
)
from baibai_engine.primitives.jquants_calendar import cash_equity_close_at
from baibai_engine.primitives.json import unique_json_object
from baibai_engine.primitives.stocks import normalize_ticker


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="baibai-jobs jquants-observe-close",
        description=(
            "Read J-Quants rows after the scheduled close. Does not retain a new body "
            "or establish listing class, screening adoption, or a trade."
        ),
    )
    parser.add_argument(
        "--ticker",
        action="append",
        type=normalize_ticker,
        required=True,
        help="four-character JP code; repeat only with one retained full-day attempt",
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


def _retained_rows(
    path: Path, pinned_sha256: str, tickers: list[str], session: date
) -> tuple[dict[str, tuple[dict[str, Any], datetime, str]], datetime]:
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
    day = session.isoformat()
    requested = {ticker + "0": ticker for ticker in tickers}
    matches: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        code = row.get("Code")
        if isinstance(code, str) and code in requested:
            matches.setdefault(code, []).append(row)
    # Any ambiguous requested row invalidates the evidence, even in a batch.
    exact = {
        code: _exact_row(items, code, (day, day + "T00:00:00")) for code, items in matches.items()
    }
    retained: dict[str, tuple[dict[str, Any], datetime, str]] = {}
    for page in request.pages:
        # Every matched row is unique across the complete chain. Hash its
        # containing page once, retaining the distinct final request clock.
        codes = (
            list(exact)
            if len(request.pages) == 1
            else [
                code
                for row in page_records(page)
                if isinstance(code := row.get("Code"), str) and code in exact
            ]
        )
        if codes:
            digest = hashlib.sha256(page.body).hexdigest()
            for code in codes:
                retained[requested[code]] = (exact[code], page.received_at, digest)
    return retained, request.received_at


def _quote(
    ticker: str,
    day: str,
    row: dict[str, Any],
    received_at: datetime,
    body_sha256: str,
    trace: dict[str, str],
) -> dict[str, object] | None:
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
        return None
    bounds = jquants_session_range(close, low=row.get("L"), high=row.get("H"))
    session_range = (
        {"session_low_yen": bounds[0], "session_high_yen": bounds[1]} if bounds is not None else {}
    )
    opening = jquants_positive_number(row.get("O"))
    lower = jquants_positive_number(row.get("L"))
    upper = jquants_positive_number(row.get("H"))
    if opening is not None and (
        (lower is not None and opening < lower) or (upper is not None and opening > upper)
    ):
        opening = None
    # Keep each reported field independent. A daily adjustment factor is not a
    # cumulative C/AdjC ratio or a share-unit conversion; do not derive either.
    reported = {
        "open_yen": opening,
        "turnover_value_yen": jquants_positive_number(row.get("Va")),
        "adjustment_factor": jquants_positive_number(row.get("AdjFactor")),
        "provider_adjusted_close_yen": jquants_positive_number(row.get("AdjC")),
    }
    return {
        "market": "JP",
        "ticker": ticker,
        "source_code": ticker + "0",
        "session": day,
        "close_yen": close,
        "volume": volume,
        **session_range,
        **{key: value for key, value in reported.items() if value is not None},
        "price_basis": "unadjusted_daily_close",
        "source": "jquants.daily_bars",
        "received_at_utc": received_at.isoformat(),
        "response_body_sha256": body_sha256,
        **trace,
    }


def _retained_quotes(
    path: Path, pin: str, tickers: list[str], session: date
) -> dict[str, object] | None:
    retained, completed = _retained_rows(path, pin, tickers, session)
    trace = {
        "retained_attempt_sha256": pin,
        "request_completed_at_utc": completed.isoformat(),
    }
    day = session.isoformat()
    if len(tickers) == 1:
        ticker = tickers[0]
        item = retained.get(ticker)
        if item is None:
            raise JQuantsAcquisitionError("J-Quants returned no row for the requested session")
        return _quote(ticker, day, *item, trace)
    observations = []
    for ticker in tickers:
        item = retained.get(ticker)
        quote = _quote(ticker, day, *item, trace) if item is not None else None
        observation: dict[str, object] = {"ticker": ticker, "quote": quote}
        if quote is None:
            observation["reason"] = (
                "no_requested_row" if item is None else "no_usable_close_and_volume"
            )
        observations.append(observation)
    return {"market": "JP", "session": day, **trace, "observations": observations}


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    tickers = args.ticker
    if len(set(tickers)) != len(tickers):
        parser.error("duplicate observation ticker")
    if len(tickers) > 1 and args.retained_attempt is None:
        parser.error("multiple tickers require --retained-attempt")
    target = cash_equity_close_at(args.session)
    if datetime.now(UTC) < target:
        parser.error("requested session has not reached the scheduled close")
    try:
        if args.retained_attempt is None:
            ticker, day = tickers[0], args.session.isoformat()
            page, row = _live_row(ticker, day, target)
            result = _quote(
                ticker, day, row, page.received_at, hashlib.sha256(page.body).hexdigest(), {}
            )
        else:
            path, pin = args.retained_attempt
            result = _retained_quotes(Path(path), pin, tickers, args.session)
        if result is None:
            raise JQuantsAcquisitionError("J-Quants row has no usable close and volume")
    except JQuantsAcquisitionError as error:
        print(f"jquants-observe-close: {error}", file=sys.stderr)
        return 1
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
