"""Check original lot matches against received corporate actions, not current quotes."""

import sqlite3
from bisect import bisect_right
from collections import defaultdict
from collections.abc import Mapping
from datetime import date

from baibai_engine.portfolio.holdings.market_observations import unmatched_share_action_days
from baibai_engine.portfolio.ledger.events import ExecutionEvent, ShareConversionEvent
from baibai_engine.primitives.time import JST


def unresolved_sale_ids(
    connection: sqlite3.Connection,
    *,
    executions: tuple[ExecutionEvent, ...],
    closed_sale_ids: frozenset[str],
    conversions_by_ticker: Mapping[str, tuple[ShareConversionEvent, ...]],
) -> frozenset[str]:
    """Ignore split-free sales without requiring historical quotes or calendar coverage."""
    by_ticker: dict[str, list[ExecutionEvent]] = defaultdict(list)
    for trade in executions:
        by_ticker[trade.ticker].append(trade)
    unresolved: set[str] = set()
    for ticker, trades in by_ticker.items():
        last_sale = next((trade for trade in reversed(trades) if trade.side == "sell"), None)
        if last_sale is None:
            continue
        days = unmatched_share_action_days(
            connection,
            ticker=ticker,
            after=trades[0].occurred_at.astimezone(JST).date(),
            through=last_sale.occurred_at.astimezone(JST).date(),
            conversions=conversions_by_ticker.get(ticker, ()),
        )
        if not days:
            continue
        held_from: date | None = None
        for trade in trades:
            day = trade.occurred_at.astimezone(JST).date()
            if trade.side == "buy":
                if held_from is None:
                    held_from = day
            elif held_from is not None:
                if bisect_right(days, held_from) < bisect_right(days, day):
                    unresolved.add(trade.execution_id)
                    # Without a matched split, an apparent full sale may not actually close
                    # the holding. Preserve the earlier start for later sales.
                elif trade.execution_id in closed_sale_ids:
                    held_from = None
    return frozenset(unresolved)
