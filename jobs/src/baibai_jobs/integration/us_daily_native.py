"""Project the existing validated US daily capture to native L1, not Market SQLite."""

from datetime import UTC
from itertools import chain

from baibai_engine.data_collection.providers.alpaca_sip_native import (
    AlpacaSIPDay,
    AlpacaSIPDayBar,
)
from baibai_jobs.integration.us_daily_plan import USDailyPricePlan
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


def retain_verified_sip_trades(
    day: AlpacaSIPDay, previous: AlpacaSIPDay, plan: USDailyPricePlan
) -> AlpacaSIPDay:
    """Retain verified same-session trades omitted or unavailable on a partial refresh."""
    if not (day.missing or day.unverified) or not (day.bars or day.zero_volume):
        return day
    if (day.session, day.closed_at) != (previous.session, previous.closed_at):
        raise ValueError("cannot carry SIP trades across different closes")
    unobserved = set(day.missing + day.unverified)
    targets = {target.listing_key: target.instrument_id for target in plan.targets}
    retained = [
        bar
        for bar in previous.bars
        if bar.asset_id in unobserved and targets.get((bar.mic, bar.symbol)) == bar.instrument_id
    ]
    if not retained:
        return day
    retained_ids = {bar.asset_id for bar in retained}
    return AlpacaSIPDay(
        session=day.session,
        closed_at=day.closed_at,
        scope_sha256=day.scope_sha256,
        bars=tuple(sorted((*day.bars, *retained), key=lambda bar: bar.asset_id)),
        zero_volume=day.zero_volume,
        missing=tuple(asset for asset in day.missing if asset not in retained_ids),
        unverified=tuple(asset for asset in day.unverified if asset not in retained_ids),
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
