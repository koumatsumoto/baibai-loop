"""普通株主から見た報告CFの読み方。元の財務・業種・算術精度は書き換えない。"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from typing import Any

from baibai_engine.machine_analysis.models.market_context.sector_observation import (
    observed_sector_33,
    operating_cash_sector,
)

_LIMITS = {
    "銀行業": (
        "bank_funding_flows",
        (
            "預金と貸出は銀行の営業資金。営業CFや設備取得後CFの符号・対時価比は分配余力ではない。"
            "政策保有株の売却益・信用費用を分けた継続利益、当行に適用される資本指標"
            "（CET1・国内基準のコア資本等）の経営目標と必要資本、"
            "普通株の実分配と残りの配当権利を確認する。"
        ),
    ),
    "保険業": (
        "insurer_funding_flows",
        (
            "保険料・保険金と責任準備金の変動を普通株の分配余力にしない。"
            "保険・運用の継続利益、必要な支払余力資本と普通株への実分配を確認する。"
        ),
    ),
}
_OTHER_FINANCE = (
    "financing_business_review",
    (
        "顧客資金・貸付・リースなどの影響は事業構成で異なる。"
        "業態、必要資本、継続利益と普通株への実分配が分かるまで報告CFの符号を判断に使わない。"
    ),
)
_UNKNOWN = (
    "business_model_unverified",
    (
        "同社の業種を確認できない。事業資金と顧客資金、必要資本、普通株への分配を確かめるまで"
        "報告CFの符号を判断に使わない。"
    ),
)


@dataclass(frozen=True)
class CashFlowLimit:
    reason: str
    reading: str
    sector: str | None
    sector_date: str | None

    def explanation(self) -> dict[str, Any]:
        return {
            "reason": self.reason,
            "sector_33": self.sector,
            "master_snapshot_date": self.sector_date,
            "interpretation": self.reading,
        }


def cash_flow_limit(market: object, *, ticker: str, known_on: date) -> CashFlowLimit | None:
    """判断時点で取得済みの個社の業種だけを使い、価格日とは照合しない。"""
    sector, day = observed_sector_33(market, ticker=ticker, known_on=known_on)
    label = sector.replace("･", "・").replace("、", "・") if sector else None
    if operating_cash_sector(sector):
        return None
    reason, reading = (
        _OTHER_FINANCE
        if label in {"証券・商品先物取引業", "その他金融業"}
        else _LIMITS.get(label or "", _UNKNOWN)
    )
    return CashFlowLimit(reason, reading, sector, day)


def label_reported_cash(
    view: dict[str, Any],
    limit: CashFlowLimit,
    fields: Mapping[str, str],
) -> None:
    """判断用のcopyだけで比率と原表精度を同じ根拠に表示する。欠測/0も補作しない。"""
    if any(key in view for key in fields):
        view["reported_cash_flow_basis"] = {
            **limit.explanation(),
            **{out: view.pop(key) for key, out in fields.items() if key in view},
        }


GENERATED_CASH_FLOW_RATIOS = {
    "reported_annual_fcf_yield": "reported_annual_fcf_yield",
    "fcf_yield": "reported_cfo_less_capex_to_market_cap",
    "ttm_quality_fcf_yield": "reported_fcf_period_quality",
    "ocf_yield": "reported_cfo_to_market_cap",
    "ttm_quality_ocf_yield": "reported_ocf_period_quality",
    "pcfr": "reported_market_cap_to_cfo",
    "ttm_quality_pcfr": "reported_pcfr_period_quality",
}
