"""Alpaca's active US asset list is larger than its unambiguous SIP symbol scope."""

from baibai_engine.data_collection.providers.alpaca import is_alpaca_symbol
from baibai_engine.data_collection.providers.alpaca_assets import AlpacaAsset
from baibai_engine.data_collection.providers.nasdaq_symbols import PrimaryUSVenue

_SUPPORTED: dict[str, PrimaryUSVenue] = {
    "NASDAQ": "XNAS",
    "NYSE": "XNYS",
    "AMEX": "XASE",
    "ARCA": "ARCX",
    "NYSEARCA": "ARCX",
    "BATS": "BATS",
    "TXSE": "TXSE",
}


def classify_alpaca_sip_asset(
    asset: AlpacaAsset, *, symbol_count: int
) -> tuple[PrimaryUSVenue | None, str | None]:
    venue = _SUPPORTED.get(asset.exchange)
    if asset.exchange == "OTC":
        return None, "other_feed"
    if venue is None:
        return None, "unsupported_venue"
    if not is_alpaca_symbol(asset.symbol):
        return None, "unmapped_symbol"
    if symbol_count != 1:
        # SIP requests carry a symbol, not an exchange or an asset UUID.
        return None, "ambiguous_symbol"
    return venue, None
