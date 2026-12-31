"""Check original lot matches against received corporate actions, not current quotes."""

import sqlite3
from bisect import bisect_right
from collections import defaultdict
from collections.abc import Mapping
from datetime import date

from baibai_engine.portfolio.holdings.market_observations import unmatched_share_actions
from baibai_engine.portfolio.ledger.events import (
    ExecutionEvent,
    HoldingEpisode,
    ShareConversionEvent,
)
from baibai_engine.primitives.time import JST


def unresolved_holding_units(
    connection: sqlite3.Connection | None,
    *,
    executions: tuple[ExecutionEvent, ...],
    closed_sale_ids: frozenset[str],
    open_by_ticker: Mapping[str, HoldingEpisode],
    through: date,
    conversions_by_ticker: Mapping[str, tuple[ShareConversionEvent, ...]],
) -> tuple[frozenset[str], frozenset[str]]:
    """Check received actions; absent Market evidence cannot confirm a carried unit."""
    by_ticker: dict[str, list[ExecutionEvent]] = defaultdict(list)
    for trade in executions:
        by_ticker[trade.ticker].append(trade)
    unresolved: set[str] = set()
    unresolved_open: set[str] = set()
    for ticker, trades in by_ticker.items():
        last_sale = next((trade for trade in reversed(trades) if trade.side == "sell"), None)
        opened = open_by_ticker.get(ticker)
        # One existing source query covers both consumers. Only an open episode
        # extends the window beyond the final sale.
        if opened is not None:
            end = through
        elif last_sale is not None:
            end = last_sale.occurred_at.astimezone(JST).date()
        else:
            continue
        actions = (
            unmatched_share_actions(
                connection,
                ticker=ticker,
                after=trades[0].occurred_at.astimezone(JST).date(),
                through=end,
                conversions=conversions_by_ticker.get(ticker, ()),
            )
            if connection is not None
            else None
        )
        if opened is not None:
            first_buy_day = opened.first_buy.occurred_at.astimezone(JST).date()
            if (
                first_buy_day < through
                if actions is None
                else any(day > first_buy_day and kind in {"1", "2"} for day, kind in actions)
            ):
                unresolved_open.add(ticker)
        if last_sale is None or actions == ():
            continue
        days = tuple(day for day, _ in actions) if actions is not None else None
        held_from: date | None = None
        in_open_episode = False
        for trade in trades:
            day = trade.occurred_at.astimezone(JST).date()
            # Keep the exact first buy identity of the current episode, not a
            # date which may also belong to a closed episode.
            if opened is not None and trade.execution_id == opened.first_buy.execution_id:
                in_open_episode = True
            if trade.side == "buy":
                if held_from is None:
                    held_from = day
            elif held_from is not None:
                if (
                    held_from < day
                    if days is None
                    else bisect_right(days, held_from) < bisect_right(days, day)
                ):
                    unresolved.add(trade.execution_id)
                    if in_open_episode:
                        unresolved_open.add(ticker)
                    # Without a matched split, an apparent full sale may not actually close
                    # the holding. Preserve the earlier start for later sales.
                elif trade.execution_id in closed_sale_ids:
                    held_from = None
    return frozenset(unresolved), frozenset(unresolved_open)
