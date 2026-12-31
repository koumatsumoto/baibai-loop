"""Materialize the standalone portfolio view from one fixed Market and App read."""

from __future__ import annotations

import argparse
import logging
import os
import sqlite3
from collections.abc import Mapping
from contextlib import ExitStack, closing
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Protocol

from baibai_engine.machine_analysis.observations.stocks.current_reader import CurrentListingSection
from baibai_engine.machine_analysis.observations.stocks.listing_master_file import (
    read_local_listing_market,
)
from baibai_engine.portfolio.holdings.fixed_market_read import fixed_portfolio_market
from baibai_engine.storage.objects.r2 import (
    Boto3R2Store,
    CheckedObjectMetadataReader,
    PinnedDownloadStore,
    R2Error,
    R2OperationStopped,
)
from baibai_engine.storage.paths import APPLICATION_DB_PATH, reject_noncanonical_store_paths
from baibai_engine.storage.snapshots.duck import lake_session
from baibai_engine.storage.snapshots.objects import (
    LakeObjectCache,
    LakeObjectRejected,
    LakeObjectSource,
    open_lake_source,
)
from baibai_jobs.integration.listing_master_current import (
    ListingPinUnavailable,
    pin_current_listing_master,
)
from baibai_jobs.publication.machine_pull import pull_current_machine
from baibai_web.materialize import write_dashboard
from baibai_web.readmodel.builders.dashboard import build_dashboard
from baibai_web.sources.db_sources import CurrentJpMarketSource, DbLedgerSource
from baibai_web.sources.protocols import PortfolioRead

_LOGGER = logging.getLogger(__name__)


class PortfolioStore(PinnedDownloadStore, CheckedObjectMetadataReader, Protocol):
    pass


class PortfolioListingReadError(Exception):
    """Unlike optional absence, a failed listing pin must stop the output."""


def _raise_market_rejection(error: BaseException) -> None:
    if isinstance(error, R2OperationStopped):
        raise error
    if isinstance(error, LakeObjectRejected) or (
        isinstance(error, R2Error) and error.http_status in {403, 429}
    ):
        # A confirmed rejection must cross the dashboard builder's ordinary
        # ledger-error fallback and stop before any serving output is written.
        raise R2OperationStopped(
            "portfolio market read rejected",
            http_status=error.http_status if isinstance(error, R2Error) else None,
        ) from None


class CurrentPortfolioSource:
    """Use the same loaded document and clock for selecting and valuing rows."""

    def __init__(
        self,
        *,
        app: Path,
        store: PortfolioStore,
        source: LakeObjectSource,
        mirror: Path,
        bucket: str | None,
        scratch: Path,
    ) -> None:
        self._app = app
        self._store = store
        self._source = source
        self._mirror = mirror
        self._bucket = bucket
        self._scratch = scratch
        self._listing: CurrentListingSection | None = None
        self.market_failed = False

    def _pin_listing(self) -> None:
        path = self._scratch / "current-listing-master.json"
        try:
            pin_current_listing_master(self._store, output=path)
        except ListingPinUnavailable:
            _LOGGER.warning("current listing unavailable")
            return
        except (Exception, R2OperationStopped) as error:
            raise PortfolioListingReadError("current listing pin failed") from error
        try:
            self._listing = read_local_listing_market(path, "JP")
        except (OSError, ValueError) as error:
            _LOGGER.warning("current listing unavailable (%s)", type(error).__name__)

    def snapshot(self, *, now: datetime) -> PortfolioRead | None:
        document_error: Exception | None = None
        try:
            document = DbLedgerSource.read_document(self._app)
        except (OSError, ValueError, RuntimeError, sqlite3.Error) as error:
            # The existing builder owns the ledger-error display. Still admit the
            # fixed Market/listing independently, without inventing a trade scope.
            document, document_error = None, error
        with ExitStack() as reads:
            try:
                pulled = reads.enter_context(
                    pull_current_machine(
                        self._store, self._source, directory=self._scratch, portfolio_only=True
                    )
                )
                session = reads.enter_context(lake_session())
                connection = reads.enter_context(
                    fixed_portfolio_market(
                        document=document,
                        now=now,
                        compact_market=pulled.market,
                        release=pulled.release,
                        session=session,
                        cache=LakeObjectCache(root=self._mirror, source=self._source),
                        bucket=self._bucket,
                    )
                )
            except (Exception, R2OperationStopped) as error:
                _raise_market_rejection(error)
                # Preserve the former pull-portfolio-market failure behavior:
                # App-only output plus a failed Market outcome, never a partial
                # Market or a failed optional listing treated as a success.
                self.market_failed = True
                _LOGGER.warning("portfolio market read failed (%s)", type(error).__name__)
                if document_error is not None:
                    raise document_error from None
                return DbLedgerSource.snapshot_document(document, now=now, market_db_path=None)
            self._pin_listing()
            if document_error is not None:
                raise document_error
            return DbLedgerSource.snapshot_document(
                document,
                now=now,
                market_db_path=pulled.market,
                listing=self._listing,
                market_connection=connection,
            )

    def security_names(self, *, at: datetime, tickers: tuple[str, ...]) -> Mapping[str, str]:
        return CurrentJpMarketSource(listing=self._listing).security_names(at=at, tickers=tickers)


def materialize_current(
    *, root: Path, output_dir: Path, mirror: Path, scratch: Path, bucket: str
) -> int:
    """Return 3 only when an App-only view was produced after Market read failure."""
    reject_noncanonical_store_paths(root)
    app = root / APPLICATION_DB_PATH
    with TemporaryDirectory(prefix=".portfolio-current-", dir=scratch) as temporary:
        private = Path(temporary)
        with ExitStack() as reads:
            try:
                store = reads.enter_context(closing(Boto3R2Store(bucket=bucket)))
                source = reads.enter_context(open_lake_source(mirror=mirror, bucket=bucket))
            except (Exception, R2OperationStopped) as error:
                _raise_market_rejection(error)
                _LOGGER.warning("portfolio market read failed (%s)", type(error).__name__)
                dashboard = build_dashboard(DbLedgerSource(app, None), CurrentJpMarketSource())
                market_failed = True
            else:
                portfolio = CurrentPortfolioSource(
                    app=app,
                    store=store,
                    source=source,
                    mirror=mirror,
                    bucket=bucket,
                    scratch=private,
                )
                dashboard = build_dashboard(portfolio, portfolio)
                market_failed = portfolio.market_failed
            write_dashboard(output_dir, dashboard)
            return 3 if market_failed else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--scratch", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        return materialize_current(
            root=args.root,
            output_dir=args.output_dir,
            mirror=Path(os.environ.get("R2_LAKE_MIRROR") or args.root / "stores"),
            scratch=args.scratch,
            bucket=os.environ.get("R2_STORES_BUCKET") or "baibai-stores",
        )
    except (Exception, R2OperationStopped) as error:
        _LOGGER.error("portfolio materialization failed (%s)", type(error).__name__)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
