"""資産状況と約定履歴の表示契約。"""

from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class _MaterializedView(BaseModel):
    """Appの表示生成は既定値も省略せずに書く。入力時と配信時の必須項目は異なる。"""

    model_config = ConfigDict(json_schema_serialization_defaults_required=True)


class HoldingView(_MaterializedView):
    ticker: str
    company_name: str | None
    sector: str
    quantity: int
    quantity_unresolved: bool = Field(
        default=False,
        exclude_if=lambda value: value is False,
        description="保有中の分割・併合または売却単位を照合できず、数量・取得額は台帳記録のみ。",
    )
    deployed_cost_yen: int
    market_price_yen: str | None
    market_price_as_of: date | None
    market_value_yen: int | None
    unrealized_pnl_yen: int | None
    unrealized_pnl_pct: float | None


class ReservationView(_MaterializedView):
    reservation_id: str
    side: Literal["buy", "sell"]
    ticker: str
    company_name: str | None
    sector: str
    remaining_quantity: int
    price_guard_yen: str
    reserved_yen: int
    expires_at: datetime | None
    expiry_label: str | None
    route_label: str | None


class WarningView(_MaterializedView):
    code: str
    scope: str
    key: str
    actual_pct: float
    warning_pct: float
    overridden: bool


class PurchaseLotView(_MaterializedView):
    occurred_on: date
    price_yen: str
    quantity: str
    cost_yen: int
    converted: bool


class ExecutionView(_MaterializedView):
    ticker: str
    company_name: str | None
    side: Literal["buy", "sell"]
    occurred_on: date
    quantity: int
    price_yen: str
    gross_pnl_yen: int | None
    purchase_lots: list[PurchaseLotView]


class DashboardView(_MaterializedView):
    generated_at: datetime
    ledger_exists: bool
    ledger_error: str | None
    ledger_as_of: datetime | None
    valuation_error: str | None = Field(
        description="市場評価の読取失敗。台帳事実は保持し、株価等の欠測だけの場合はnull。"
    )
    holding_quantity_unresolved: bool = Field(
        description="保有中の株数変更を照合できず、全売却報告から残高を確定できない。"
    )
    valuation_as_of: date | None
    total_capital_yen: int | None
    available_cash_yen: int | None = Field(
        description="台帳上の未予約現金。売却代金は約定時にgrossで計上し、受渡済み資金や証券会社の発注可能額は表さない。"
    )
    reserved_cash_yen: int | None
    holdings_market_value_yen: int | None
    deployed_cost_yen: int | None
    unrealized_pnl_yen: int | None
    unrealized_pnl_pct: float | None
    realized_gross_pnl_yen: int | None
    cash_pct: float | None
    reserved_pct: float | None
    deployed_pct: float | None
    holdings: list[HoldingView]
    reservations: list[ReservationView]
    warnings: list[WarningView]
    executions: list[ExecutionView]
