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
    UnresolvedHoldingQuantityError,
    current_portfolio,
    read_holding_basis,
)
from baibai_engine.portfolio.ledger.events import (
    PortfolioLedgerDocument,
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
        self, db_path: Path, market_db_path: Path, *, listing: CurrentListingSection | None = None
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
            return PortfolioRead(
                summarize_portfolio(document, state, {}), executions=state.executions
            )
        unresolved = frozenset[str]()
        unresolved_open = frozenset[str]()
        try:
            with ExitStack() as reads:
                connection = market_connection
                basis = None
                if state.executions and (connection is not None or market_db_path.exists()):
                    if connection is None:
                        connection = reads.enter_context(closing(connect_market(market_db_path)))
                        connection.execute("BEGIN")
                    basis = read_holding_basis(document, now=now, connection=connection)
                    unresolved = basis.unresolved_sale_ids
                    unresolved_open = basis.unresolved_open_tickers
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
            snapshot = replace(
                summarize_portfolio(
                    document,
                    state,
                    {},
                    unresolved_sale_ids=unresolved,
                    unresolved_holding_tickers=unresolved_open,
                ),
                holdings_market_value_yen=None,
                total_capital_yen=None,
                estimated_exit_tax_yen=None,
                warnings=(),
            )
            return PortfolioRead(
                snapshot,
                str(error),
                holding_quantity_unresolved=True,
                executions=state.executions,
                unresolved_sale_ids=unresolved,
            )
        except (OSError, SQLiteSchemaError, sqlite3.Error, ValueError):
            # Only this presentation boundary may retain unvalued ledger facts on a
            # market read failure. Judgment readers still reject the broken store.
            snapshot = summarize_portfolio(
                document,
                state,
                {},
                unresolved_sale_ids=unresolved,
                unresolved_holding_tickers=unresolved_open,
            )
            return PortfolioRead(
                snapshot,
                "市場評価を読み取れません。",
                executions=state.executions,
                unresolved_sale_ids=unresolved,
            )
        return PortfolioRead(snapshot, executions=state.executions, unresolved_sale_ids=unresolved)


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
