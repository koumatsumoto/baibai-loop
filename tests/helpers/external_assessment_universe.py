"""外部評価の固定universeと保存原本readbackを使う合成入力。"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime

from baibai_engine.storage.sqlite.source_cache.lake_origin import (
    LakeStoreOrigin,
    write_lake_store_origin,
)
from baibai_engine.storage.sqlite.source_cache.schema import open_connection
from tests.helpers.master import TSE_33_SECTORS, master_record
from tests.helpers.r2_store import CheckedMemoryR2Store

ASOF = date(2026, 10, 11)
RECEIVED = datetime(2026, 10, 11, 0, 0, 1, 123456, tzinfo=UTC)
ORIGIN = LakeStoreOrigin("synthetic-fixed-release", "a" * 64)


def _ordinary_rows(snapshot, count):
    day = snapshot.isoformat()
    sectors = sorted(TSE_33_SECTORS)
    markets = ("PRIME", "standard", "growth", "プライム", "スタンダード", "グロース")
    return [
        (
            day,
            str(1000 + i),
            f"合成会社{i}",
            markets[i % len(markets)],
            sectors[i % len(sectors)],
            "011",
        )
        for i in range(count)
    ]


def seed_database(path, *, count=2500, snapshot=ASOF, origin=True):
    rows = _ordinary_rows(snapshot, count)
    connection = open_connection(path)
    try:
        connection.execute(
            "INSERT INTO jquants_market_calendar VALUES (?, 1)", (snapshot.isoformat(),)
        )
        if origin:
            write_lake_store_origin(connection, ORIGIN)
        connection.execute(
            "INSERT INTO source_coverage(source,coverage_key,fetched_at_utc,record_count,status) VALUES (?,?,?,?,?)",
            ("synthetic", "saved", RECEIVED.isoformat(), count, "ok"),
        )
        connection.commit()
    finally:
        connection.close()
    return tuple(row[1] for row in rows)


def build_current_listings(*, snapshot=ASOF, count=2500):
    """Exercise the checked current-list store from a complete provider-shaped fixture."""
    from baibai_engine.data_collection.providers.jquants.contracts import JQuantsPage
    from baibai_engine.machine_analysis.observations.stocks.jquants_listing import (
        normalize_jp_listings,
    )
    from baibai_jobs.integration.listing_master_current import refresh_current_listing_master

    day = snapshot.isoformat()
    inputs = [
        *_ordinary_rows(snapshot, count),
        (day, "130A", "合成英字会社", "PRIME", "電気機器", "011"),
        (day, "8306", "合成銀行", "PRIME", "銀行業", "011"),
        (day, "9401", "合成ETF", "PRIME", "その他", "014"),
        (day, "9402", "合成PRO", "TOKYO PRO MARKET", "電気機器", "011"),
        (day, "9403", "合成市場外", "RESIDUAL", "電気機器", "011"),
    ]
    rows = [master_record(*row) for row in inputs]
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
