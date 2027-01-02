"""The independent world observation scope, not the JP/US registry membership."""

from __future__ import annotations

from typing import Literal

from baibai_engine.machine_analysis.observations.world_economy.contracts import WorldArea

PILOT_AREAS = frozenset(("JP", "US", "CN", "IN", "ID", "DE"))
WORLD_AREAS = (
    *tuple(
        WorldArea(area_id=area_id, name=name, kind="country")
        for area_id, name in (
            ("US", "米国"),
            ("CA", "カナダ"),
            ("MX", "メキシコ"),
            ("BR", "ブラジル"),
            ("JP", "日本"),
            ("CN", "中国"),
            ("HK", "香港"),
            ("TW", "台湾"),
            ("KR", "韓国"),
            ("IN", "インド"),
            ("ID", "インドネシア"),
            ("MY", "マレーシア"),
            ("PH", "フィリピン"),
            ("SG", "シンガポール"),
            ("TH", "タイ"),
            ("VN", "ベトナム"),
            ("DE", "ドイツ"),
            ("FR", "フランス"),
            ("IT", "イタリア"),
            ("NL", "オランダ"),
            ("GB", "英国"),
            ("CH", "スイス"),
            ("IE", "アイルランド"),
            ("AU", "オーストラリア"),
            ("SA", "サウジアラビア"),
            ("AE", "アラブ首長国連邦"),
            ("ZA", "南アフリカ"),
        )
    ),
    WorldArea(
        area_id="EA",
        name="ユーロ圏",
        kind="aggregate",
        member_area_ids=("DE", "FR", "IT", "NL", "IE"),
    ),
)

type WorldSourceFamily = Literal["macro", "capital", "policy", "trade", "tic"]
WORLD_SOURCE_PROFILE: tuple[tuple[WorldSourceFamily, str], ...] = (
    ("macro", "world_oecd_g20_gdp"),
    ("macro", "world_oecd_extra_gdp"),
    ("macro", "world_oecd_g20_trade_volume"),
    ("macro", "world_oecd_g20_household_consumption"),
    ("macro", "world_my_dosm_gdp"),
    ("macro", "world_tw_dgbas_gdp"),
    ("macro", "world_hk_csd_gdp"),
    ("macro", "world_sg_singstat_gdp"),
    ("macro", "world_bis_headline_cpi"),
    ("macro", "world_bis_policy_rate"),
    ("macro", "world_oecd_industrial_production"),
    ("macro", "world_oecd_retail_volume"),
    ("capital", "world_oecd_bop"),
    ("tic", "world_us_tic_monthly"),
    ("trade", "world_jp_customs_trade"),
    ("policy", "world-us-ustr-2026-15181"),
    ("policy", "world-in-pli-auto-20261125"),
    ("policy", "world-us-nist-chips-gf-20261209"),
)
