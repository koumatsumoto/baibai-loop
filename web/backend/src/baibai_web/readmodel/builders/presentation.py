"""保有の表示と日付・比率の変換。"""

from datetime import date, datetime, timedelta

from baibai_engine.portfolio.ledger.events import (
    ExecutionHistoryEntry,
    HoldingSnapshot,
    ValuationYen,
    round_valuation_yen,
)
from baibai_engine.primitives.time import JST as _JST
from baibai_web.readmodel.models import ExecutionView, HoldingView, PurchaseLotView


def reservation_last_valid_day(expires_at: datetime) -> date:
    """Display an exclusive reservation deadline on its last valid JST day."""
    return (expires_at.astimezone(_JST) - timedelta(microseconds=1)).date()


def holding_view(holding: HoldingSnapshot, *, security_name: str | None) -> HoldingView:
    value = holding.market_value_yen
    displayed_value = round_valuation_yen(value)
    return HoldingView(
        ticker=holding.ticker,
        company_name=security_name,
        sector=holding.sector,
        quantity=holding.quantity,
        quantity_unresolved=holding.quantity_unresolved,
        deployed_cost_yen=holding.deployed_cost_yen,
        market_price_yen=None
        if holding.market_price_yen is None
        else str(holding.market_price_yen),
        market_price_as_of=holding.market_price_as_of,
        market_value_yen=displayed_value,
        unrealized_pnl_yen=None
        if displayed_value is None
        else displayed_value - holding.deployed_cost_yen,
        unrealized_pnl_pct=percentage(
            None if value is None else value - holding.deployed_cost_yen,
            holding.deployed_cost_yen,
            digits=None,
        ),
    )


def percentage(
    numerator: ValuationYen | None, denominator: ValuationYen | None, *, digits: int | None
) -> float | None:
    if numerator is None or denominator is None or denominator == 0:
        return None
    if digits is None:
        # Avoid losing an exact half-step before the one-decimal P&L formatter.
        return float(numerator * 100 / denominator)
    return round(float(numerator / denominator * 100), digits)


def execution_view(
    execution: ExecutionHistoryEntry, *, security_name: str | None, basis_unresolved: bool
) -> ExecutionView:
    event = execution.event
    return ExecutionView(
        ticker=event.ticker,
        company_name=security_name,
        side=event.side,
        occurred_on=event.occurred_on or event.occurred_at.astimezone(_JST).date(),
        quantity=event.quantity,
        price_yen=format(event.price_yen, "f"),
        gross_pnl_yen=None if basis_unresolved else execution.gross_pnl_yen,
        purchase_lots=[]
        if basis_unresolved
        else [
            PurchaseLotView(
                occurred_on=lot.purchase.occurred_on
                or lot.purchase.occurred_at.astimezone(_JST).date(),
                price_yen=format(lot.purchase.price_yen, "f"),
                quantity=str(lot.quantity),
                cost_yen=lot.cost_yen,
                converted=lot.converted,
            )
            for lot in execution.purchase_lots
        ],
    )
