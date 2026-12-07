"""Project the existing validated US daily capture to native L1, not Market SQLite."""

from datetime import UTC
from itertools import chain

from baibai_engine.data_collection.providers.alpaca_sip_native import (
    AlpacaSIPDay,
    AlpacaSIPDayBar,
)
from baibai_jobs.integration.us_daily_prices import USDailyPriceCollection, native_sip_scope


def prepare_alpaca_sip_day(collection: USDailyPriceCollection) -> AlpacaSIPDay:
    """Project validated observations to the common native day, without choosing a store key."""
    plan = collection.plan
    by_symbol, digest = native_sip_scope(plan)
    bars: list[AlpacaSIPDayBar] = []
    zero: list[AlpacaSIPDayBar] = []
    for receipt in collection.receipts:
        for row in chain(receipt.coverage.observations, receipt.coverage.zero_volume):
            listing = by_symbol[row.returned_symbol]
            if row.feed != "sip" or row.adjustment != "raw" or row.trade_date != plan.price_session:
                raise ValueError("native history requires the target session's raw SIP bars")
            source = max(row.sources, key=lambda receipt: receipt.received_at)
            (zero if row.volume == 0 else bars).append(
                AlpacaSIPDayBar(
                    asset_id=listing.asset_id,
                    mic=listing.mic,
                    symbol=row.returned_symbol,
                    open=row.open,
                    high=row.high,
                    low=row.low,
                    close=row.close,
                    volume=row.volume,
                    received_at=source.received_at.astimezone(UTC),
                    receipt_sha256=source.body_sha256,
                )
            )
    return AlpacaSIPDay(
        session=plan.price_session,
        closed_at=collection.session_close_at.astimezone(UTC),
        scope_sha256=digest,
        bars=tuple(sorted(bars, key=lambda bar: bar.asset_id)),
        zero_volume=tuple(sorted(zero, key=lambda bar: bar.asset_id)),
        missing=tuple(
            sorted(
                by_symbol[symbol].asset_id
                for item in collection.receipts
                for symbol, _ in item.coverage.missing
            )
        ),
        unverified=tuple(
            sorted(
                by_symbol[symbol].asset_id
                for item in collection.receipts
                for symbol, _ in item.coverage.unverified
            )
        ),
    )


def alpaca_sip_coverage_counts(day: AlpacaSIPDay) -> dict[str, int]:
    """Project exact position counts for either an attempted or a saved scope."""
    return {
        "expected": day.expected,
        "observed": len(day.bars),
        "zero_volume": len(day.zero_volume),
        "missing": len(day.missing),
        "unverified": len(day.unverified),
    }
