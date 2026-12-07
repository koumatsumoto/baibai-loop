"""外部評価の取得対象を確かめる、国内普通株・ETFなどの合成銘柄一覧。"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime

from tests.helpers.r2_store import CheckedMemoryR2Store

ASOF = date(2026, 10, 11)
RECEIVED = datetime(2026, 10, 11, 0, 0, 1, 123456, tzinfo=UTC)


def build_current_listings(*, snapshot=ASOF, count=2500):
    """Exercise the checked current-list store from a complete provider-shaped fixture."""
    from baibai_engine.data_collection.providers.jquants.contracts import JQuantsPage
    from baibai_engine.machine_analysis.observations.stocks.jquants_listing import (
        normalize_jp_listings,
    )
    from baibai_jobs.integration.listing_master_current import refresh_current_listing_master

    day = snapshot.isoformat()
    markets = ("PRIME", "standard", "growth", "プライム", "スタンダード", "グロース")
    sectors = ("電気機器", "サービス業")

    def row(ticker, name, market, sector, category="011"):
        return {
            "Date": day,
            "Code": f"{ticker}0",
            "CoName": name,
            "MktNm": market,
            "S33Nm": sector,
            "ProdCat": category,
        }

    rows = [
        row(str(1000 + i), f"合成会社{i}", markets[i % len(markets)], sectors[i % len(sectors)])
        for i in range(count)
    ]
    rows.extend(
        [
            row("130A", "合成英字会社", "PRIME", "電気機器"),
            row("8306", "合成銀行", "PRIME", "銀行業"),
            row("9401", "合成ETF", "PRIME", "その他", "014"),
            row("9402", "合成PRO", "TOKYO PRO MARKET", "電気機器"),
            row("9403", "合成市場外", "RESIDUAL", "電気機器"),
        ]
    )
    received = RECEIVED.replace(year=snapshot.year, month=snapshot.month, day=snapshot.day)
    capture = normalize_jp_listings(
        (
            JQuantsPage(
                "master",
                {"date": snapshot.strftime("%Y%m%d")},
                received,
                json.dumps({"data": rows}).encode(),
            ),
        ),
        session=snapshot,
    )
    store = CheckedMemoryR2Store()
    refresh_current_listing_master(
        store,
        market="JP",
        session=capture.session,
        source="jquants-equities-master",
        received_at=capture.received_at,
        observations=capture.observations,
        complete=True,
    )
    store.get_keys.clear()
    store.put_keys.clear()
    return store
