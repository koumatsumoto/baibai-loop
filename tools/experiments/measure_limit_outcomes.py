"""Describe recorded buy-order outcomes without inferring fills or policy effects.

台帳上の買付予約・約定・解放と、失効した注文の日足安値と指値の差を集計する。
前日終値固定の旧ルールやProposalの承認を参照IDだけから推定しない。
価格差は実現できた利益・因果効果ではなく、価格basisを確認できる場合の記述統計。
失効後の最高値を逸失利益へ置き換えず、経済成果は同じ資金・終期の別比較で扱う。
read-only。asofはJST日付で、ledgerとmarket storeを書き換えない。
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from math import isfinite
from pathlib import Path
from statistics import median
from typing import TextIO

import yaml

from baibai_engine.portfolio.holdings.market_observations import market_basis_is_confirmed
from baibai_engine.portfolio.ledger.events import (
    ExecutionEvent,
    ReleaseEvent,
    ReservationEvent,
)
from baibai_engine.portfolio.ledger.store import LedgerStoreService
from baibai_engine.primitives.time import JST
from baibai_engine.storage.paths import APPLICATION_DB_PATH, MARKET_DB_PATH
from baibai_engine.storage.sqlite.read import connect_read_only
from baibai_engine.storage.sqlite.source_cache.schema import validate_current_schema


class LimitOutcomeMeasurementError(ValueError):
    """Raised when the stores cannot support a truthful order-by-order view."""


@dataclass(frozen=True, slots=True, kw_only=True)
class OrderOutcome:
    reservation_id: str
    ticker: str
    placed_on: date
    limit_yen: Decimal
    quantity: int
    outcome: str
    filled_quantity: int
    remaining_quantity: int
    release_reason: str | None
    decision_reference: str | None
    window_end: date | None
    window_low_yen: float | None
    distance_to_limit_pct: float | None
    price_comparison_unavailable_reason: str | None = None


def _order_lows(
    connection: sqlite3.Connection, ticker: str, start: date, end: date
) -> list[tuple[date, float]]:
    rows = connection.execute(
        "SELECT traded_at, low FROM jquants_daily_bars "
        "WHERE ticker = ? AND traded_at BETWEEN ? AND ? "
        "AND low IS NOT NULL ORDER BY traded_at",
        (ticker, start.isoformat(), end.isoformat()),
    ).fetchall()
    values = [(date.fromisoformat(str(row[0])), float(row[1])) for row in rows]
    if any(not isfinite(low) or low <= 0 for _, low in values):
        raise LimitOutcomeMeasurementError("invalid observed order-window price")
    return values


def _pct(numerator: Decimal | float, denominator: Decimal | float) -> float:
    return round((float(numerator) / float(denominator) - 1.0) * 100, 2)


def build_limit_outcomes(*, app_db: Path, market_db: Path, asof: date) -> dict[str, object]:
    ledger = LedgerStoreService(app_db).load()
    if not market_db.exists():
        raise LimitOutcomeMeasurementError(f"market store is unavailable: {market_db}")

    reservations: dict[str, ReservationEvent] = {}
    releases: dict[str, ReleaseEvent] = {}
    fills: dict[str, list[ExecutionEvent]] = {}
    for event in ledger.events:
        if event.occurred_at.astimezone(JST).date() > asof:
            continue
        if isinstance(event, ReservationEvent) and event.side == "buy":
            reservations[event.reservation_id] = event
        elif isinstance(event, ReleaseEvent):
            releases[event.reservation_id] = event
        elif isinstance(event, ExecutionEvent) and event.reservation_id is not None:
            fills.setdefault(event.reservation_id, []).append(event)

    connection = connect_read_only(market_db)
    try:
        connection.execute("BEGIN")
        validate_current_schema(connection)
        outcomes = [
            _order_outcome(
                connection,
                market_db=market_db,
                reservation=reservation,
                release=releases.get(reservation_id),
                fills=fills.get(reservation_id, []),
                asof=asof,
            )
            for reservation_id, reservation in sorted(
                reservations.items(), key=lambda item: item[1].occurred_at
            )
        ]
    finally:
        connection.close()

    # 参照IDの有無を分けるだけで、Proposal由来や承認済みとは推定しない。
    decision_bound = [item for item in outcomes if item.decision_reference is not None]
    return {
        "kind": "limit-outcome-aggregate",
        "asof": asof.isoformat(),
        "scope": "buy_reservations",
        "interpretation": (
            "報告済み注文状態とJSTの日足安値の記述統計。観測期間は報告された失効日と"
            "記録された期限日の早い方まで（期限不明なら報告された失効日まで）、両端の日を含む。"
            "日足安値には発注前や期限後の同日価格も入り得るため、注文有効時間内の"
            "値動きや約定可能性を証明せず、未観測の価格や約定を補わない。"
            "失効後の最高値・逸失利益・投資成績・指値方針の因果効果は測定しない。"
            "参照IDがあるだけでProposalの承認や特定の注文規律に従ったとはみなさない。"
        ),
        "ledger_as_of": ledger.as_of.isoformat(),
        "orders": [_order_payload(item) for item in outcomes],
        "summary": {
            "all_ledger_orders": _summarize(outcomes),
            "decision_bound_orders": _summarize(decision_bound),
        },
    }


def _summarize(outcomes: Sequence[OrderOutcome]) -> dict[str, object]:
    filled = [item for item in outcomes if item.outcome == "filled"]
    unfilled = [item for item in outcomes if item.outcome == "expired"]
    distances = [
        item.distance_to_limit_pct for item in unfilled if item.distance_to_limit_pct is not None
    ]
    decided = len(filled) + len(unfilled)
    return {
        "orders": len(outcomes),
        "filled": len(filled),
        "expired": len(unfilled),
        "cancelled": sum(item.outcome == "cancelled" for item in outcomes),
        "broker_rejected": sum(item.outcome == "broker_rejected" for item in outcomes),
        "decision_changed": sum(item.outcome == "decision_changed" for item in outcomes),
        "still_open": sum(item.outcome in {"open", "partially_filled"} for item in outcomes),
        "partially_filled_open": sum(item.outcome == "partially_filled" for item in outcomes),
        "decided_orders": decided,
        "full_fill_rate_pct": None if not decided else round(len(filled) / decided * 100, 1),
        "median_low_above_limit_pct": None if not distances else round(median(distances), 2),
        "price_incomparable_orders": sum(
            item.price_comparison_unavailable_reason is not None for item in unfilled
        ),
    }


def _order_outcome(
    connection: sqlite3.Connection,
    *,
    market_db: Path,
    reservation: ReservationEvent,
    release: ReleaseEvent | None,
    fills: Sequence[ExecutionEvent],
    asof: date,
) -> OrderOutcome:
    placed_on = reservation.occurred_at.astimezone(JST).date()
    filled_quantity = sum(fill.quantity for fill in fills)
    unfilled_quantity = reservation.quantity - filled_quantity
    outcome = (
        release.reason
        if release is not None
        else "filled"
        if unfilled_quantity == 0
        else "partially_filled"
        if filled_quantity
        else "open"
    )
    remaining_quantity = unfilled_quantity if release is None else 0
    if outcome != "expired":
        window_end = (
            release.occurred_at.astimezone(JST).date()
            if release is not None
            else max(fill.occurred_at.astimezone(JST).date() for fill in fills)
            if outcome == "filled"
            else None
        )
        return OrderOutcome(
            reservation_id=reservation.reservation_id,
            ticker=reservation.ticker,
            placed_on=placed_on,
            limit_yen=reservation.price_guard_yen,
            quantity=reservation.quantity,
            outcome=outcome,
            filled_quantity=filled_quantity,
            remaining_quantity=remaining_quantity,
            release_reason=release.reason if release is not None else None,
            decision_reference=reservation.decision_reference,
            window_end=window_end,
            window_low_yen=None,
            distance_to_limit_pct=None,
        )
    assert release is not None
    window_end = min(release.occurred_at.astimezone(JST).date(), asof)
    if reservation.expires_at is not None:
        # 遅れて記帳した解放やcash拘束の終了は、注文期限を延ばさない。
        window_end = min(window_end, reservation.expires_at.astimezone(JST).date())
    lows = _order_lows(connection, reservation.ticker, placed_on, window_end)
    unavailable_reason = None
    if not lows:
        unavailable_reason = "order_window_low_unobserved"
    elif not market_basis_is_confirmed(
        basis="price",
        sqlite_path=market_db,
        ticker=reservation.ticker,
        from_date=placed_on,
        through_date=lows[-1][0],
        connection=connection,
    ):
        unavailable_reason = "price_basis_unconfirmed"
    window_low = None if unavailable_reason else min(low for _, low in lows)
    return OrderOutcome(
        reservation_id=reservation.reservation_id,
        ticker=reservation.ticker,
        placed_on=placed_on,
        limit_yen=reservation.price_guard_yen,
        quantity=reservation.quantity,
        outcome="expired",
        price_comparison_unavailable_reason=unavailable_reason,
        filled_quantity=filled_quantity,
        remaining_quantity=0,
        release_reason=release.reason,
        decision_reference=reservation.decision_reference,
        window_end=window_end,
        window_low_yen=window_low,
        # 観測安値と指値の差。日中の順序・注文queue・実際の約定可能性は推定しない。
        distance_to_limit_pct=(
            None if window_low is None else _pct(window_low, reservation.price_guard_yen)
        ),
    )


def _order_payload(item: OrderOutcome) -> dict[str, object]:
    return {
        "reservation_id": item.reservation_id,
        "ticker": item.ticker,
        "placed_on": item.placed_on.isoformat(),
        "limit_yen": float(item.limit_yen),
        "quantity": item.quantity,
        "outcome": item.outcome,
        "filled_quantity": item.filled_quantity,
        "unfilled_quantity": item.quantity - item.filled_quantity,
        "remaining_quantity": item.remaining_quantity,
        "filled_quantity_pct": round(item.filled_quantity / item.quantity * 100, 1),
        "release_reason": item.release_reason,
        "decision_reference": item.decision_reference,
        "window_end": None if item.window_end is None else item.window_end.isoformat(),
        "window_low_yen": item.window_low_yen,
        "distance_to_limit_pct": item.distance_to_limit_pct,
        "price_comparison_unavailable_reason": item.price_comparison_unavailable_reason,
    }


def _parse_date(value: str) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("must be an ISO date") from error


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m tools.experiments.measure_limit_outcomes",
        description=(
            "Describe reported buy-order states and observed price differences. "
            "Read-only: never infers a fill and never writes canonical records."
        ),
    )
    parser.add_argument("--db", type=Path, default=APPLICATION_DB_PATH)
    parser.add_argument("--sqlite-path", type=Path, default=MARKET_DB_PATH)
    parser.add_argument(
        "--asof",
        type=_parse_date,
        required=True,
        help="inclusive observation cutoff for ledger events and market bars",
    )
    parser.add_argument(
        "--out", type=Path, help="new report path; existing files are never overwritten"
    )
    return parser


def main(argv: Sequence[str] | None = None, *, stdout: TextIO | None = None) -> int:
    args = build_parser().parse_args(argv)

    try:
        payload = build_limit_outcomes(app_db=args.db, market_db=args.sqlite_path, asof=args.asof)
    except (OSError, ValueError, RuntimeError, sqlite3.Error) as error:
        # Validation and store errors can embed private ledger values or paths.
        print(f"error: limit outcome measurement failed ({type(error).__name__})", file=sys.stderr)
        return 1
    text = yaml.safe_dump(payload, allow_unicode=True, sort_keys=False)
    try:
        if args.out is not None:
            # A report destination must not truncate an input store, including aliases.
            with args.out.open("x", encoding="utf-8") as output:
                output.write(text)
        else:
            print(text, file=stdout or sys.stdout, end="")
    except OSError as error:
        print(f"error: limit outcome report write failed ({type(error).__name__})", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
