"""資産・損益・保有からdashboardを組み立てる。"""

from __future__ import annotations

import sqlite3
from datetime import datetime

from baibai_engine.portfolio.ledger.events import reservation_last_valid_day, round_valuation_yen
from baibai_engine.primitives.time import JST
from baibai_web.readmodel.builders.presentation import (
    execution_view,
    holding_view,
    percentage,
)
from baibai_web.readmodel.models import (
    DashboardView,
    ReservationView,
    WarningView,
)
from baibai_web.sources.protocols import (
    LedgerSource,
    MarketSource,
)


def build_dashboard(
    ledger: LedgerSource,
    market: MarketSource,
) -> DashboardView:
    """Build the app's first view without performing storage I/O directly."""

    now = datetime.now(JST)

    try:
        portfolio = ledger.snapshot(now=now)
    except (OSError, ValueError, RuntimeError, sqlite3.Error):
        # Reader diagnostics can contain private paths, SQL or stored ledger payloads.
        return _empty_dashboard(
            generated_at=now,
            ledger_exists=True,
            ledger_error="保存済み台帳を読み取れません。",
        )
    if portfolio is None:
        return _empty_dashboard(
            generated_at=now,
            ledger_exists=False,
            ledger_error=None,
        )

    snapshot = portfolio.snapshot
    ticks = tuple(
        dict.fromkeys(
            [holding.ticker for holding in snapshot.holdings]
            + [entry.event.ticker for entry in portfolio.executions]
            + [reservation.ticker for reservation in snapshot.active_reservations]
        )
    )
    security_names = market.security_names(at=now, tickers=ticks) if ticks else {}
    holdings = [
        holding_view(
            holding,
            security_name=security_names.get(holding.ticker),
        )
        for holding in sorted(
            snapshot.holdings,
            key=lambda item: (item.market_value_yen is not None, item.market_value_yen or 0),
            reverse=True,
        )
    ]
    reservations = [
        ReservationView(
            reservation_id=item.reservation_id,
            side=item.side,
            ticker=item.ticker,
            company_name=security_names.get(item.ticker),
            sector=item.sector,
            remaining_quantity=item.remaining_quantity,
            price_guard_yen=str(item.price_guard_yen),
            reserved_yen=item.reserved_yen,
            expires_at=item.expires_at,
            # A relative broker label loses its meaning once the known deadline has elapsed.
            expiry_label=(
                reservation_last_valid_day(item.expires_at).isoformat()
                if item.expires_at is not None
                and (
                    item.expiry_label is None
                    or (item.expires_at <= now and item.expiry_label in ("今週中", "本日中"))
                )
                else item.expiry_label
            ),
            route_label=item.route_label,
        )
        for item in snapshot.active_reservations
    ]
    reservations.sort(key=lambda item: (item.expires_at is None, item.expires_at))
    total = snapshot.total_capital_yen
    warnings = []
    for item in snapshot.warnings:
        # Warnings already use the unrounded ratio for policy. Round the exact
        # same exposure/total once using the portfolio display's ratio owner.
        actual_pct = percentage(item.exposure_yen, total, digits=1)
        assert actual_pct is not None  # A warning is generated only with positive known capital.
        warnings.append(
            WarningView(
                code=item.code,
                scope=item.scope,
                key=item.key,
                actual_pct=actual_pct,
                warning_pct=item.warning_pct,
                overridden=item.overridden,
            )
        )
    holdings_market_value = snapshot.holdings_market_value_yen
    displayed_holdings_value = round_valuation_yen(holdings_market_value)
    deployed_cost = snapshot.deployed_cost_yen
    available_cash = snapshot.available_cash_yen
    reserved_cash = snapshot.reserved_cash_yen
    valuation_as_of = (
        None
        if any(item.market_price_as_of is None for item in holdings)
        else min(
            (item.market_price_as_of for item in holdings if item.market_price_as_of is not None),
            default=None,
        )
    )
    return DashboardView(
        generated_at=now,
        ledger_exists=True,
        ledger_error=None,
        ledger_as_of=snapshot.ledger_as_of,
        valuation_error=portfolio.valuation_error,
        holding_quantity_unresolved=portfolio.holding_quantity_unresolved,
        valuation_as_of=valuation_as_of,
        total_capital_yen=round_valuation_yen(total),
        available_cash_yen=available_cash,
        reserved_cash_yen=reserved_cash,
        holdings_market_value_yen=displayed_holdings_value,
        deployed_cost_yen=deployed_cost,
        unrealized_pnl_yen=(
            None if displayed_holdings_value is None else displayed_holdings_value - deployed_cost
        ),
        # Keep the sub-yen mark and let the display round the final ratio once.
        unrealized_pnl_pct=percentage(
            None if holdings_market_value is None else holdings_market_value - deployed_cost,
            deployed_cost,
            digits=None,
        ),
        realized_gross_pnl_yen=snapshot.realized_gross_pnl_yen,
        cash_pct=percentage(available_cash, total, digits=1),
        reserved_pct=percentage(reserved_cash, total, digits=1),
        deployed_pct=percentage(holdings_market_value, total, digits=1),
        holdings=holdings,
        reservations=reservations,
        warnings=warnings,
        executions=[
            execution_view(
                entry,
                security_name=security_names.get(entry.event.ticker),
                basis_unresolved=entry.event.execution_id in portfolio.unresolved_sale_ids,
            )
            for entry in reversed(portfolio.executions)
        ],
    )


def _empty_dashboard(
    *,
    generated_at: datetime,
    ledger_exists: bool,
    ledger_error: str | None,
) -> DashboardView:
    return DashboardView(
        generated_at=generated_at,
        ledger_exists=ledger_exists,
        ledger_error=ledger_error,
        ledger_as_of=None,
        valuation_error=None,
        holding_quantity_unresolved=False,
        valuation_as_of=None,
        total_capital_yen=None,
        available_cash_yen=None,
        reserved_cash_yen=None,
        holdings_market_value_yen=None,
        deployed_cost_yen=None,
        unrealized_pnl_yen=None,
        unrealized_pnl_pct=None,
        realized_gross_pnl_yen=None,
        cash_pct=None,
        reserved_pct=None,
        deployed_pct=None,
        holdings=[],
        reservations=[],
        warnings=[],
        executions=[],
    )
