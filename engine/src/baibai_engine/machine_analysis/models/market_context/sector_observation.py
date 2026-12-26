"""保存した個社の業種と、報告営業CFを通常事業として読める範囲。"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date

# 業種不明を「非金融」と扱わない。J-QuantsのS33Nmには半角の中点もある。
_OPERATING_SECTORS = frozenset(
    [
        "水産・農林業",
        "鉱業",
        "建設業",
        "食料品",
        "繊維製品",
        "パルプ・紙",
        "化学",
        "医薬品",
        "石油・石炭製品",
        "ゴム製品",
        "ガラス・土石製品",
        "鉄鋼",
        "非鉄金属",
        "金属製品",
        "機械",
        "電気機器",
        "輸送用機器",
        "精密機器",
        "その他製品",
        "電気・ガス業",
        "陸運業",
        "海運業",
        "空運業",
        "倉庫・運輸関連業",
        "情報・通信業",
        "卸売業",
        "小売業",
        "不動産業",
        "サービス業",
    ]
)


def observed_sector_33(
    market: object, *, ticker: str, known_on: date
) -> tuple[str | None, str | None]:
    """同じ発行体かつ調査基準日までに記録された業種だけを返す。"""
    master = market.get("master") if isinstance(market, Mapping) else None
    sector = day = None
    if (
        isinstance(market, Mapping)
        and market.get("ticker", ticker) == ticker
        and isinstance(master, Mapping)
        and master.get("ticker", ticker) == ticker
    ):
        stamp, raw = master.get("snapshot_date"), master.get("sector_33")
        if isinstance(stamp, str) and isinstance(raw, str):
            try:
                measured = date.fromisoformat(stamp)
            except ValueError:
                pass
            else:
                if measured <= known_on and raw.strip():
                    sector, day = raw.strip(), measured.isoformat()
    return sector, day


def operating_cash_sector(sector: str | None) -> bool:
    """通常営業CFの問いに使える業種。未確認と金融業を代用しない。"""
    label = sector.replace("･", "・").replace("、", "・") if sector else None
    return label in _OPERATING_SECTORS
