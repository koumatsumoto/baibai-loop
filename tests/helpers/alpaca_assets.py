"""Alpaca Assetsの合成原本。短縮立会日の時刻とproviderのwire表現を保つ。"""

import json
from datetime import UTC, date, datetime, timedelta
from uuid import UUID

from baibai_engine.data_collection.providers.alpaca_assets import AlpacaAssetsReceipt

SHORT_SESSION = date(2026, 11, 27)
SATURDAY = date(2026, 11, 28)
SHORT_CLOSE = datetime(2026, 11, 27, 18, tzinfo=UTC)  # 13:00 ET, shortened regular session.
ASSETS_RECEIVED = SHORT_CLOSE - timedelta(minutes=1)


def asset(number: int, symbol: str, exchange: str = "NASDAQ", **extra: object):
    return {
        "id": str(UUID(int=number)),
        "class": "us_equity",
        "exchange": exchange,
        "symbol": symbol,
        "name": f"{symbol} - Listing",
        "status": "active",
        "tradable": True,
        "attributes": ["has_options"],
        **extra,
    }


def receipt(*assets: dict[str, object], received_at: datetime = ASSETS_RECEIVED):
    return AlpacaAssetsReceipt(received_at, json.dumps(assets).encode())
