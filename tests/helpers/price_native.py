"""実native日足を通る、他領域の公開test用合成入力。"""

import json
import sqlite3
from collections.abc import Mapping, Set
from contextlib import closing
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path

import pytest

from baibai_engine.data_collection.providers.jquants.contracts import JQuantsPage
from baibai_engine.data_collection.providers.jquants.price_native import (
    HEAD_KEY,
    PriceAttempt,
    PriceL1,
)
from baibai_engine.machine_analysis.observations.prices.price_models import JQuantsDailyBar
from baibai_engine.machine_analysis.observations.prices.price_reader import (
    read_retained_jquants_session,
)
from baibai_engine.storage.sqlite.source_cache.coverage import uncovered_days
from baibai_engine.storage.sqlite.source_cache.read import connect_read_only
from baibai_engine.storage.sqlite.source_cache.schema import open_connection
from baibai_jobs.integration.price_native import model_input
from baibai_jobs.publication import snapshot_publication as publication
from tests.helpers.r2_store import MemoryR2Store


def read_price_marks(
    market: Path, marks_by_session: Mapping[date, Set[str]]
) -> list[JQuantsDailyBar] | None:
    """Collect selected marks via the retained single-session reader in one test snapshot."""
    with closing(connect_read_only(market)) as connection:
        connection.execute("BEGIN")
        if uncovered_days(connection, "jquants_daily_bars", marks_by_session):
            return None
        bars: list[JQuantsDailyBar] = []
        for ticker, day in sorted(
            (ticker, day) for day, tickers in marks_by_session.items() for ticker in tickers
        ):
            session = read_retained_jquants_session(connection, ticker=ticker, session=day)
            assert session is not None
            bars.extend(item.bar for item in session)
        return bars


def seed_prices(store, market: Path, directory: Path, *, as_of: date | None = None) -> date:
    """既知の合成SQLite fixtureから合成原本を一度用意し、以後はnative正本を保つ。"""
    owner = PriceL1(store, directory)
    if store.head(HEAD_KEY) is not None:
        return max(date.fromisoformat(day) for day in owner.fixed().value()["scopes"])
    with closing(sqlite3.connect(market)) as connection:
        rows = connection.execute(
            "SELECT * FROM jquants_daily_bars ORDER BY traded_at,ticker"
        ).fetchall()
    grouped = {}
    fields = ("O", "H", "L", "C", "Vo", "Va", "AdjFactor", "UL", "LL", "ExRT", "MktCap")
    for ticker, day, *values in rows:
        grouped.setdefault(day, []).append(
            {"Code": ticker + "0", "Date": day, **dict(zip(fields, values, strict=True))}
        )
    return _commit_price_groups(owner, grouped, as_of=as_of)


_FIXTURE_CLOSE = time(7)  # 16:00 JST: these fixtures contain finalized daily bars.


def _commit_price_groups(owner: PriceL1, grouped, *, as_of: date | None) -> date:
    first = date.fromisoformat(min(grouped)) if grouped else (as_of or date(2026, 1, 5))
    last = max(date.fromisoformat(max(grouped)), as_of or first) if grouped else first
    attempts = []
    for index in range((last - first).days + 1):
        day = first + timedelta(days=index)
        at = datetime.combine(day, _FIXTURE_CLOSE if grouped.get(day.isoformat()) else time(0), UTC)
        query = {"date": day.isoformat()}
        page = JQuantsPage(
            "daily_bars", query, at, json.dumps({"data": grouped.get(day.isoformat(), [])}).encode()
        )
        attempts.append(PriceAttempt("synthetic-price-" + day.isoformat(), day, at, (page,)))
    owner.initialize()
    owner.commit(attempts)
    return last


def project_price_records(market: Path, records) -> None:
    """Project synthetic provider records through PriceL1 and the actual market writer."""
    store = MemoryR2Store()
    owner = PriceL1(store, market.with_suffix(".native-prices"))
    grouped = {}
    for record in records:
        grouped.setdefault(record["Date"][:10], []).append(record)
    last = _commit_price_groups(owner, grouped, as_of=None)
    open_connection(market).close()
    model_input(
        store,
        owner.fixed(),
        as_of=last,
        evaluated_at=datetime.combine(last, _FIXTURE_CLOSE, tzinfo=UTC),
        market=market,
    )


def configure_price_publication(monkeypatch):
    """古い公開fixtureもmodel_input/exportをstubせず、固定native日足で実行する。"""
    prepare = publication.prepare_market_lake

    def with_native_prices(**kwargs):
        as_of = seed_prices(
            kwargs["store"],
            kwargs["sqlite_path"],
            kwargs["mirror_root"] / "fixture-price",
            as_of=kwargs.get("as_of"),
        )
        if kwargs.get("as_of") is None:
            kwargs["as_of"] = as_of
        return prepare(**kwargs)

    monkeypatch.setattr(publication, "prepare_market_lake", with_native_prices)


@pytest.fixture
def native_price_publication(monkeypatch):
    configure_price_publication(monkeypatch)
