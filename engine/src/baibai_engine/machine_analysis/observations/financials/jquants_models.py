"""J-Quants財務文書の純粋な投影型。取得・保存・期間選択を行わない。"""

from __future__ import annotations

from datetime import date

from pydantic import ConfigDict
from pydantic.dataclasses import dataclass

from baibai_engine.machine_analysis.observations.financials.forecast_units import (
    ForecastDividendSplitBasis,
    ForecastEpsSplitBasis,
)
from baibai_engine.machine_analysis.observations.scalars import JpTicker, ObservedFloat

_MODEL_CONFIG = ConfigDict(strict=True, arbitrary_types_allowed=False)


@dataclass(frozen=True, slots=True, config=_MODEL_CONFIG)
class JQuantsFinancialSummary:
    """財務文書の読取・計算用投影。保存された原本そのものではない。

    実績の数値と、対象日・期間・basisを解決した会社予想を区別する。

    `cumulative_eps`は開示期間の累計EPSであり、TTM合成済みの値ではない。
    このEPS自体を足し引きしてTTM合成しない。
    `shares_outstanding`は自己株式を含む発行済株式総数である。
    計算基準はdocs/reference/model-observations.mdの
    「開示と会計比較」「資本・価格・配当の単位」に従う。
    """

    ticker: JpTicker
    disclosed_at: date
    forecast_eps: ObservedFloat | None = None
    cumulative_eps: ObservedFloat | None = None
    bps: ObservedFloat | None = None
    shares_outstanding: ObservedFloat | None = None
    sales: ObservedFloat | None = None
    cfo: ObservedFloat | None = None
    cash_eq: ObservedFloat | None = None
    total_assets: ObservedFloat | None = None
    equity: ObservedFloat | None = None
    operating_profit: ObservedFloat | None = None
    ordinary_profit: ObservedFloat | None = None
    profit: ObservedFloat | None = None
    # 当期と翌期を混ぜないよう、予想純利益・経常利益は予想EPSと同じ期間でそろえる。
    forecast_profit: ObservedFloat | None = None
    forecast_ordinary_profit: ObservedFloat | None = None
    fiscal_period: str | None = None
    fiscal_year_end: date | None = None
    period_start: date | None = None
    period_end: date | None = None
    dps_actual_annual: ObservedFloat | None = None
    dps_forecast_annual: ObservedFloat | None = None
    # 期末自己株式数。企業財務モデルの時価総額は株価と自己株控除後の株数の積。
    # 発行済総数のままでは自己株式の分だけ過大になる。
    treasury_shares: ObservedFloat | None = None
    # 開示された自己資本比率。`equity` は非支配株主持分を含む純資産なので、`equity / total_assets`
    # は自己資本比率にならない。導出でなく開示値を持つのは、自己資本を別途持たずに済むため。
    equity_to_asset_ratio: ObservedFloat | None = None
    # 原本の配当明細と年間総額 (円)。会社側の分割調整の有無はこのfieldだけでは特定できず、
    # 四半期末を基準日と仮定して換算しない。年間総額 / 期末株数も、期中の株数変化があれば
    # 支払別DPSと一致しない。再分析用の原値として保持する。
    dividend_q1: ObservedFloat | None = None
    dividend_interim: ObservedFloat | None = None
    dividend_q3: ObservedFloat | None = None
    dividend_year_end: ObservedFloat | None = None
    dividend_total_annual: ObservedFloat | None = None
    # 提出者がEPS計算に用いる期中平均株式数。期末の発行済・自己株式数とは異なる観測。
    average_shares: ObservedFloat | None = None

    # Source-document identity is independent of accounting-period identity.
    # A combined L2 observation may have no single source record; its contributing
    # forecast records remain in forecast_field_sources / forecast_source_documents.
    disclosure_number: str | None = None
    disclosed_time: str | None = None
    document_type: str | None = None
    document_payload: str | None = None
    forecast_period_start: date | None = None
    forecast_period_end: date | None = None
    forecast_basis: str | None = None
    forecast_target_basis: str | None = None
    unresolved_actual_fields: tuple[str, ...] = ()
    forecast_source_documents: tuple[str, ...] = ()
    forecast_field_sources: tuple[tuple[str, tuple[str, ...]], ...] = ()
    forecast_scope_conflict_sources: tuple[str, ...] = ()
    forecast_pdf_sha256: str | None = None
    forecast_pdf_kind: str | None = None
    forecast_pdf_conflict: bool = False
    forecast_eps_split_basis: ForecastEpsSplitBasis | None = None
    forecast_bounds: tuple[tuple[str, float, float], ...] = ()
    forecast_status: str = "not_applicable"
    dividend_forecast_status: str = "not_applicable"
    dividend_forecast_split_basis: ForecastDividendSplitBasis | None = None
    dividend_forecast_pdf_sha256: str | None = None
