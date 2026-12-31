"""保有・銘柄名の読取。旧Screeningや判断一覧には依存しない。"""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Mapping
from contextlib import ExitStack, closing
from dataclasses import replace
from datetime import datetime
from pathlib import Path

from baibai_engine.machine_analysis.observations.jquants_decode import JQuantsProviderError
from baibai_engine.machine_analysis.observations.stocks.current_reader import (
    CurrentListingSection,
    read_current_jp_master,
)
from baibai_engine.portfolio.holdings.valuation import (
    HoldingBasis,
    UnresolvedHoldingQuantityError,
    current_portfolio,
    read_holding_basis,
)
from baibai_engine.portfolio.ledger.events import (
    PortfolioLedgerDocument,
    ReplayedPortfolioState,
    replay_events_through,
    summarize_portfolio,
)
from baibai_engine.portfolio.ledger.read import load_ledger_document
from baibai_engine.primitives.time import JST
from baibai_engine.storage.sqlite.application.read import connect_read_only
from baibai_engine.storage.sqlite.read import read_store_if_written
from baibai_engine.storage.sqlite.source_cache.read import connect_read_only as connect_market
from baibai_engine.storage.sqlite.source_cache.schema import SQLiteSchemaError
from baibai_web.sources.protocols import PortfolioRead

_LOGGER = logging.getLogger(__name__)


class DbLedgerSource:
    def __init__(
        self,
        db_path: Path,
        market_db_path: Path | None,
        *,
        listing: CurrentListingSection | None = None,
    ) -> None:
        self._path = db_path
        self._market_path = market_db_path
        self._listing = listing

    @staticmethod
    def read_document(path: Path) -> PortfolioLedgerDocument | None:
        def load() -> PortfolioLedgerDocument | None:
            with closing(connect_read_only(path)) as connection:
                connection.execute("BEGIN")
                return load_ledger_document(connection)

        return read_store_if_written(path, load)

    def snapshot(self, *, now: datetime) -> PortfolioRead | None:
        return self.snapshot_document(
            self.read_document(self._path),
            now=now,
            market_db_path=self._market_path,
            listing=self._listing,
        )

    @staticmethod
    def snapshot_document(
        document: PortfolioLedgerDocument | None,
        *,
        now: datetime,
        market_db_path: Path | None,
        listing: CurrentListingSection | None = None,
        market_connection: sqlite3.Connection | None = None,
    ) -> PortfolioRead | None:
        """One replay/valuation owner for full local and fixed scoped market reads."""
        if document is None:
            return None
        state = replay_events_through(document.events, now, include_executions=True)
        if market_db_path is None:
            return _unvalued_portfolio(document, state, now=now)
        basis: HoldingBasis | None = None
        try:
            with ExitStack() as reads:
                connection = market_connection
                if state.executions:
                    if connection is None:
                        if not market_db_path.exists():
                            return _unvalued_portfolio(document, state, now=now)
                        connection = reads.enter_context(closing(connect_market(market_db_path)))
                        connection.execute("BEGIN")
                    basis = read_holding_basis(document, now=now, connection=connection)
                snapshot = current_portfolio(
                    document,
                    sqlite_path=market_db_path,
                    now=now,
                    state=state,
                    connection=connection,
                    basis=basis,
                    listing=listing,
                )
        except UnresolvedHoldingQuantityError as error:
            return _unvalued_portfolio(document, state, now=now, basis=basis, error=str(error))
        except (OSError, SQLiteSchemaError, sqlite3.Error, ValueError):
            # Only this presentation boundary may retain unvalued ledger facts on a
            # market read failure. Judgment readers still reject the broken store.
            return _unvalued_portfolio(
                document, state, now=now, basis=basis, error="市場評価を読み取れません。"
            )
        return PortfolioRead(
            snapshot,
            executions=state.executions,
            unresolved_sale_ids=basis.unresolved_sale_ids if basis is not None else frozenset(),
        )


def _unvalued_portfolio(
    document: PortfolioLedgerDocument,
    state: ReplayedPortfolioState,
    *,
    now: datetime,
    basis: HoldingBasis | None = None,
    error: str | None = None,
) -> PortfolioRead:
    if basis is None:
        # A failed unit query is not the same observation as a successful
        # query with no actions. A later price-only failure retains its basis.
        basis = read_holding_basis(document, now=now, connection=None)
        if basis.unresolved_sale_ids or basis.unresolved_open_tickers:
            error = "市場データを読めず、株数変更の有無を照合できません。"
    snapshot = summarize_portfolio(
        document,
        state,
        {},
        unresolved_sale_ids=basis.unresolved_sale_ids,
        unresolved_holding_tickers=basis.unresolved_open_tickers,
    )
    closed_unresolved = basis.unresolved_closed_episode is not None
    if closed_unresolved:
        snapshot = replace(
            snapshot,
            holdings_market_value_yen=None,
            total_capital_yen=None,
            estimated_exit_tax_yen=None,
            warnings=(),
        )
    return PortfolioRead(
        snapshot,
        error,
        holding_quantity_unresolved=closed_unresolved,
        executions=state.executions,
        unresolved_sale_ids=basis.unresolved_sale_ids,
    )


class CurrentJpMarketSource:
    """Use one caller-pinned listing section; missing names do not read an older master."""

    def __init__(self, *, listing: CurrentListingSection | None = None) -> None:
        self._listing = listing

    def security_names(self, *, at: datetime, tickers: tuple[str, ...]) -> Mapping[str, str]:
        if self._listing is None:
            return {}
        try:
            snapshot = read_current_jp_master(
                self._listing, as_of=at.astimezone(JST).date(), evaluation_time=at, tickers=tickers
            )
        except JQuantsProviderError as error:
            _LOGGER.warning(
                "保有の銘柄名を取得できないためtickerで表示します (%s)", type(error).__name__
            )
            return {}
        return (
            {}
            if snapshot is None
            else {ticker: security.name for ticker, security in snapshot.securities.items()}
        )
