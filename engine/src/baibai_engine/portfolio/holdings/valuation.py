"""資本確認工程でreplayと市場quote・権利単位を組み合わせ、現在の資本と未評価を見せる。"""

from __future__ import annotations

import sqlite3
from collections import defaultdict
from collections.abc import Mapping
from contextlib import ExitStack, closing
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from types import MappingProxyType

from baibai_engine.machine_analysis.observations.prices.sessions import (
    available_price_through,
    latest_eligible_close_date,
)
from baibai_engine.portfolio.holdings.execution_matching import unresolved_sale_ids
from baibai_engine.portfolio.holdings.market_observations import (
    UnadjustedCloseObservation,
    market_basis_is_confirmed,
    read_unadjusted_closes,
)
from baibai_engine.portfolio.ledger.events import (
    ExecutionEvent,
    HoldingEpisode,
    MarketPrice,
    PortfolioLedgerDocument,
    PortfolioSnapshot,
    ReplayedPortfolioState,
    ShareConversionEvent,
    holding_episodes,
    replay_events_through,
    share_conversions,
    summarize_portfolio,
)
from baibai_engine.portfolio.policy import PORTFOLIO_POLICY
from baibai_engine.primitives.time import JST
from baibai_engine.storage.sqlite.source_cache.read import connect_read_only


@dataclass(frozen=True, slots=True)
class HoldingHistory:
    """Holding episodes and recorded share changes for one ledger cutoff."""

    as_of: datetime
    open_by_ticker: Mapping[str, HoldingEpisode]
    closed_episodes: tuple[HoldingEpisode, ...]
    executions: tuple[ExecutionEvent, ...]
    conversions_by_ticker: Mapping[str, tuple[ShareConversionEvent, ...]]


def prepare_holding_history(ledger: PortfolioLedgerDocument, *, now: datetime) -> HoldingHistory:
    """Derive the same holding intervals once for all consumers of this read."""
    events = tuple(event for event in ledger.events if event.occurred_at <= now)
    opened: dict[str, HoldingEpisode] = {}
    closed: list[HoldingEpisode] = []
    conversions: dict[str, list[ShareConversionEvent]] = defaultdict(list)
    for episode in holding_episodes(events):
        if episode.closed:
            closed.append(episode)
        else:
            opened[episode.first_buy.ticker] = episode
    for conversion in share_conversions(events):
        conversions[conversion.ticker].append(conversion)
    return HoldingHistory(
        as_of=now,
        open_by_ticker=MappingProxyType(opened),
        closed_episodes=tuple(closed),
        # Fills share one replay priority; a stable sort keeps same-instant ledger order.
        executions=tuple(
            sorted(
                (event for event in events if isinstance(event, ExecutionEvent)),
                key=lambda event: event.occurred_at,
            )
        ),
        conversions_by_ticker=MappingProxyType(
            {ticker: tuple(items) for ticker, items in conversions.items()}
        ),
    )


@dataclass(frozen=True, slots=True)
class HoldingBasis:
    """One market read for both sold and currently held share units."""

    history: HoldingHistory
    unresolved_sale_ids: frozenset[str]
    unresolved_open_tickers: frozenset[str]


def read_holding_basis(
    ledger: PortfolioLedgerDocument,
    *,
    now: datetime,
    connection: sqlite3.Connection,
) -> HoldingBasis:
    """Detect unresolved sale units even when execution details were not replayed."""
    history = prepare_holding_history(ledger, now=now)
    unresolved = unresolved_sale_ids(
        connection,
        executions=history.executions,
        closed_sale_ids=frozenset(
            episode.last_trade.execution_id for episode in history.closed_episodes
        ),
        conversions_by_ticker=history.conversions_by_ticker,
    )
    # The same sale match makes the remaining lot units uncertain. Start each
    # open episode at its exact buy ID, not a date that could also name a closed one.
    unresolved_open: set[str] = set()
    if unresolved:
        starts = {episode.first_buy.execution_id for episode in history.open_by_ticker.values()}
        opened: set[str] = set()
        for trade in history.executions:
            if trade.execution_id in starts:
                opened.add(trade.ticker)
            if trade.ticker in opened and trade.execution_id in unresolved:
                unresolved_open.add(trade.ticker)
    return HoldingBasis(history, unresolved, frozenset(unresolved_open))


class UnresolvedHoldingQuantityError(ValueError):
    """A received share action contradicts an apparently closed ledger holding."""


def require_closed_holding_basis(basis: HoldingBasis) -> None:
    """Do not let a reported full sale erase a known unresolved share-unit change."""
    for episode in basis.history.closed_episodes:
        if episode.last_trade.execution_id in basis.unresolved_sale_ids:
            raise UnresolvedHoldingQuantityError(
                f"{episode.first_buy.ticker}: 保有中の株数変更を照合できず、"
                "全売却後の数量を確認できません。"
                "分割・併合後の確認済み数量の記帳が必要です。"
            )


def holding_quote_basis_is_confirmed(
    history: HoldingHistory,
    *,
    quote: UnadjustedCloseObservation | None,
    ticker: str,
    sqlite_path: Path,
    connection: sqlite3.Connection,
) -> bool:
    """Check held share units using a quote from the caller's read snapshot."""
    episode = history.open_by_ticker.get(ticker)
    conversions = history.conversions_by_ticker.get(ticker, ())
    if episode is None or quote is None:
        return False
    if any(event.occurred_on > quote.price_as_of for event in conversions):
        return False
    last_trade_day = episode.last_trade.occurred_at.astimezone(JST).date()
    # A new execution does not make an unfinished or unreceived market session
    # part of the complete bar interval. Still check any received actions through now.
    through = quote.price_as_of
    if last_trade_day > through:
        received_through = available_price_through(
            connection,
            through=latest_eligible_close_date(history.as_of),
            at=history.as_of,
        )
        through = max(through, min(last_trade_day, received_through))
    return market_basis_is_confirmed(
        basis="shares",
        sqlite_path=sqlite_path,
        ticker=ticker,
        from_date=min(episode.first_buy.occurred_at.astimezone(JST).date(), quote.price_as_of),
        through_date=through,
        known_actions_through=history.as_of.astimezone(JST).date(),
        conversions=conversions,
        connection=connection,
    )


def holding_market_price(
    *,
    ticker: str,
    quote: UnadjustedCloseObservation | None,
    basis_confirmed: bool,
    now: datetime,
) -> MarketPrice | None:
    """Only a fresh close on confirmed share units can value current holdings."""
    if (
        quote is None
        or not basis_confirmed
        or not 0
        <= (now.astimezone(JST).date() - quote.price_as_of).days
        <= PORTFOLIO_POLICY["valuation"]["market_price_max_age_days"]
    ):
        return None
    return MarketPrice(
        ticker=ticker,
        price_yen=Decimal(str(quote.close_yen)),
        price_as_of=quote.price_as_of,
        source_kind="market_api",
        price_basis="unadjusted_close",
        source_ref="jquants_daily_bars",
    )


def current_portfolio(
    ledger: PortfolioLedgerDocument,
    *,
    sqlite_path: Path,
    now: datetime,
    state: ReplayedPortfolioState | None = None,
    connection: sqlite3.Connection | None = None,
    basis: HoldingBasis | None = None,
) -> PortfolioSnapshot:
    """Value all holdings and realized matches from one market snapshot.

    A supplied basis belongs to the same market read and replay cutoff.
    """
    if state is None:
        state = replay_events_through(ledger.events, now)
    prices: dict[str, MarketPrice] = {}
    has_trades = any(
        isinstance(event, ExecutionEvent) and event.occurred_at <= now for event in ledger.events
    )
    if has_trades and (connection is not None or sqlite_path.exists()):
        with ExitStack() as reads:
            if connection is None:
                connection = reads.enter_context(closing(connect_read_only(sqlite_path)))
                connection.execute("BEGIN")
            if basis is None:
                basis = read_holding_basis(ledger, now=now, connection=connection)
            require_closed_holding_basis(basis)
            tickers = tuple(ticker for ticker, lots in state.lots.items() if lots)
            quotes = read_unadjusted_closes(
                sqlite_path=sqlite_path, tickers=tickers, at=now, connection=connection
            )
            for ticker in tickers:
                quote = quotes.get(ticker)
                confirmed = holding_quote_basis_is_confirmed(
                    basis.history,
                    quote=quote,
                    ticker=ticker,
                    sqlite_path=sqlite_path,
                    connection=connection,
                )
                price = holding_market_price(
                    ticker=ticker, quote=quote, basis_confirmed=confirmed, now=now
                )
                if price is not None:
                    prices[ticker] = price
    return summarize_portfolio(
        ledger,
        state,
        prices,
        unresolved_sale_ids=basis.unresolved_sale_ids if basis is not None else frozenset(),
        unresolved_holding_tickers=basis.unresolved_open_tickers
        if basis is not None
        else frozenset(),
    )
