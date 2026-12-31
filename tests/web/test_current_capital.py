"""Reported quantities remain visible without ledger price transcriptions."""

import json
import sqlite3
from contextlib import closing
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
import yaml
from tests.helpers.db_seed import seed_ledger
from tests.helpers.ledger import load_portfolio_ledger
from tests.helpers.screening_sqlite import add_source_coverage, seed_daily_bars

from baibai_engine.cli import portfolio as portfolio_cli
from baibai_engine.machine_analysis.observations.stocks.listing_master import (
    JapanListingAttributes,
    ListingMasterRow,
    ListingSlice,
)
from baibai_engine.machine_analysis.observations.stocks.listing_master_file import (
    CurrentListingMarket,
)
from baibai_engine.portfolio.holdings import execution_matching, valuation
from baibai_engine.portfolio.ledger.drafts import (
    apply_draft,
    build_sell_execution_draft,
    build_share_conversion_draft,
)
from baibai_engine.portfolio.ledger.events import (
    ContributionEvent,
    ExecutionEvent,
    PortfolioLedgerDocument,
    ShareConversionEvent,
    snapshot_to_payload,
)
from baibai_engine.portfolio.ledger.read import LedgerConflictError
from baibai_engine.portfolio.ledger.store import LedgerStoreService, _event_values
from baibai_engine.storage.paths import APPLICATION_DB_PATH, MARKET_DB_PATH
from baibai_web.materialize import export_read_models
from baibai_web.readmodel.builders import dashboard
from baibai_web.readmodel.builders.dashboard import build_dashboard
from baibai_web.readmodel.builders.presentation import percentage
from baibai_web.sources import db_sources
from baibai_web.sources.db_sources import (
    CurrentJpMarketSource,
    DbLedgerSource,
)

NOW = datetime.fromisoformat("2026-09-07T18:00:00+09:00")


@pytest.mark.parametrize(
    ("receipt", "listing_state", "held_row", "expected"),
    [
        ("ok", "listed", "missing", None),
        ("ok", "listed", "no-trade", "2026-09-04"),
        ("ok", "listed", "close", "2026-09-07"),
        ("ok", "listed", "split", None),
        ("partial", "listed", "missing", "2026-09-04"),
        ("unreceived", "listed", "missing", "2026-09-04"),
        ("preclose", "listed", "missing", "2026-09-04"),
        ("future", "listed", "missing", "2026-09-04"),
        ("wrong-scope", "listed", "missing", "2026-09-04"),
        ("ok", "unavailable", "missing", "2026-09-04"),
        ("ok", "absent-issue", "missing", "2026-09-04"),
        ("ok", "scheduled", "missing", "2026-09-04"),
        ("ok", "stale", "missing", "2026-09-04"),
        ("ok", "future-listing", "missing", "2026-09-04"),
        ("ok", "future-listing-receipt", "missing", "2026-09-04"),
        ("ok", "wrong-class", "missing", "2026-09-04"),
        ("ok", "etf-primary", "missing", "2026-09-04"),
    ],
)
def test_materialized_holding_distinguishes_a_missing_expected_row_from_no_trade(
    holding_case, tmp_path, mocker, capsys, receipt, listing_state, held_row, expected
):
    db, market_fixture, ledger = holding_case
    app, market = tmp_path / APPLICATION_DB_PATH, tmp_path / MARKET_DB_PATH
    app.parent.mkdir(parents=True, exist_ok=True)
    market.parent.mkdir(parents=True, exist_ok=True)
    app.write_bytes(db.read_bytes())
    market.write_bytes(market_fixture.read_bytes())
    # The later full-day result has only another issue unless the held issue
    # is explicitly emitted. The ledger had no trade on the new session.
    seed_daily_bars(market, [("9999", "2026-09-07", 100.0, 1.0)])
    if held_row != "missing":
        seed_daily_bars(
            market,
            [
                (
                    "2331",
                    "2026-09-07",
                    1100 if held_row == "close" else None,
                    0.5 if held_row == "split" else 1.0,
                )
            ],
        )
    with closing(sqlite3.connect(market)) as connection, connection:
        add_source_coverage(
            connection,
            source="jquants_daily_bars",
            coverage_key="native:2026-09-04",
            min_date="2026-09-04",
            max_date="2026-09-04",
            fetched_at_utc="2026-09-04T08:00:00+00:00",
        )
        if receipt != "unreceived":
            add_source_coverage(
                connection,
                source="jquants_daily_bars",
                coverage_key="native:2026-09-07",
                min_date="2026-09-04" if receipt == "wrong-scope" else "2026-09-07",
                max_date="2026-09-07",
                fetched_at_utc={
                    "preclose": "2026-09-07T06:00:00+00:00",
                    "future": "2026-09-07T10:00:00+00:00",
                }.get(receipt, "2026-09-07T08:00:00+00:00"),
                status="partial" if receipt == "partial" else "ok",
                record_count=1 if held_row == "missing" else 2,
            )
        if held_row == "split":
            connection.execute(
                "UPDATE jquants_daily_bars SET ex_right_type='1' "
                "WHERE ticker='2331' AND traded_at='2026-09-07'"
            )
    listing = None
    if listing_state != "unavailable":
        session = (
            NOW.date() - timedelta(days=3)
            if listing_state == "stale"
            else NOW.date() + timedelta(days=1)
            if listing_state == "future-listing"
            else NOW.date()
        )
        code = (
            "99990"
            if listing_state == "absent-issue"
            else "23311"
            if listing_state == "wrong-class"
            else "23310"
        )
        listing = CurrentListingMarket(
            ListingSlice(
                "JP",
                session,
                (
                    ListingMasterRow(
                        ("XTKS", code),
                        "合成企業",
                        "etf" if listing_state == "etf-primary" else "common_stock",
                        "scheduled" if listing_state == "scheduled" else "listed",
                        japan=JapanListingAttributes("014", "ETF・ETN", "その他")
                        if listing_state == "etf-primary"
                        else JapanListingAttributes("011", "プライム", "サービス業"),
                    ),
                ),
            ),
            source="jquants-equities-master",
            received_at=NOW + timedelta(minutes=1)
            if listing_state == "future-listing-receipt"
            else NOW,
            received_count=1,
        )
    mocker.patch.object(dashboard, "datetime").now.return_value = NOW
    before = app.read_bytes(), market.read_bytes()
    output = tmp_path / "web-out"
    listing_projection = mocker.spy(valuation, "read_current_jp_master")
    export_read_models(tmp_path, output, current_jp_listing=listing)
    payload = json.loads((output / "views/portfolio-dashboard.json").read_text())
    holding = payload["holdings"][0]
    mark = None if expected is None else 1000 if expected == "2026-09-04" else 1100
    assert payload["ledger_error"] is None
    assert payload["valuation_error"] is None
    assert payload["ledger_as_of"] == ledger.as_of.isoformat()
    assert payload["available_cash_yen"] == 10080500
    assert holding["quantity"] == 200
    assert holding["deployed_cost_yen"] == 203000
    if held_row == "split":
        assert holding["quantity_unresolved"] is True
    else:
        assert "quantity_unresolved" not in holding
    assert holding["market_price_as_of"] == payload["valuation_as_of"] == expected
    assert holding["market_value_yen"] == (None if mark is None else 200 * mark)
    assert (app.read_bytes(), market.read_bytes()) == before
    if held_row == "close":
        assert listing_projection.call_count == 0
    if receipt == "ok" and listing_state == "listed" and held_row == "missing":
        # The CLI/no-listing read has no same-day listing witness.
        mocker.patch.object(portfolio_cli, "MARKET_DB_PATH", market)
        assert portfolio_cli.main(["ledger", "--db", str(app)], now=NOW) == 0
        cli = yaml.safe_load(capsys.readouterr().out)
        assert cli["holdings"][0]["market_value_yen"] == 200000
        statements: list[str] = []
        with closing(sqlite3.connect(market)) as connection:
            connection.execute("BEGIN")
            connection.set_trace_callback(statements.append)
            snapshot = valuation.current_portfolio(
                ledger, sqlite_path=market, now=NOW, connection=connection, listing=listing
            )
        assert snapshot.holdings[0].market_value_yen is None
        assert (
            sum(
                "FROM source_coverage" in statement and "source='jquants_daily_bars'" in statement
                for statement in statements
            )
            == 1
        )
        assert (app.read_bytes(), market.read_bytes()) == before


@pytest.mark.parametrize(
    ("numerator", "denominator", "expected"),
    [(0, 0, None), (100, 0, None), (None, 100, None), (0, 100, 0.0), (10, 100, 10.0)],
)
def test_display_percentage_keeps_undefined_denominator_distinct_from_zero(
    numerator, denominator, expected
):
    assert percentage(numerator, denominator, digits=2) == expected


def test_display_percentage_can_preserve_the_ratio_until_the_formatter():
    assert percentage(Decimal("1049"), 100_000, digits=None) == 1.049
    assert percentage(Decimal("1049"), 100_000, digits=2) == 1.05


@pytest.fixture
def holding_case(tmp_path):
    """台帳/市場だけの合成保有fixture。旧評価publicationへ依存しない。"""
    db, market = tmp_path / "app.sqlite", tmp_path / "market.sqlite"
    ledger = load_portfolio_ledger(Path("tests/fixtures/portfolio-ledger/representative.yaml"))
    seed_ledger(db, ledger)
    seed_daily_bars(
        market,
        [
            ("2331", (date(2026, 6, 3) + timedelta(days=i)).isoformat(), 1000.0, 1.0)
            for i in range(94)
            if (date(2026, 6, 3) + timedelta(days=i)).weekday() < 5
        ],
    )
    start, end = date(2026, 6, 3), NOW.date()
    days = [start + timedelta(days=index) for index in range((end - start).days + 1)]
    with closing(sqlite3.connect(market)) as connection, connection:
        connection.executemany(
            "INSERT INTO jquants_market_calendar(day, holiday_division) VALUES (?, ?)",
            [(day.isoformat(), "1" if day.weekday() < 5 else "0") for day in days],
        )
        add_source_coverage(
            connection,
            source="jquants_market_calendar",
            coverage_key="synthetic-holding-calendar",
            min_date=start.isoformat(),
            max_date=end.isoformat(),
            record_count=len(days),
        )
    return db, market, ledger


@pytest.mark.parametrize(
    ("market_state", "unresolved", "expected_mark"),
    [
        ("confirmed", False, True),
        ("no_trade", False, True),
        ("mixed_price", False, False),
        ("split", True, False),
        ("consolidation", True, False),
        ("zero_factor", True, False),
        ("missing_ratio", True, False),
        ("rights", False, True),
        ("unknown_kind", False, False),
        ("split_first_buy_day", False, True),
        ("split_after_cutoff", False, True),
    ],
)
def test_dashboard_reads_market_without_ledger_quotes_and_retains_unknowns(
    holding_case, monkeypatch, market_state, unresolved, expected_mark
):
    db, market, ledger = holding_case

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW if tz is None else NOW.astimezone(tz)

    monkeypatch.setattr(dashboard, "datetime", Clock)
    with closing(sqlite3.connect(market)) as connection, connection:
        connection.execute("UPDATE jquants_daily_bars SET close=NULL WHERE traded_at='2026-07-01'")
        if market_state in {"no_trade", "mixed_price"}:
            connection.execute(
                "UPDATE jquants_daily_bars SET close=NULL,volume=? WHERE traded_at='2026-09-04'",
                (None if market_state == "no_trade" else 1,),
            )
        elif market_state == "split_after_cutoff":
            connection.execute(
                "INSERT INTO jquants_daily_bars(ticker,traded_at,adjustment_factor,ex_right_type) "
                "VALUES ('2331','2026-09-08',.5,'1')"
            )
        elif market_state != "confirmed":
            factor, kind, day = {
                "split": (0.5, "1", "2026-07-01"),
                "consolidation": (2.0, "2", "2026-07-01"),
                "zero_factor": (0, "1", "2026-07-01"),
                "missing_ratio": (None, "1", "2026-07-01"),
                "rights": (0.8, "3", "2026-07-01"),
                "unknown_kind": (0.5, None, "2026-07-01"),
                "split_first_buy_day": (0.5, "1", "2026-06-03"),
            }[market_state]
            connection.execute(
                "UPDATE jquants_daily_bars SET adjustment_factor=?, ex_right_type=? "
                "WHERE traded_at=?",
                (factor, kind, day),
            )
    missing = not expected_mark
    expected_price_date = None if missing else date(2026, 9, 3 if market_state == "no_trade" else 4)
    listing = CurrentListingMarket(
        ListingSlice(
            "JP",
            NOW.date(),
            (
                ListingMasterRow(
                    ("XTKS", "23310"),
                    "保有企業",
                    "common_stock",
                    "listed",
                    japan=JapanListingAttributes("011", "プライム", "サービス業"),
                ),
                # An unrelated row whose missing metadata must not hide the held issue.
                ListingMasterRow(("XTKS", "99990"), None, "common_stock", "listed"),
            ),
        ),
        source="jquants-equities-master",
        received_at=NOW - timedelta(minutes=1),
        received_count=2,
    )
    before = db.read_bytes()
    view = build_dashboard(
        DbLedgerSource(db, market),
        CurrentJpMarketSource(listing=listing),
    )
    assert view.ledger_error is None
    assert view.valuation_error is None
    assert view.holding_quantity_unresolved is False
    assert view.ledger_as_of == ledger.as_of
    assert view.generated_at == NOW
    assert view.available_cash_yen == 10080500
    assert view.holdings[0].company_name == "保有企業"
    assert view.holdings[0].quantity == 200
    assert view.holdings[0].quantity_unresolved is unresolved
    assert view.holdings[0].deployed_cost_yen == 203000
    assert view.holdings[0].market_value_yen == (None if missing else 200000)
    assert view.total_capital_yen == (None if missing else 10399500)
    assert view.holdings[0].market_price_as_of == expected_price_date
    assert view.valuation_as_of == expected_price_date
    assert view.model_dump(mode="json")["valuation_as_of"] == (
        expected_price_date.isoformat() if expected_price_date is not None else None
    )
    assert view.realized_gross_pnl_yen == 0
    if missing:
        assert view.holdings[0].unrealized_pnl_yen is None
        assert view.cash_pct is None
    assert db.read_bytes() == before


@pytest.mark.parametrize(
    ("price", "buy_price", "split_by", "deployed_cost", "displayed_value", "pnl_yen", "pnl_pct"),
    [
        (79.8, "4", 20, 400, 399, -1, -0.25),
        (79.9, "4", 20, 400, 400, 0, -0.125),
        (80.0, "4", 20, 400, 400, 0, 0.0),
        (80.1, "4", 20, 400, 401, 1, 0.125),
        (None, "4", 20, 400, None, None, None),
        # A sole position's 1.0479...% must not become 1.1% by rounding twice.
        pytest.param(
            202.5,
            "50.10",
            4,
            5010,
            5063,
            53,
            float(Decimal("52.5") / 5010 * 100),
            id="single-holding-near-display-rounding",
        ),
    ],
)
def test_dashboard_exports_holding_and_total_returns_before_rounding_the_value_to_yen(
    tmp_path, mocker, price, buy_price, split_by, deployed_cost, displayed_value, pnl_yen, pnl_pct
):
    app, market = tmp_path / APPLICATION_DB_PATH, tmp_path / MARKET_DB_PATH
    ledger = PortfolioLedgerDocument.model_validate(
        {
            "schema_version": 3,
            "portfolio_scope": "repository_only",
            "as_of": NOW,
            "events": [
                {
                    "type": "opening_balance",
                    "event_id": "cash",
                    "occurred_at": "2026-09-04T08:00:00+09:00",
                    "amount_yen": deployed_cost + 600,
                },
                {
                    "type": "execution",
                    "event_id": "buy",
                    "execution_id": "buy",
                    "occurred_at": "2026-09-04T09:15:00+09:00",
                    "ticker": "2331",
                    "side": "buy",
                    "quantity": 100,
                    "price_yen": buy_price,
                    "sector": "synthetic",
                },
            ],
        }
    )
    seed_ledger(app, ledger)
    service = LedgerStoreService(app)
    conversion = build_share_conversion_draft(
        service,
        ticker="2331",
        action_id="synthetic-consolidation",
        basis_date=NOW.date(),
        confirmed_at=NOW,
        now=NOW,
        source_ref="synthetic:confirmed",
        numerator=1,
        denominator=split_by,
        quantity_before=100,
        quantity_after=100 // split_by,
    )
    assert conversion is not None
    apply_draft(service, conversion, human_confirmed=True, now=NOW)
    seed_daily_bars(market, [("2331", NOW.date().isoformat(), price, float(split_by))])
    with closing(sqlite3.connect(market)) as connection, connection:
        connection.execute("UPDATE jquants_daily_bars SET ex_right_type='2'")
        connection.executemany(
            "INSERT INTO jquants_market_calendar VALUES (?, ?)",
            [
                ("2026-09-05", "0"),
                ("2026-09-06", "0"),
                ("2026-09-07", "1"),
            ],
        )
        add_source_coverage(
            connection,
            source="jquants_market_calendar",
            coverage_key="synthetic-odd-lot-calendar",
            min_date="2026-09-05",
            max_date="2026-09-07",
            record_count=3,
        )
    mocker.patch.object(dashboard, "datetime").now.return_value = NOW
    before = app.read_bytes(), market.read_bytes()

    output = tmp_path / "web-out"
    export_read_models(tmp_path, output)
    payload = json.loads((output / "views/portfolio-dashboard.json").read_text())

    assert payload["ledger_error"] is None
    assert payload["valuation_error"] is None
    assert payload["available_cash_yen"] == 600
    assert payload["deployed_cost_yen"] == deployed_cost
    assert payload["holdings_market_value_yen"] == displayed_value
    assert payload["holdings"][0]["unrealized_pnl_yen"] == pnl_yen
    assert payload["holdings"][0]["unrealized_pnl_pct"] == pnl_pct
    assert payload["unrealized_pnl_yen"] == pnl_yen
    assert payload["unrealized_pnl_pct"] == pnl_pct
    assert (app.read_bytes(), market.read_bytes()) == before


@pytest.mark.parametrize(
    ("state", "valuation_at", "expected"),
    [
        ("not_received", "2026-12-25T09:17:00+09:00", "2026-12-24"),
        ("not_received", "2026-12-25T18:00:00+09:00", "2026-12-24"),
        ("confirmed_ticker_missing", "2026-12-25T18:00:00+09:00", None),
        ("received_split", "2026-12-25T09:17:00+09:00", None),
        ("received_unknown_factor", "2026-12-25T09:17:00+09:00", None),
        ("confirmed_close", "2026-12-25T18:00:00+09:00", "2026-12-25"),
    ],
)
def test_materialize_values_reported_buy_using_latest_confirmed_share_basis(
    tmp_path, mocker, state, valuation_at, expected
):
    app, market = tmp_path / APPLICATION_DB_PATH, tmp_path / MARKET_DB_PATH
    now = datetime.fromisoformat(valuation_at)
    ledger = PortfolioLedgerDocument.model_validate(
        {
            "schema_version": 3,
            "portfolio_scope": "repository_only",
            "as_of": "2026-12-25T09:10:00+09:00",
            "events": [
                {
                    "type": "opening_balance",
                    "event_id": "cash",
                    "occurred_at": "2026-12-24T08:00:00+09:00",
                    "amount_yen": 1_000_000,
                },
                {
                    "type": "execution",
                    "event_id": "buy",
                    "execution_id": "buy",
                    "occurred_at": "2026-12-25T09:06:00+09:00",
                    "ticker": "9999",
                    "side": "buy",
                    "quantity": 200,
                    "price_yen": "1200",
                    "sector": "synthetic",
                },
            ],
        }
    )
    seed_ledger(app, ledger)
    seed_daily_bars(market, [("9999", "2026-12-24", 1234.0, 1.0)])
    with closing(sqlite3.connect(market)) as connection, connection:
        connection.executemany(
            "INSERT INTO jquants_market_calendar VALUES (?, '1')",
            [("2026-12-24",), ("2026-12-25",)],
        )
        add_source_coverage(
            connection,
            source="jquants_market_calendar",
            coverage_key="synthetic-calendar",
            min_date="2026-12-24",
            max_date="2026-12-25",
            record_count=2,
        )
        add_source_coverage(
            connection,
            source="jquants_daily_bars",
            coverage_key="native:2026-12-24",
            min_date="2026-12-24",
            max_date="2026-12-24",
            fetched_at_utc="2026-12-24T08:00:00+00:00",
        )
        if state in {"confirmed_ticker_missing", "confirmed_close"}:
            quote_ticker = "9999" if state == "confirmed_close" else "8888"
            connection.execute(
                "INSERT INTO jquants_daily_bars(ticker, traded_at, close, adjustment_factor) "
                "VALUES (?, '2026-12-25', 1250, 1.0)",
                (quote_ticker,),
            )
            add_source_coverage(
                connection,
                source="jquants_daily_bars",
                coverage_key="native:2026-12-25",
                min_date="2026-12-25",
                max_date="2026-12-25",
                fetched_at_utc="2026-12-25T08:00:00+00:00",
            )
        elif state in {"received_split", "received_unknown_factor"}:
            factor = 0.5 if state == "received_split" else None
            connection.execute(
                "INSERT INTO jquants_daily_bars(ticker, traded_at, close, adjustment_factor, ex_right_type) "
                "VALUES ('9999', '2026-12-25', NULL, ?, '1')",
                (factor,),
            )
    mocker.patch.object(dashboard, "datetime").now.return_value = now
    before = app.read_bytes(), market.read_bytes()
    output = tmp_path / "web-out"
    export_read_models(tmp_path, output)
    payload = json.loads((output / "views/portfolio-dashboard.json").read_text())

    mark = None if expected is None else 1234 if expected == "2026-12-24" else 1250
    holding = payload["holdings"][0]
    assert payload["ledger_error"] is None
    assert payload["valuation_error"] is None
    assert payload["ledger_as_of"] == ledger.as_of.isoformat()
    assert payload["available_cash_yen"] == 760_000
    assert holding["quantity"] == 200
    assert holding["deployed_cost_yen"] == 240_000
    # A first buy on the action day is already on that day's share basis.
    assert "quantity_unresolved" not in holding
    assert holding["market_price_as_of"] == payload["valuation_as_of"] == expected
    assert holding["market_value_yen"] == (None if mark is None else 200 * mark)
    assert payload["total_capital_yen"] == (None if mark is None else 760_000 + 200 * mark)
    assert payload["executions"][0]["price_yen"] == "1200"
    assert (app.read_bytes(), market.read_bytes()) == before


def test_dashboard_uses_one_clock_across_market_close(holding_case, monkeypatch):
    db, market, _ = holding_case
    before_close = datetime.fromisoformat("2026-09-07T15:29:59+09:00")
    close = datetime.fromisoformat("2026-09-07T15:30:00+09:00")
    instants = iter((before_close, close))

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            instant = next(instants)
            return instant if tz is None else instant.astimezone(tz)

    monkeypatch.setattr(dashboard, "datetime", Clock)
    # A second wall-clock read would admit the same-day bar across the close.
    monkeypatch.setattr(db_sources, "datetime", Clock)
    with closing(sqlite3.connect(market)) as connection, connection:
        connection.execute(
            "INSERT INTO jquants_daily_bars (ticker,traded_at,close,adjustment_factor) "
            "VALUES ('2331','2026-09-07',1400,1)"
        )
    before = db.read_bytes(), market.read_bytes()

    view = build_dashboard(DbLedgerSource(db, market), CurrentJpMarketSource())
    assert view.generated_at == before_close
    assert view.valuation_as_of == date(2026, 9, 4)
    assert view.holdings[0].market_value_yen == 200_000
    assert (db.read_bytes(), market.read_bytes()) == before


@pytest.mark.parametrize("missing", [False, True])
def test_dashboard_retains_realized_pnl_when_market_price_is_missing(holding_case, mocker, missing):
    db, market, _ = holding_case
    mocker.patch.object(dashboard, "datetime").now.return_value = NOW
    service = LedgerStoreService(db)
    draft = build_sell_execution_draft(
        service,
        occurred_at=datetime(2026, 7, 12, 10, tzinfo=ZoneInfo("Asia/Tokyo")),
        ticker="2331",
        quantity=100,
        price_yen=Decimal("1100"),
        decision_reference="synthetic-human-sale-note",
        now=NOW,
    )
    apply_draft(service, draft, human_confirmed=True, now=NOW)
    if missing:
        with closing(sqlite3.connect(market)) as connection, connection:
            connection.execute(
                "UPDATE jquants_daily_bars SET close=NULL,volume=1 WHERE traded_at='2026-09-04'"
            )
    view = build_dashboard(
        DbLedgerSource(db, market),
        CurrentJpMarketSource(),
    )
    assert view.realized_gross_pnl_yen == 6_000
    assert view.holdings[0].market_value_yen == (None if missing else 100_000)
    assert view.valuation_as_of == (None if missing else date(2026, 9, 4))
    assert view.total_capital_yen == (None if missing else 10_409_500)


def test_cash_only_dashboard_keeps_ledger_facts_without_inventing_a_quote_date(tmp_path, mocker):
    app, market = tmp_path / "app.sqlite", tmp_path / "absent-market.sqlite"
    ledger = load_portfolio_ledger(Path("tests/fixtures/portfolio-ledger/representative.yaml"))
    ledger = ledger.model_copy(update={"events": ledger.events[:2]})
    seed_ledger(app, ledger)
    for module in (db_sources, dashboard):
        mocker.patch.object(module, "datetime").now.return_value = NOW
    before = app.read_bytes()

    view = build_dashboard(DbLedgerSource(app, market), CurrentJpMarketSource())

    assert view.ledger_exists is True
    assert view.ledger_error is None
    assert view.valuation_error is None
    assert view.generated_at == NOW
    assert view.ledger_as_of == ledger.as_of  # An old last report does not expire known cash.
    assert view.available_cash_yen == view.total_capital_yen == 10_400_000
    assert view.reserved_cash_yen == view.holdings_market_value_yen == view.unrealized_pnl_yen == 0
    assert view.unrealized_pnl_pct is None  # No deployed-cost denominator.
    assert view.holdings == []
    assert view.valuation_as_of is None
    assert app.read_bytes() == before
    assert not market.exists()


def test_dashboard_anchors_elapsed_relative_expiry_to_its_known_last_valid_day(tmp_path, mocker):
    app, market = tmp_path / "app.sqlite", tmp_path / "absent-market.sqlite"
    payload = load_portfolio_ledger(
        Path("tests/fixtures/portfolio-ledger/representative.yaml")
    ).model_dump(mode="json")
    reservation = payload["events"][2]
    cases = (
        ("week", "2331", "今週中", "2026-06-05T15:30:00+09:00"),
        ("day", "2332", "本日中", "2026-06-03T00:00:00+09:00"),
        ("label-only", "2333", "今週中", None),
        ("absolute", "2334", "2026/06/05", "2026-06-05T15:30:00+09:00"),
    )
    payload["events"] = payload["events"][:2] + [
        {
            **reservation,
            "event_id": code,
            "reservation_id": code,
            "order_id": code,
            "ticker": ticker,
            "expiry_label": label,
            "expires_at": expiry,
        }
        for code, ticker, label, expiry in cases
    ]
    payload["as_of"] = "2026-06-02T10:00:00+09:00"
    ledger = PortfolioLedgerDocument.model_validate(payload)
    seed_ledger(app, ledger)
    clocks = [mocker.patch.object(module, "datetime") for module in (db_sources, dashboard)]

    def view_at(moment):
        for clock in clocks:
            clock.now.return_value = datetime.fromisoformat(moment)
        return build_dashboard(DbLedgerSource(app, market), CurrentJpMarketSource())

    original = app.read_bytes()
    before = view_at("2026-06-02T12:00:00+09:00")
    after = view_at("2026-06-08T09:00:00+09:00")
    assert before.ledger_error is after.ledger_error is None
    assert {row.reservation_id: row.expiry_label for row in before.reservations} == {
        code: label for code, _, label, _ in cases
    }
    assert {row.reservation_id: row.expiry_label for row in after.reservations} == {
        "week": "2026-06-05",
        "day": "2026-06-02",  # Exclusive midnight belongs to the previous JST day.
        "label-only": "今週中",
        "absolute": "2026/06/05",
    }
    assert [row.model_dump(exclude={"expiry_label"}) for row in before.reservations] == [
        row.model_dump(exclude={"expiry_label"}) for row in after.reservations
    ]
    assert before.reserved_cash_yen == after.reserved_cash_yen == 840_000
    assert before.available_cash_yen == after.available_cash_yen == 9_560_000
    assert before.executions == after.executions == []
    assert app.read_bytes() == original
    assert not market.exists()


@pytest.mark.parametrize(
    ("factor", "kind", "unresolved"),
    [
        (1.0, None, False),
        (None, None, False),
        (0.8, "3", False),
        (1.0, "3", False),
        (None, "3", False),
        (1.0, "unknown", True),
        (None, "unknown", True),
        (0.5, "1", True),
        (None, "1", True),
        (0.0, "1", True),
        (0.0, None, True),
        (-0.5, "1", True),
    ],
)
def test_reported_full_sale_does_not_turn_unresolved_share_units_into_cash_only_nav(
    holding_case, mocker, factor, kind, unresolved
):
    db, market, _ = holding_case
    service = LedgerStoreService(db)
    draft = build_sell_execution_draft(
        service,
        occurred_at=NOW,
        ticker="2331",
        quantity=200,
        price_yen=Decimal(550),
        execution_id="synthetic-full-sale",
    )
    apply_draft(service, draft, human_confirmed=True)
    with closing(sqlite3.connect(market)) as connection, connection:
        connection.execute(
            "UPDATE jquants_daily_bars SET adjustment_factor=?, ex_right_type=? "
            "WHERE traded_at='2026-09-04'",
            (factor, kind),
        )
    for module in (db_sources, dashboard):
        mocker.patch.object(module, "datetime").now.return_value = NOW
    before = db.read_bytes(), market.read_bytes()
    view = build_dashboard(DbLedgerSource(db, market), CurrentJpMarketSource())
    assert view.ledger_exists
    assert view.ledger_error is None
    assert view.holdings == []  # Do not invent an unreported replacement quantity.
    assert view.available_cash_yen == 10190500
    assert view.reserved_cash_yen == 119000
    assert view.ledger_as_of == NOW
    assert json.loads(view.model_dump_json())["holding_quantity_unresolved"] is unresolved
    sale = view.executions[0]
    assert (sale.side, sale.ticker) == ("sell", "2331")
    assert (sale.price_yen, sale.quantity) == ("550", 200)
    if unresolved:
        assert sale.gross_pnl_yen is None
        assert sale.purchase_lots == []
        assert view.valuation_error is not None
        assert "2331" in view.valuation_error
        assert "株数変更" in view.valuation_error
        assert view.total_capital_yen is view.holdings_market_value_yen is None
        assert view.realized_gross_pnl_yen is None
        assert view.cash_pct is view.reserved_pct is view.deployed_pct is None
        assert view.warnings == []
    else:
        assert view.valuation_error is None
        assert view.total_capital_yen == 10309500
        assert view.holdings_market_value_yen == 0
        assert view.realized_gross_pnl_yen == sale.gross_pnl_yen == -93000
        assert [lot.price_yen for lot in sale.purchase_lots] == ["1040", "990"]
    assert (db.read_bytes(), market.read_bytes()) == before


@pytest.mark.parametrize("consistent", [True, False], ids=["valid_append", "mismatched_identity"])
def test_dashboard_and_current_ledger_bind_the_same_event_identity(
    holding_case, monkeypatch, consistent
):
    db, market, ledger = holding_case

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW if tz is None else NOW.astimezone(tz)

    monkeypatch.setattr(dashboard, "datetime", Clock)
    baseline = build_dashboard(DbLedgerSource(db, market), CurrentJpMarketSource())
    event = ContributionEvent(
        type="contribution",
        event_id="fixture-contribution",
        occurred_at=ledger.as_of,
        amount_yen=57_123,
    )
    service = LedgerStoreService(db)
    original, head = service.load_with_head()
    assert original == ledger
    with closing(sqlite3.connect(db)) as connection, connection:
        row = _event_values(head + 1, event, len(ledger.events))
        if not consistent:
            # A typed payload with a different index ID is not an admitted ledger event.
            row = (row[0], "fixture-other-index-id", *row[2:])
        connection.execute("INSERT INTO ledger_event VALUES (?,?,?,?,?,?,?,?)", row)
    before = db.read_bytes(), market.read_bytes()

    if consistent:
        document, new_head = service.load_with_head()
        assert new_head == head + 1
        assert document.events == (*ledger.events, event)
    else:
        with pytest.raises(LedgerConflictError, match="ledger event identity differs"):
            service.load_with_head()

    view = build_dashboard(DbLedgerSource(db, market), CurrentJpMarketSource())
    assert view.ledger_exists
    if consistent:
        assert view.ledger_error is None
        assert baseline.available_cash_yen is not None
        assert baseline.total_capital_yen is not None
        assert view.available_cash_yen == baseline.available_cash_yen + event.amount_yen
        assert view.total_capital_yen == baseline.total_capital_yen + event.amount_yen
        assert view.holdings == baseline.holdings
    else:
        assert view.ledger_error == "保存済み台帳を読み取れません。"
        assert view.available_cash_yen is None
        assert view.total_capital_yen is None
        assert view.holdings == view.reservations == []
    assert (db.read_bytes(), market.read_bytes()) == before


@pytest.mark.parametrize(
    ("kind", "factor", "unmatched", "other_holding"),
    [
        ("1", 0.5, True, False),
        ("1", 0, True, False),
        ("1", None, True, False),
        (None, 0.5, True, False),
        ("unknown", 1.0, True, False),
        ("unknown", None, True, False),
        ("3", 0.5, False, False),
        ("3", None, False, False),
        (None, None, False, False),
        pytest.param("1", 0.5, True, True, id="independent-holding"),
    ],
)
def test_execution_history_only_hides_matching_for_a_sale_after_an_unrecorded_split(
    holding_case, tmp_path, mocker, capsys, kind, factor, unmatched, other_holding
):
    _, market, ledger = holding_case
    db = tmp_path / "partial-sale.sqlite"
    extra_buy = ExecutionEvent.model_validate(
        {
            "type": "execution",
            "event_id": "third-buy",
            "execution_id": "third-buy",
            "occurred_at": "2026-07-11T11:00:00+09:00",
            "ticker": "2331",
            "side": "buy",
            "quantity": 100,
            "price_yen": "950",
            "sector": "サービス業",
            "common_factors": ["labor-automation"],
        }
    )
    events = (*ledger.events, extra_buy)
    if other_holding:
        events += (
            extra_buy.model_copy(
                update={
                    "event_id": "independent-buy",
                    "execution_id": "independent-buy",
                    "ticker": "9999",
                    "price_yen": Decimal("500"),
                    "occurred_at": datetime(2026, 9, 4, 10, tzinfo=ZoneInfo("Asia/Tokyo")),
                }
            ),
        )
    seed_ledger(db, ledger.model_copy(update={"as_of": NOW, "events": events}))
    mocker.patch.object(dashboard, "datetime").now.return_value = NOW
    service = LedgerStoreService(db)
    for day, price in ((12, "1100"), (24, "600")):
        draft = build_sell_execution_draft(
            service,
            occurred_at=datetime(2026, 7, day, 10, tzinfo=ZoneInfo("Asia/Tokyo")),
            ticker="2331",
            quantity=100,
            price_yen=Decimal(price),
            now=NOW,
        )
        apply_draft(service, draft, human_confirmed=True, now=NOW)
    with closing(sqlite3.connect(market)) as connection, connection:
        connection.execute(
            "UPDATE jquants_daily_bars SET ex_right_type=?, adjustment_factor=? "
            "WHERE ticker='2331' AND traded_at='2026-07-20'",
            (kind, factor),
        )
        # Missing a current close is not itself a reason to hide realized matches.
        connection.execute("UPDATE jquants_daily_bars SET close=NULL WHERE traded_at='2026-09-04'")
    if other_holding:
        seed_daily_bars(market, [("9999", "2026-09-04", 520.0, 1.0)])
    before = db.read_bytes(), market.read_bytes()

    view = build_dashboard(DbLedgerSource(db, market), CurrentJpMarketSource())
    late, early = [entry for entry in view.executions if entry.side == "sell"]
    mocker.patch.object(portfolio_cli, "MARKET_DB_PATH", market)
    assert portfolio_cli.main(["ledger", "--db", str(db)], now=NOW) == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    cli = yaml.safe_load(captured.out)
    assert cli["realized_gross_pnl_yen"] == view.realized_gross_pnl_yen
    # The reported partial sale does not prove the remaining share units.
    row = next(item for item in view.holdings if item.ticker == "2331")
    assert (row.ticker, row.quantity, row.deployed_cost_yen) == ("2331", 100, 95_000)
    if unmatched:
        assert row.market_price_yen is None
    public_holdings = {item["ticker"]: item for item in view.model_dump(mode="json")["holdings"]}
    cli_holdings = {item["ticker"]: item for item in cli["holdings"]}
    for recorded in (public_holdings["2331"], cli_holdings["2331"]):
        if unmatched:
            assert recorded["quantity_unresolved"] is True
        else:
            assert "quantity_unresolved" not in recorded
    if other_holding:
        other = next(item for item in view.holdings if item.ticker == "9999")
        assert (other.quantity, other.deployed_cost_yen, other.market_value_yen) == (
            100,
            50_000,
            52_000,
        )
        assert "quantity_unresolved" not in public_holdings["9999"]
        assert "quantity_unresolved" not in cli_holdings["9999"]
    assert cli["available_cash_yen"] == view.available_cash_yen
    assert cli["reserved_cash_yen"] == view.reserved_cash_yen
    assert view.holding_quantity_unresolved is False  # Separate from an apparently closed holding.
    assert view.valuation_error is None
    assert (late.occurred_on, late.quantity, late.price_yen) == (date(2026, 7, 24), 100, "600")
    if unmatched:
        assert view.realized_gross_pnl_yen is None
        assert late.gross_pnl_yen is None
        assert not late.purchase_lots
    else:
        assert late.gross_pnl_yen == 60_000 - 99_000
        assert view.realized_gross_pnl_yen == -33_000
        assert [(lot.price_yen, lot.quantity, lot.cost_yen) for lot in late.purchase_lots] == [
            ("990", "100", 99_000)
        ]
    assert early.gross_pnl_yen == 6_000
    assert [(lot.price_yen, lot.quantity, lot.cost_yen) for lot in early.purchase_lots] == [
        ("1040", "100", 104_000)
    ]
    # A quote-only error after the unit check must not discard the proven
    # realized match of the earlier sale or mark an independent holding.
    mocker.patch.object(
        valuation, "read_unadjusted_closes", side_effect=sqlite3.OperationalError("synthetic")
    )
    failed = build_dashboard(DbLedgerSource(db, market), CurrentJpMarketSource())
    assert failed.valuation_error == "市場評価を読み取れません。"
    assert failed.holding_quantity_unresolved is False
    assert failed.realized_gross_pnl_yen == view.realized_gross_pnl_yen
    assert failed.executions == view.executions
    assert failed.available_cash_yen == view.available_cash_yen
    assert failed.reserved_cash_yen == view.reserved_cash_yen
    assert {item.ticker: item.quantity_unresolved for item in failed.holdings} == {
        item.ticker: item.quantity_unresolved for item in view.holdings
    }
    assert all(item.market_value_yen is None for item in failed.holdings)

    assert (db.read_bytes(), market.read_bytes()) == before


@pytest.mark.parametrize(
    ("sold", "reentry", "unresolved"), [(100, False, True), (200, True, False)]
)
def test_received_share_action_after_sale_marks_only_the_open_share_basis(
    holding_case, tmp_path, mocker, capsys, sold, reentry, unresolved
):
    _, market, ledger = holding_case
    db = tmp_path / "new-episode.sqlite"
    sale = ExecutionEvent.model_validate(
        dict(
            type="execution",
            event_id="first-sale",
            execution_id="first-sale",
            occurred_at="2026-07-12T10:00:00+09:00",
            ticker="2331",
            side="sell",
            quantity=sold,
            price_yen="1100",
        )
    )
    holdings = dict(sector="サービス業", common_factors=("labor-automation",))
    extra = ExecutionEvent.model_validate(
        dict(
            type="execution",
            event_id="reentry",
            execution_id="reentry",
            occurred_at="2026-07-24T10:00:00+09:00",
            ticker="2331",
            side="buy",
            quantity=100,
            price_yen="500",
            **holdings,
        )
    )
    other = extra.model_copy(
        update={"event_id": "other-buy", "execution_id": "other-buy", "ticker": "9999"}
    )
    events = (*ledger.events, sale, *((extra,) if reentry else ()), other)
    seed_ledger(db, ledger.model_copy(update={"as_of": NOW, "events": events}))
    # Provide a full unaffected quote basis for the independent holding.
    seed_daily_bars(
        market,
        [
            ("9999", (date(2026, 7, 24) + timedelta(days=i)).isoformat(), 520.0, 1.0)
            for i in range(43)
            if (date(2026, 7, 24) + timedelta(days=i)).weekday() < 5
        ],
    )
    with closing(sqlite3.connect(market)) as connection, connection:
        connection.execute(
            "UPDATE jquants_daily_bars SET adjustment_factor=.5,ex_right_type='1' "
            "WHERE ticker='2331' AND traded_at='2026-07-20'"
        )
    mocker.patch.object(dashboard, "datetime").now.return_value = NOW
    before = db.read_bytes(), market.read_bytes()
    view = build_dashboard(DbLedgerSource(db, market), CurrentJpMarketSource())
    mocker.patch.object(portfolio_cli, "MARKET_DB_PATH", market)
    assert portfolio_cli.main(["ledger", "--db", str(db)], now=NOW) == 0
    cli = yaml.safe_load(capsys.readouterr().out)
    row = next(item for item in view.holdings if item.ticker == "2331")
    assert row.quantity == 100
    assert row.quantity_unresolved is unresolved
    assert row.deployed_cost_yen == (50_000 if reentry else 99_000)
    assert row.market_value_yen == (None if unresolved else 100_000)
    actual = next(item for item in cli["holdings"] if item["ticker"] == "2331")
    assert actual.get("quantity_unresolved", False) is unresolved
    other_holding = next(item for item in view.holdings if item.ticker == "9999")
    assert not other_holding.quantity_unresolved
    assert other_holding.market_value_yen == 52_000
    assert (
        view.realized_gross_pnl_yen
        == cli["realized_gross_pnl_yen"]
        == (17_000 if reentry else 6_000)
    )
    assert view.available_cash_yen == cli["available_cash_yen"]
    assert view.holding_quantity_unresolved is False
    assert view.valuation_error is None
    assert (db.read_bytes(), market.read_bytes()) == before


@pytest.mark.parametrize(
    ("mode", "unresolved", "quantity", "cost", "gross", "cash"),
    [
        ("same-day", True, 100, 70_000, None, 10_120_500),
        ("later-day", True, 100, 70_000, None, 10_120_500),
        ("partial-sell", True, 100, 70_000, None, 10_130_500),
        ("other-ticker", True, 100, 70_000, None, 10_120_500),
        ("confirmed", False, 300, 169_000, 6_000, 10_120_500),
        ("confirmed-close", False, 100, 70_000, 17_000, 10_230_500),
        ("closed-gap", False, 100, 70_000, -93_000, 10_120_500),
        ("rights", False, 100, 70_000, -93_000, 10_120_500),
        ("unread", True, 100, 70_000, None, 10_120_500),
    ],
)
def test_reopened_ticker_inherits_unresolved_apparent_close_before_next_sale(
    holding_case, tmp_path, mocker, mode, unresolved, quantity, cost, gross, cash
):
    _, market, ledger = holding_case
    db = tmp_path / "reentry.sqlite"
    now = NOW + timedelta(days=1) if mode == "later-day" else NOW
    ticker = "5678" if mode == "other-ticker" else "2331"
    sale = ExecutionEvent.model_validate(
        dict(
            type="execution",
            event_id="reported-full-sale",
            execution_id="reported-full-sale",
            occurred_at="2026-09-03T10:00:00+09:00"
            if mode == "closed-gap"
            else "2026-09-07T10:00:00+09:00",
            ticker="2331",
            side="sell",
            quantity=400 if mode == "confirmed-close" else 200,
            price_yen="550",
        )
    )
    buy = ExecutionEvent.model_validate(
        dict(
            type="execution",
            event_id="reported-reentry",
            execution_id="reported-reentry",
            occurred_at="2026-09-08T12:00:00+09:00"
            if mode == "later-day"
            else "2026-09-07T12:00:00+09:00",
            ticker=ticker,
            side="buy",
            quantity=200 if mode == "partial-sell" else 100,
            price_yen="700",
            sector="サービス業",
            common_factors=("labor-automation",),
        )
    )
    events = (*ledger.events, sale, buy)
    if mode == "partial-sell":
        events += (
            sale.model_copy(
                update={
                    "event_id": "partial-after-reentry",
                    "execution_id": "partial-after-reentry",
                    "occurred_at": datetime(2026, 9, 7, 14, tzinfo=ZoneInfo("Asia/Tokyo")),
                    "quantity": 100,
                    "price_yen": Decimal(800),
                }
            ),
        )
    if mode in {"confirmed", "confirmed-close"}:
        conversion = ShareConversionEvent.model_validate(
            dict(
                type="share_conversion",
                event_id="confirmed-split",
                action_id="confirmed-split",
                ticker="2331",
                occurred_at="2026-09-04T00:00:00+09:00",
                occurred_on="2026-09-04",
                confirmed_at="2026-09-04T12:00:00+09:00",
                numerator=2,
                denominator=1,
                quantity_before=200,
                quantity_after=400,
                source_ref="synthetic-confirmed-conversion",
            )
        )
        events = (*ledger.events, conversion, sale, buy)
    document = PortfolioLedgerDocument.model_validate(
        ledger.model_dump(mode="python")
        | {
            "schema_version": 4
            if mode in {"confirmed", "confirmed-close"}
            else ledger.schema_version,
            "as_of": now,
            "events": [event.model_dump(mode="json") for event in events],
        }
    )
    seed_ledger(db, document)
    with closing(sqlite3.connect(market)) as connection, connection:
        connection.execute(
            "UPDATE jquants_daily_bars SET adjustment_factor=.5, ex_right_type=? "
            "WHERE ticker='2331' AND traded_at='2026-09-04'",
            ("3" if mode == "rights" else "1",),
        )
    mocker.patch.object(dashboard, "datetime").now.return_value = now
    before = db.read_bytes(), market.read_bytes()

    view = build_dashboard(
        DbLedgerSource(db, None if mode == "unread" else market), CurrentJpMarketSource()
    )
    assert view.holding_quantity_unresolved is unresolved
    assert view.ledger_error is None
    assert view.realized_gross_pnl_yen == gross
    assert (view.available_cash_yen, view.reserved_cash_yen) == (cash, 119_000)
    row = next(item for item in view.holdings if item.ticker == ticker)
    assert (row.quantity, row.deployed_cost_yen) == (quantity, cost)
    assert row.quantity_unresolved is (unresolved and ticker == "2331")
    wire = next(
        item for item in view.model_dump(mode="json")["holdings"] if item["ticker"] == ticker
    )
    assert wire.get("quantity_unresolved", False) is row.quantity_unresolved
    sales = [item for item in view.executions if item.side == "sell"]
    first_sale = sales[-1]
    assert first_sale.quantity == (400 if mode == "confirmed-close" else 200)
    assert first_sale.price_yen == "550"
    assert first_sale.gross_pnl_yen == gross
    if unresolved:
        assert view.total_capital_yen is None
        assert all(sale.gross_pnl_yen is None and not sale.purchase_lots for sale in sales)
    elif mode in {"confirmed", "confirmed-close"}:
        assert first_sale.purchase_lots[0].quantity == "200"
        assert first_sale.purchase_lots[0].price_yen == "1040"
        assert first_sale.purchase_lots[0].converted
    assert (db.read_bytes(), market.read_bytes()) == before


def _whole_yen_ratio_view(tmp_path, mocker, *, buy_price, opening_cash, price, reservation=None):
    db, market = tmp_path / "app.sqlite", tmp_path / "market.sqlite"
    ledger = PortfolioLedgerDocument.model_validate(
        {
            "schema_version": 3,
            "portfolio_scope": "repository_only",
            "as_of": NOW,
            "events": [
                {
                    "type": "opening_balance",
                    "event_id": "opening",
                    "occurred_at": "2026-09-04T08:00:00+09:00",
                    "amount_yen": opening_cash,
                },
                {
                    "type": "execution",
                    "event_id": "buy",
                    "execution_id": "buy",
                    "ticker": "2331",
                    "side": "buy",
                    "quantity": 100,
                    "price_yen": str(buy_price),
                    "sector": "synthetic",
                    "common_factors": ["synthetic-factor"],
                    "occurred_at": "2026-09-04T09:15:00+09:00",
                },
                *(
                    [
                        {
                            "type": "reservation",
                            "event_id": "reserved",
                            "reservation_id": "reserved",
                            "order_id": "reserved",
                            "ticker": reservation[0],
                            "sector": "synthetic",
                            "common_factors": ["synthetic-factor"],
                            "quantity": 100,
                            "price_guard_yen": str(reservation[1]),
                            "occurred_at": "2026-09-07T09:15:00+09:00",
                        }
                    ]
                    if reservation is not None
                    else []
                ),
            ],
        }
    )
    seed_ledger(db, ledger)
    seed_daily_bars(
        market,
        [("2331", "2026-09-04", buy_price, 1.0), ("2331", NOW.date().isoformat(), price, 1.0)],
    )
    with closing(sqlite3.connect(market)) as connection, connection:
        connection.executemany(
            "INSERT INTO jquants_market_calendar VALUES (?, ?)",
            [
                ("2026-09-04", "1"),
                ("2026-09-05", "0"),
                ("2026-09-06", "0"),
                (NOW.date().isoformat(), "1"),
            ],
        )
        add_source_coverage(
            connection,
            source="jquants_market_calendar",
            coverage_key="synthetic-calendar",
            min_date="2026-09-04",
            max_date=NOW.date().isoformat(),
            record_count=4,
        )
        add_source_coverage(
            connection,
            source="jquants_daily_bars",
            coverage_key="native:2026-09-07",
            min_date=NOW.date().isoformat(),
            max_date=NOW.date().isoformat(),
            fetched_at_utc="2026-09-07T08:00:00+00:00",
            record_count=1,
        )
    mocker.patch.object(dashboard, "datetime").now.return_value = NOW
    before = db.read_bytes(), market.read_bytes()
    source = DbLedgerSource(db, market)
    view = build_dashboard(source, CurrentJpMarketSource())
    portfolio = source.snapshot(now=NOW)
    assert portfolio is not None
    assert (db.read_bytes(), market.read_bytes()) == before
    assert view.valuation_error is None
    return view, portfolio.snapshot


@pytest.mark.parametrize(("price", "pnl", "expected"), [(2009, 900, 0.45), (1991, -900, -0.45)])
def test_exact_yen_marks_keep_half_step_pnl_until_one_decimal_formatter(
    tmp_path, mocker, price, pnl, expected
):
    view, _ = _whole_yen_ratio_view(
        tmp_path, mocker, buy_price=2000, opening_cash=1_000_000, price=price
    )
    assert view.holdings[0].market_value_yen == price * 100
    assert view.holdings[0].unrealized_pnl_yen == pnl
    assert view.unrealized_pnl_yen == pnl
    assert view.holdings[0].unrealized_pnl_pct == expected
    assert view.unrealized_pnl_pct == expected


@pytest.mark.parametrize(
    ("available", "display_ratio"),
    [(1_994_600, 19.9), (1_995_000, 20.0), (1_999_000, 20.0), (2_000_000, 20.0)],
)
def test_dry_powder_threshold_remains_unrounded(tmp_path, mocker, available, display_ratio):
    view, snapshot = _whole_yen_ratio_view(
        tmp_path,
        mocker,
        buy_price=80000,
        opening_cash=available + 8_000_000,
        price=(10_000_000 - available) // 100,
    )
    assert view.total_capital_yen == 10_000_000
    assert view.available_cash_yen == available
    warnings = [w for w in view.warnings if w.code == "portfolio.dry-powder"]
    assert len(warnings) == int(available < 2_000_000)
    if warnings:
        assert warnings[0].actual_pct == display_ratio
        assert warnings[0].warning_pct == 20
        saved = next(
            w
            for w in snapshot_to_payload(snapshot)["warnings"]
            if w["code"] == "portfolio.dry-powder"
        )
        assert saved["actual_pct"] == round(100 * available / 10_000_000, 2)
        assert "exposure_yen" not in saved
    assert view.cash_pct == display_ratio


@pytest.mark.parametrize(
    ("price", "display_ratio", "warns"),
    [(10_000, 10.0, False), (10_001, 10.0, True), (10_046, 10.0, True), (10_051, 10.1, True)],
)
def test_same_exposure_and_deployed_amount_use_one_display_rounding(
    tmp_path, mocker, price, display_ratio, warns
):
    view, snapshot = _whole_yen_ratio_view(
        tmp_path, mocker, buy_price=price, opening_cash=10_000_000, price=price
    )
    assert view.total_capital_yen == 10_000_000
    assert view.deployed_pct == display_ratio
    warnings = [w for w in view.warnings if w.scope == "ticker"]
    assert len(warnings) == int(warns)
    if warns:
        assert warnings[0].actual_pct == display_ratio
        assert warnings[0].warning_pct == 10
        saved = next(w for w in snapshot_to_payload(snapshot)["warnings"] if w["scope"] == "ticker")
        assert saved["actual_pct"] == round(price / 1000, 2)
        assert "exposure_yen" not in saved


@pytest.mark.parametrize(
    ("price", "reservation", "deployed", "expected"),
    [
        (10_000, ("2331", 60), 10.0, {("ticker", "2331"): 10.1}),
        (
            35_046,
            None,
            35.0,
            {("ticker", "2331"): 35.0, ("common_factor", "synthetic-factor"): 35.0},
        ),
        (
            40_040,
            ("8929", 6),
            40.0,
            {
                ("ticker", "2331"): 40.0,
                ("sector", "synthetic"): 40.0,
                ("common_factor", "synthetic-factor"): 40.0,
            },
        ),
        (
            40_040,
            ("8929", 20),
            40.0,
            {
                ("ticker", "2331"): 40.0,
                ("sector", "synthetic"): 40.1,
                ("common_factor", "synthetic-factor"): 40.1,
            },
        ),
    ],
)
def test_concentration_uses_each_exact_scope_including_buy_reservations(
    tmp_path, mocker, price, reservation, deployed, expected
):
    view, snapshot = _whole_yen_ratio_view(
        tmp_path,
        mocker,
        buy_price=price,
        opening_cash=10_000_000,
        price=price,
        reservation=reservation,
    )
    assert view.total_capital_yen == 10_000_000
    assert view.deployed_pct == deployed
    assert view.reserved_cash_yen == (0 if reservation is None else reservation[1] * 100)
    assert {(w.scope, w.key): w.actual_pct for w in view.warnings} == expected
    for warning in snapshot_to_payload(snapshot)["warnings"]:
        raw_exposure = price * 100 + (
            reservation[1] * 100
            if reservation is not None
            and (warning["scope"] != "ticker" or reservation[0] == "2331")
            else 0
        )
        assert warning["actual_pct"] == round(raw_exposure * 100 / 10_000_000, 2)
        assert "exposure_yen" not in warning


def test_warning_retains_sub_yen_exposure_until_display_projection(tmp_path, mocker):
    view, snapshot = _whole_yen_ratio_view(
        tmp_path, mocker, buy_price=10_046, opening_cash=10_000_000, price=10_045.9999
    )
    warning = next(w for w in snapshot.warnings if w.scope == "ticker")
    assert warning.exposure_yen == Decimal("1004599.99")
    assert warning.actual_pct == 10.05
    assert view.deployed_pct == 10.0
    assert next(w for w in view.warnings if w.scope == "ticker").actual_pct == view.deployed_pct


@pytest.mark.parametrize("kind", ["1", "3"])
@pytest.mark.parametrize("failure", ["none", "missing", "unit_read"])
def test_market_failure_cannot_restore_closed_sale_nav_or_matched_lots(
    holding_case, tmp_path, mocker, monkeypatch, kind, failure
):
    db, market, _ = holding_case
    service = LedgerStoreService(db)
    draft = build_sell_execution_draft(
        service,
        occurred_at=NOW,
        ticker="2331",
        quantity=200,
        price_yen=Decimal(550),
        execution_id="synthetic-full-sale",
    )
    apply_draft(service, draft, human_confirmed=True)
    with closing(sqlite3.connect(market)) as connection, connection:
        connection.execute(
            "UPDATE jquants_daily_bars SET adjustment_factor=.5, ex_right_type=? "
            "WHERE traded_at='2026-09-04'",
            (kind,),
        )
    mocker.patch.object(dashboard, "datetime").now.return_value = NOW
    before = db.read_bytes(), market.read_bytes()
    names = CurrentJpMarketSource()
    source = DbLedgerSource(db, market)
    observed = build_dashboard(source, names)
    assert observed.holding_quantity_unresolved is (kind == "1")
    assert observed.realized_gross_pnl_yen == (None if kind == "1" else -93_000)
    if failure == "none":
        failed = build_dashboard(DbLedgerSource(db, None), names)
    elif failure == "missing":
        failed = build_dashboard(DbLedgerSource(db, tmp_path / "missing"), names)
    else:
        with monkeypatch.context() as patch:
            patch.setattr(
                execution_matching,
                "unmatched_share_actions",
                mocker.Mock(side_effect=sqlite3.OperationalError("synthetic")),
            )
            failed = build_dashboard(source, names)
    assert (
        failed.available_cash_yen,
        failed.reserved_cash_yen,
        failed.ledger_as_of,
        failed.reservations,
    ) == (
        observed.available_cash_yen,
        observed.reserved_cash_yen,
        observed.ledger_as_of,
        observed.reservations,
    )
    assert failed.available_cash_yen == 10_190_500
    assert failed.reserved_cash_yen == 119_000
    assert failed.ledger_error is None
    assert failed.valuation_error is not None
    assert failed.holding_quantity_unresolved
    assert failed.holdings == []
    assert failed.total_capital_yen is failed.holdings_market_value_yen is None
    assert failed.realized_gross_pnl_yen is None
    assert failed.cash_pct is failed.reserved_pct is failed.deployed_pct is None
    assert failed.warnings == []
    failed_sale, observed_sale = failed.executions[0], observed.executions[0]
    assert (failed_sale.ticker, failed_sale.side, failed_sale.quantity, failed_sale.price_yen) == (
        observed_sale.ticker,
        observed_sale.side,
        observed_sale.quantity,
        observed_sale.price_yen,
    )
    assert failed_sale.gross_pnl_yen is None
    assert failed_sale.purchase_lots == []
    assert build_dashboard(source, names) == observed  # a successful retry restores exact evidence
    assert (db.read_bytes(), market.read_bytes()) == before


@pytest.mark.parametrize("closed", [False, True])
def test_market_failure_distinguishes_carried_and_intraday_sales(
    holding_case, tmp_path, mocker, closed
):
    _, _, ledger = holding_case
    db = tmp_path / "mixed-sales.sqlite"
    events = list(ledger.events)

    def execution(identity, ticker, when, side, quantity, price):
        return ExecutionEvent.model_validate(
            dict(
                type="execution",
                event_id=identity,
                execution_id=identity,
                occurred_at=when,
                ticker=ticker,
                side=side,
                quantity=quantity,
                price_yen=price,
                **({"sector": "サービス業"} if side == "buy" else {}),
            )
        )

    # One previously acquired holding, one independent intraday settlement,
    # and a new purchase whose first day has no carried share interval.
    events.extend(
        (
            execution(
                "prior-sale",
                "2331",
                "2026-07-12T10:00:00+09:00",
                "sell",
                200 if closed else 100,
                "1100",
            ),
            execution("same-day-buy", "9999", "2026-09-07T10:00:00+09:00", "buy", 100, "100"),
            execution("same-day-sale", "9999", "2026-09-07T11:00:00+09:00", "sell", 100, "150"),
            execution("new-holding", "9998", "2026-09-07T10:00:00+09:00", "buy", 100, "100"),
        )
    )
    seed_ledger(
        db,
        ledger.model_copy(
            update={
                "as_of": NOW,
                "events": tuple(sorted(events, key=lambda event: event.occurred_at)),
            }
        ),
    )
    before = db.read_bytes()
    mocker.patch.object(dashboard, "datetime").now.return_value = NOW
    view = build_dashboard(DbLedgerSource(db, None), CurrentJpMarketSource())
    assert view.ledger_error is None
    assert view.valuation_error == "市場データを読めず、株数変更の有無を照合できません。"
    assert view.realized_gross_pnl_yen is None
    assert view.holding_quantity_unresolved is closed
    assert view.total_capital_yen is None
    sales = {item.ticker: item for item in view.executions if item.side == "sell"}
    assert sales["2331"].gross_pnl_yen is None
    assert sales["2331"].purchase_lots == []
    assert sales["9999"].gross_pnl_yen == 5000
    assert len(sales["9999"].purchase_lots) == 1
    holdings = {item.ticker: item for item in view.holdings}
    assert holdings["9998"].quantity == 100
    assert holdings["9998"].quantity_unresolved is False
    if closed:
        assert "2331" not in holdings
    else:
        assert holdings["2331"].quantity == 100
        assert holdings["2331"].deployed_cost_yen == 99000
        assert holdings["2331"].quantity_unresolved is True
    assert db.read_bytes() == before


@pytest.mark.parametrize("mode", ["intraday", "buy_only", "carried_buy"])
def test_no_market_does_not_invent_actions_or_hide_same_day_facts(tmp_path, mocker, mode):
    db = tmp_path / "trade.sqlite"
    document = load_portfolio_ledger(Path("tests/fixtures/portfolio-ledger/representative.yaml"))
    buy = ExecutionEvent.model_validate(
        dict(
            type="execution",
            event_id="buy",
            execution_id="buy",
            ticker="2331",
            side="buy",
            quantity=100,
            price_yen="100",
            sector="サービス業",
            occurred_at="2026-09-04T10:00:00+09:00"
            if mode == "carried_buy"
            else "2026-09-07T10:00:00+09:00",
        )
    )
    events = (*document.events[:2], buy)
    if mode == "intraday":
        sale = ExecutionEvent.model_validate(
            dict(
                type="execution",
                event_id="sell",
                execution_id="sell",
                ticker="2331",
                occurred_at="2026-09-07T11:00:00+09:00",
                side="sell",
                quantity=100,
                price_yen="150",
            )
        )
        events += (sale,)
    seed_ledger(db, document.model_copy(update={"as_of": NOW, "events": events}))
    before = db.read_bytes()
    mocker.patch.object(dashboard, "datetime").now.return_value = NOW
    view = build_dashboard(DbLedgerSource(db, None), CurrentJpMarketSource())
    assert view.holding_quantity_unresolved is False
    if mode == "intraday":
        assert view.realized_gross_pnl_yen == 5000
        assert view.executions[0].gross_pnl_yen == 5000
        assert len(view.executions[0].purchase_lots) == 1
        assert view.total_capital_yen == 10_405_000
        assert view.valuation_error is None
        assert view.holdings == []
    else:
        assert view.realized_gross_pnl_yen == 0
        assert view.total_capital_yen is None
        assert view.holdings[0].quantity == 100
        assert view.holdings[0].quantity_unresolved is (mode == "carried_buy")
        assert (view.valuation_error is not None) is (mode == "carried_buy")
    assert db.read_bytes() == before
