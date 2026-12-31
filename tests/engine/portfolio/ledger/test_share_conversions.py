"""Confirmed whole-share conversions preserve capital, order facts and existing entries."""

import sqlite3
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from fractions import Fraction
from functools import partial

import pytest
import yaml
from tests.engine.portfolio.holdings.test_current_quotes import _seed_calendar
from tests.helpers.db_seed import seed_ledger
from tests.helpers.screening_sqlite import seed_daily_bars

from baibai_engine.cli.portfolio import main
from baibai_engine.machine_analysis.observations.prices.price_models import JQuantsDailyBar
from baibai_engine.portfolio.holdings.valuation import current_portfolio, prepare_holding_history
from baibai_engine.portfolio.ledger.drafts import (
    apply_draft,
    build_broker_fact_draft,
    build_sell_execution_draft,
    build_share_conversion_draft,
    load_draft,
)
from baibai_engine.portfolio.ledger.events import (
    PortfolioLedgerDocument,
    PortfolioLedgerError,
    replay_events_through,
)
from baibai_engine.portfolio.ledger.store import LedgerStoreService
from baibai_web.readmodel.builders import dashboard
from baibai_web.sources.db_sources import CurrentJpMarketSource, DbLedgerSource

NOW = datetime.fromisoformat("2026-10-05T18:00:00+09:00")
BASIS = date(2026, 10, 2)


def _ledger(*, lots=1):
    events = [
        dict(
            type="opening_balance",
            event_id="cash",
            occurred_at="2026-10-01T08:00:00+09:00",
            amount_yen=1000000,
        )
    ]
    events += [
        dict(
            type="execution",
            event_id=f"buy-{i}",
            execution_id=f"buy-{i}",
            occurred_at=f"2026-10-01T10:0{i}:00+09:00",
            ticker="1234",
            side="buy",
            quantity=100,
            price_yen=1000 + i,
            sector="synthetic",
        )
        for i in range(lots)
    ]
    return PortfolioLedgerDocument.model_validate(
        dict(schema_version=3, portfolio_scope="repository_only", as_of=NOW, events=events)
    )


def _service(tmp_path, *, lots=1, document=None):
    path = tmp_path / "app.sqlite"
    seed_ledger(path, _ledger(lots=lots) if document is None else document)
    return LedgerStoreService(path)


def _draft(service, **overrides):
    args = dict(
        action_id="split-1234-20261002",
        ticker="1234",
        basis_date=BASIS,
        numerator=2,
        denominator=1,
        quantity_before=100,
        quantity_after=200,
        confirmed_at=NOW,
        source_ref="synthetic:human-confirmed",
    )
    args.update(overrides)
    args.setdefault("now", args["confirmed_at"])
    return build_share_conversion_draft(service, **args)


def _apply(service, **overrides):
    draft = _draft(service, **overrides)
    assert draft is not None
    apply_draft(service, draft, human_confirmed=True, now=draft.replacement.as_of)
    return service.load()


def _state(service):
    document = service.load()
    return replay_events_through(document.events, document.as_of)


def _sell(service, quantity, identity, *, when=NOW):
    draft = build_sell_execution_draft(
        service,
        occurred_at=when,
        ticker="1234",
        quantity=quantity,
        price_yen=Decimal(550),
        execution_id=identity,
    )
    assert draft is not None
    apply_draft(service, draft, human_confirmed=True)


@pytest.mark.parametrize(("n", "d", "after"), [(2, 1, 200), (3, 1, 300), (1, 2, 50)])
def test_conversion_keeps_cash_total_cost_and_existing_events(tmp_path, n, d, after):
    service = _service(tmp_path)
    source, head = service.load_with_head()
    with closing(sqlite3.connect(tmp_path / "app.sqlite")) as connection:
        before = connection.execute(
            "SELECT append_seq,event_id,payload FROM ledger_event ORDER BY append_seq"
        ).fetchall()
    document = _apply(service, numerator=n, denominator=d, quantity_after=after)
    state = _state(service)
    assert sum(lot.quantity for lot in state.lots["1234"]) == after
    assert sum(lot.cost_yen for lot in state.lots["1234"]) == 100000
    assert (
        state.available_cash_yen,
        state.realized_gross_pnl_yen,
        state.confirmed_tax_yen,
        state.confirmed_income_yen,
    ) == (900000, 0, 0, 0)
    assert document.schema_version == 4
    with closing(sqlite3.connect(tmp_path / "app.sqlite")) as connection:
        assert (
            connection.execute(
                "SELECT append_seq,event_id,payload FROM ledger_event WHERE append_seq<=? ORDER BY append_seq",
                (head,),
            ).fetchall()
            == before
        )
    assert service.load_with_head() == (document, head + 1)
    assert document.events[:-1] == source.events
    assert source.schema_version == 3
    assert (
        prepare_holding_history(document, now=NOW).open_by_ticker["1234"].first_buy
        == source.events[1]
    )


@pytest.mark.parametrize("chunks", [(100, 100, 100), (200, 100), (300,)])
def test_three_split_partial_sales_allocate_original_fifo_cost_once(tmp_path, chunks):
    service = _service(tmp_path)
    _apply(service, numerator=3, quantity_after=300)
    sold = 0
    for i, quantity in enumerate(chunks):
        _sell(service, quantity, f"sale-{i}")
        sold += quantity
        state = _state(service)
        cost = 100000 * sold // 300
        assert state.realized_gross_pnl_yen == sold * 550 - cost
        assert sum(lot.cost_yen for lot in state.lots["1234"]) == 100000 - cost
    assert state.available_cash_yen == 1065000
    assert state.realized_gross_pnl_yen == 65000


def test_consolidation_keeps_fractional_fifo_pieces_and_records_odd_lot_facts(tmp_path):
    service = _service(tmp_path, lots=3)
    _apply(service, numerator=1, denominator=3, quantity_before=300, quantity_after=100)
    assert [lot.quantity for lot in _state(service).lots["1234"]] == [Fraction(100, 3)] * 3
    _sell(service, 50, "first")
    state = _state(service)
    assert sum(lot.quantity for lot in state.lots["1234"]) == 50
    assert sum(lot.cost_yen for lot in state.lots["1234"]) == 150250
    _sell(service, 50, "second")
    assert _state(service).lots["1234"] == []
    assert _state(service).realized_gross_pnl_yen == 55000 - 300300
    rows = replay_events_through(service.load().events, NOW, include_executions=True).executions
    first, second = [row for row in rows if row.event.side == "sell"]
    assert [lot.purchase.execution_id for lot in first.purchase_lots] == ["buy-0", "buy-1"]
    assert [lot.quantity for lot in first.purchase_lots] == [Fraction(100, 3), Fraction(50, 3)]
    assert all(lot.converted for lot in (*first.purchase_lots, *second.purchase_lots))
    assert [lot.cost_yen for lot in first.purchase_lots] == [100000, 50050]
    assert first.gross_pnl_yen == 27500 - 150050
    assert second.gross_pnl_yen == 27500 - 150250


@pytest.mark.parametrize("when", ["2026-10-02T00:00:00+09:00", "2026-10-02T14:00:00+09:00"])
def test_late_conversion_precedes_existing_same_day_sale_without_rewriting_it(tmp_path, when):
    service = _service(tmp_path)
    _sell(service, 100, "previous-report", when=datetime.fromisoformat(when))
    before = service.load().events
    _apply(service)
    state = _state(service)
    assert sum(lot.quantity for lot in state.lots["1234"]) == 100
    assert state.realized_gross_pnl_yen == 5000
    assert all(event in service.load().events for event in before)
    assert (
        prepare_holding_history(service.load(), now=NOW).open_by_ticker["1234"].first_buy.event_id
        == "buy-0"
    )


def test_retry_normalization_and_conflicts_do_not_apply_twice(tmp_path):
    service = _service(tmp_path)
    _apply(service)
    before = (tmp_path / "app.sqlite").read_bytes()
    assert _draft(service, numerator=4, denominator=2, confirmed_at=NOW + timedelta(days=1)) is None
    with pytest.raises(ValueError, match="different content"):
        _draft(service, numerator=3, quantity_after=300)
    with pytest.raises(ValueError, match="already recorded"):
        _draft(service, action_id="same-action-new-id", quantity_before=200, quantity_after=400)
    assert (tmp_path / "app.sqlite").read_bytes() == before


def test_stale_or_unconfirmed_draft_does_not_write(tmp_path):
    service = _service(tmp_path)
    draft = _draft(service)
    before = (tmp_path / "app.sqlite").read_bytes()
    with pytest.raises(ValueError, match="confirmation"):
        apply_draft(service, draft, human_confirmed=False)
    assert (tmp_path / "app.sqlite").read_bytes() == before
    _apply(service)
    before = (tmp_path / "app.sqlite").read_bytes()
    with pytest.raises(ValueError, match="stale"):
        apply_draft(service, draft, human_confirmed=True)
    assert (tmp_path / "app.sqlite").read_bytes() == before


@pytest.mark.parametrize(
    ("ticker", "released", "blocked"),
    [("1234", False, True), ("1234", True, False), ("5678", False, False)],
)
def test_orders_are_not_cancelled_or_rescaled_implicitly(tmp_path, ticker, released, blocked):
    raw = _ledger().model_dump(mode="json")
    raw["events"].append(
        dict(
            type="reservation",
            event_id="order",
            reservation_id="order",
            order_id="broker-order",
            occurred_at="2026-10-01T12:00:00+09:00",
            ticker=ticker,
            side="buy",
            quantity=100,
            price_guard_yen=1000,
            sector="synthetic",
        )
    )
    if released:
        raw["events"].append(
            dict(
                type="release",
                event_id="cancel",
                reservation_id="order",
                reason="cancelled",
                occurred_at="2026-10-01T13:00:00+09:00",
            )
        )
    service = _service(tmp_path, document=PortfolioLedgerDocument.model_validate(raw))
    before = (tmp_path / "app.sqlite").read_bytes()
    if blocked:
        with pytest.raises(ValueError, match="unresolved order"):
            _draft(service)
        assert (tmp_path / "app.sqlite").read_bytes() == before
    else:
        previous = _state(service)
        _apply(service)
        assert _state(service).active_reservations == previous.active_reservations
        assert _state(service).reserved_cash_yen == previous.reserved_cash_yen


@pytest.mark.parametrize(
    "overrides",
    [
        dict(quantity_before=200, quantity_after=400),
        dict(numerator=1, denominator=3, quantity_after=33),
        dict(numerator=0),
        dict(numerator=1),
        dict(confirmed_at=datetime.fromisoformat("2026-10-01T18:00:00+09:00")),
    ],
)
def test_unsupported_or_inconsistent_report_is_no_write(tmp_path, overrides):
    service = _service(tmp_path)
    before = (tmp_path / "app.sqlite").read_bytes()
    with pytest.raises(ValueError, match=r"share conversion|confirmed share"):
        _draft(service, **overrides)
    assert (tmp_path / "app.sqlite").read_bytes() == before


def _market(tmp_path):
    path = tmp_path / "market.sqlite"
    seed_daily_bars(
        path,
        [
            ("1234", "2026-10-01", 1000, 1),
            ("1234", "2026-10-02", 500, 0.5),
            ("1234", "2026-10-05", 500, 1),
        ],
    )
    _seed_calendar(path, date(2026, 10, 1), date(2026, 10, 5))
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute(
            "UPDATE jquants_daily_bars SET ex_right_type='1' WHERE traded_at='2026-10-02'"
        )
    return path


def test_confirmed_conversion_revalues_the_current_portfolio(tmp_path):
    service = _service(tmp_path)
    market = _market(tmp_path)
    unconfirmed = current_portfolio(service.load(), sqlite_path=market, now=NOW)
    assert unconfirmed.total_capital_yen is None
    assert unconfirmed.holdings[0].quantity_unresolved
    _apply(service)
    portfolio = current_portfolio(service.load(), sqlite_path=market, now=NOW)
    assert portfolio.total_capital_yen == 1000000
    assert portfolio.holdings[0].quantity == 200
    assert not portfolio.holdings[0].quantity_unresolved
    assert portfolio.holdings[0].deployed_cost_yen == 100000
    assert portfolio.holdings[0].market_value_yen is not None
    _sell(service, 100, "partial-sale")
    partial = current_portfolio(service.load(), sqlite_path=market, now=NOW)
    assert partial.holdings[0].quantity == 100
    assert partial.holdings[0].deployed_cost_yen == 50_000
    assert partial.holdings[0].market_value_yen == 50_000
    assert not partial.holdings[0].quantity_unresolved
    assert partial.realized_gross_pnl_yen == 5_000
    _sell(service, 100, "final-sale")
    assert (
        current_portfolio(service.load(), sqlite_path=market, now=NOW).total_capital_yen == 1010000
    )


@pytest.mark.parametrize(
    "damage",
    [
        "different-ratio",
        "unit-factor",
        "unknown-kind",
        "missing-factor",
        "missing-row",
        "new-action",
        "old-quote",
    ],
)
def test_confirmation_does_not_hide_other_basis_or_price_gaps(tmp_path, damage):
    service = _service(tmp_path)
    market = _market(tmp_path)
    _apply(service)
    with closing(sqlite3.connect(market)) as c, c:
        if damage == "different-ratio":
            c.execute(
                "UPDATE jquants_daily_bars SET adjustment_factor=.25 WHERE traded_at='2026-10-02'"
            )
        elif damage == "unit-factor":
            c.execute(
                "UPDATE jquants_daily_bars SET adjustment_factor=1 WHERE traded_at='2026-10-02'"
            )
        elif damage == "unknown-kind":
            c.execute(
                "UPDATE jquants_daily_bars SET ex_right_type=NULL WHERE traded_at='2026-10-02'"
            )
        elif damage == "missing-factor":
            c.execute(
                "UPDATE jquants_daily_bars SET adjustment_factor=NULL WHERE traded_at='2026-10-02'"
            )
        elif damage == "missing-row":
            c.execute("DELETE FROM jquants_daily_bars WHERE traded_at='2026-10-02'")
        elif damage == "new-action":
            c.execute(
                "UPDATE jquants_daily_bars SET adjustment_factor=.5,ex_right_type='1' WHERE traded_at='2026-10-05'"
            )
        else:
            c.execute("DELETE FROM jquants_daily_bars WHERE traded_at>'2026-10-01'")
    snapshot = current_portfolio(service.load(), sqlite_path=market, now=NOW)
    assert snapshot.total_capital_yen is None
    assert snapshot.holdings[0].quantity == 200
    assert snapshot.available_cash_yen == 900000


@pytest.mark.parametrize(
    ("second_quote", "total_mark", "emitted_mark"),
    [("400.1", "20005.0", 20005), ("400.2", "20007.5", 20008)],
)
def test_reference_marks_keep_sub_yen_precision_until_whole_yen_output(
    tmp_path, mocker, second_quote, total_mark, emitted_mark
):
    raw = _ledger().model_dump(mode="json")
    for event in raw["events"]:
        event["occurred_at"] = event["occurred_at"].replace("2026-10-01", "2025-01-06")
    raw["events"][1]["price_yen"] = "100"
    raw["events"].append(
        dict(raw["events"][1], event_id="other-buy", execution_id="other-buy", ticker="5678")
    )
    app = _service(tmp_path, document=PortfolioLedgerDocument.model_validate(raw))
    basis = date(2026, 1, 5)
    confirmation = datetime.fromisoformat("2026-01-05T17:00:00+09:00")
    changes = dict(
        basis_date=basis, numerator=1, denominator=4, quantity_after=25, confirmed_at=confirmation
    )
    _apply(app, **changes)
    ledger = _apply(app, **changes, ticker="5678", action_id="synthetic-other-consolidation")
    start, end = date(2025, 1, 6), date(2026, 1, 6)
    market = tmp_path / "market.sqlite"
    days = tuple(start + timedelta(days=i) for i in range((end - start).days + 1))
    business_days = tuple(day for day in days if day.weekday() < 5)
    bars = tuple(
        JQuantsDailyBar(
            ticker,
            day,
            float(price) if day == end else 400.0 if day == basis else 100.0,
            None,
            adjustment_factor=4.0 if day == basis else 1.0,
            ex_right_type="2" if day == basis else None,
        )
        for ticker, price in (("1234", "400.1"), ("5678", second_quote))
        for day in business_days
    )
    seed_daily_bars(
        market, [(b.ticker, b.traded_at.isoformat(), b.close, b.adjustment_factor) for b in bars]
    )
    _seed_calendar(market, start, end)
    with closing(sqlite3.connect(market)) as connection, connection:
        connection.execute(
            "UPDATE jquants_daily_bars SET ex_right_type='2' WHERE traded_at=?",
            (basis.isoformat(),),
        )
    at = datetime.fromisoformat("2026-01-06T16:00:00+09:00")
    before = (tmp_path / "app.sqlite").read_bytes(), market.read_bytes()
    portfolio = current_portfolio(ledger, sqlite_path=market, now=at)
    assert portfolio.available_cash_yen == 980000
    assert portfolio.deployed_cost_yen == 20000
    assert portfolio.holdings[0].market_value_yen == Decimal("10002.5")
    assert portfolio.holdings_market_value_yen == Decimal(total_mark)
    assert portfolio.total_capital_yen == 980000 + Decimal(total_mark)

    mocker.patch.object(dashboard, "datetime").now.return_value = at
    view = dashboard.build_dashboard(
        DbLedgerSource(tmp_path / "app.sqlite", market), CurrentJpMarketSource()
    )
    assert view.valuation_error is None
    assert view.valuation_as_of == end
    assert view.total_capital_yen == 980000 + emitted_mark
    assert view.holdings_market_value_yen == emitted_mark
    held = {holding.ticker: holding for holding in view.holdings}
    assert held["1234"].market_price_yen == "400.1"
    assert held["1234"].market_value_yen == 10003
    assert held["1234"].unrealized_pnl_yen == 3

    with pytest.raises(PortfolioLedgerError, match="sell execution notional must reconcile"):
        build_sell_execution_draft(
            app, occurred_at=at, now=at, ticker="1234", quantity=25, price_yen=Decimal("400.1")
        )
    assert ((tmp_path / "app.sqlite").read_bytes(), market.read_bytes()) == before


def _share_conversion_command(db, out, *, basis_date=BASIS, confirmed_at=NOW):
    return [
        "share-conversion-draft",
        "--db",
        str(db),
        "--action-id",
        "split",
        "--ticker",
        "1234",
        "--basis-date",
        str(basis_date),
        "--numerator",
        "2",
        "--denominator",
        "1",
        "--quantity-before",
        "100",
        "--quantity-after",
        "200",
        "--confirmed-at",
        confirmed_at.isoformat(),
        "--source-ref",
        "synthetic:human",
        "--out",
        str(out),
    ]


def test_cli_only_creates_draft_until_confirmed(tmp_path, capsys):
    service = _service(tmp_path)
    db, out = tmp_path / "app.sqlite", tmp_path / "draft.yaml"
    before = db.read_bytes()
    assert main(_share_conversion_command(db, out), now=NOW) == 0
    assert db.read_bytes() == before
    assert load_draft(out).kind == "share-conversion"
    apply = ["apply-draft", str(out), "--db", str(db)]
    assert main(apply, now=NOW) == 2
    assert db.read_bytes() == before
    assert main([*apply, "--confirmed"], now=NOW) == 0
    assert sum(lot.quantity for lot in _state(service).lots["1234"]) == 200


@pytest.mark.parametrize(
    ("basis_date", "confirmation", "accepted"),
    [
        pytest.param(BASIS, NOW - timedelta(days=1), True, id="late-report"),
        pytest.param(BASIS, NOW.astimezone(UTC), True, id="same-instant-offset"),
        pytest.param(BASIS, NOW + timedelta(microseconds=1), False, id="same-day-future"),
        pytest.param(
            NOW.date() + timedelta(days=1), NOW + timedelta(days=1), False, id="scheduled"
        ),
    ],
)
@pytest.mark.parametrize("entry", ["draft", "apply"])
def test_share_conversion_requires_an_effective_confirmation_at_draft_and_apply(
    tmp_path, capsys, basis_date, confirmation, accepted, entry
):
    service = _service(tmp_path)
    db, out = tmp_path / "app.sqlite", tmp_path / "draft.yaml"
    before = db.read_bytes()
    command = _share_conversion_command(db, out, basis_date=basis_date, confirmed_at=confirmation)
    if entry == "draft":
        assert main(command, now=NOW) == (0 if accepted else 2)
        assert out.exists() is accepted
        assert db.read_bytes() == before
        if not accepted:
            assert "confirmed_at must not be in the future" in capsys.readouterr().err
        return

    # A previously prepared or separately authored draft is still checked at apply.
    assert main(command, now=max(NOW, confirmation)) == 0
    capsys.readouterr()
    assert db.read_bytes() == before
    draft_bytes = out.read_bytes()
    apply = ["apply-draft", str(out), "--db", str(db), "--confirmed"]
    assert main(apply, now=NOW) == (0 if accepted else 2)
    if not accepted:
        assert "confirmed_at must not be in the future" in capsys.readouterr().err
        assert db.read_bytes() == before
        assert main(apply, now=confirmation) == 0
    assert sum(lot.quantity for lot in _state(service).lots["1234"]) == 200
    assert service.load().events[-1].confirmed_at == confirmation
    assert out.read_bytes() == draft_bytes


def test_exact_recorded_conversion_retry_ignores_the_current_report_clock(tmp_path, capsys):
    _service(tmp_path)
    db, out = tmp_path / "app.sqlite", tmp_path / "draft.yaml"
    assert main(_share_conversion_command(db, out), now=NOW) == 0
    assert main(["apply-draft", str(out), "--db", str(db), "--confirmed"], now=NOW) == 0
    capsys.readouterr()
    before = db.read_bytes()
    retry = tmp_path / "retry.yaml"
    assert main(_share_conversion_command(db, retry), now=NOW - timedelta(microseconds=1)) == 0
    assert yaml.safe_load(capsys.readouterr().out) == {"status": "no_change"}
    assert not retry.exists()
    assert db.read_bytes() == before


def test_unconverted_fractional_yen_sale_keeps_old_rejection():
    raw = _ledger().model_dump(mode="json")
    raw["events"][1].update(quantity=1000, price_yen="10.123")
    raw["events"].append(
        dict(
            type="execution",
            event_id="sell",
            execution_id="sell",
            ticker="1234",
            side="sell",
            occurred_at=NOW.isoformat(),
            quantity=100,
            price_yen=11,
        )
    )
    document = PortfolioLedgerDocument.model_validate(raw)
    with pytest.raises(PortfolioLedgerError, match="sell FIFO cost"):
        replay_events_through(document.events, NOW)


def test_two_distinct_actions_and_partial_sale_keep_fifo_identity(tmp_path):
    service = _service(tmp_path)
    _apply(service, numerator=3, quantity_after=300)
    _sell(service, 100, "partial")
    _apply(
        service,
        action_id="reverse",
        basis_date=date(2026, 10, 6),
        numerator=1,
        denominator=2,
        quantity_before=200,
        quantity_after=100,
        confirmed_at=NOW + timedelta(days=1),
    )
    state = _state(service)
    assert sum(lot.cost_yen for lot in state.lots["1234"]) == 66667
    assert sum(lot.quantity for lot in state.lots["1234"]) == 100
    _sell(service, 100, "exit", when=NOW + timedelta(days=1))
    assert _state(service).realized_gross_pnl_yen == 10000


def test_closed_position_keeps_received_contradiction_after_confirmed_conversion(tmp_path):
    from baibai_engine.portfolio.holdings.valuation import UnresolvedHoldingQuantityError

    service = _service(tmp_path)
    market = _market(tmp_path)
    _apply(service)
    _sell(service, 200, "full-sale")
    with closing(sqlite3.connect(market)) as connection, connection:
        connection.execute(
            "UPDATE jquants_daily_bars SET adjustment_factor=1 WHERE traded_at='2026-10-02'"
        )
    with pytest.raises(UnresolvedHoldingQuantityError, match="1234"):
        current_portfolio(service.load(), sqlite_path=market, now=NOW)


def test_share_conversion_preserves_the_original_broker_fill(tmp_path):
    service = _service(tmp_path)
    before = next(e for e in service.load().events if e.type == "execution")
    assert before.quantity == 100
    assert before.price_yen == Decimal("1000")
    after = _apply(service)
    assert after.schema_version == 4
    assert next(e for e in after.events if e.type == "execution") == before
    assert sum(lot.quantity for lot in _state(service).lots["1234"]) == 200


def _mixed_converted_service(tmp_path, *, orders=(), sell_guard="1750", later_price="1800"):
    """100 old shares become 50; the next, unconverted purchase adds 100."""
    raw = _ledger().model_dump(mode="json")
    raw["events"].append(
        dict(
            type="execution",
            event_id="later-buy",
            execution_id="later-buy",
            occurred_at="2026-10-03T10:00:00+09:00",
            ticker="1234",
            side="buy",
            quantity=100,
            price_yen=later_price,
            sector="synthetic",
        )
    )
    for side in orders:
        raw["events"].append(
            dict(
                type="reservation",
                event_id=f"{side}-reserve",
                reservation_id=f"{side}-reserve",
                order_id=f"{side}-order",
                occurred_at="2026-10-04T10:00:00+09:00",
                ticker="1234" if side == "sell" or orders == ("buy",) else "5678",
                side=side,
                quantity=100,
                price_guard_yen=sell_guard if side == "sell" else "1000",
                sector="synthetic",
                decision_reference="synthetic-converted-order",
                expires_at="2026-10-06T09:00:00+09:00",
            )
        )
    service = _service(tmp_path, document=PortfolioLedgerDocument.model_validate(raw))
    _apply(service, numerator=1, denominator=2, quantity_before=100, quantity_after=50)
    return service


def _converted_sale(service, quantity, identity, when, *, reserved=False):
    return build_sell_execution_draft(
        service,
        occurred_at=when,
        ticker="1234",
        quantity=quantity,
        price_yen=Decimal("1850"),
        execution_id=identity,
        reservation_id="sell-reserve" if reserved else None,
        now=max(NOW, when),
    )


@pytest.mark.parametrize("chunks", [(150,), (50, 100), (100, 50), (50, 50, 50)])
@pytest.mark.parametrize("later_price", ["1800", "1800.01"])
def test_odd_sale_after_converted_fifo_lot_is_exhausted(tmp_path, mocker, chunks, later_price):
    reserved = len(chunks) == 3
    service = _mixed_converted_service(
        tmp_path, orders=("sell",) if reserved else (), later_price=later_price
    )
    later_cost = int(100 * Decimal(later_price))
    gross = 277500 - 100000 - later_cost
    start, head = service.load_with_head()
    assert _state(service).available_cash_yen == 900000 - later_cost
    all_sales = []
    sold_quantity = 0
    for i, qty in enumerate(chunks):
        when = NOW - timedelta(hours=5) + timedelta(minutes=i)

        report = partial(
            _converted_sale, service, qty, f"sale-{i}", when, reserved=reserved and i < 2
        )

        before = service.load_with_head()
        draft = report()
        assert draft is not None
        assert service.load_with_head() == before
        apply_draft(service, draft, human_confirmed=True, now=NOW)
        after = service.load_with_head()
        assert report() is None
        assert service.load_with_head() == after
        all_sales.append(f"sale-{i}")
        sold_quantity += qty
        consumed_cost = (
            min(sold_quantity, 50) * 100000 // 50 + max(0, sold_quantity - 50) * later_cost // 100
        )
        state = _state(service)
        assert state.realized_gross_pnl_yen == sold_quantity * 1850 - consumed_cost
        assert (
            sum(lot.cost_yen for lot in state.lots["1234"]) == 100000 + later_cost - consumed_cost
        )
    saved, final_head = service.load_with_head()
    assert all(event in saved.events for event in start.events)
    assert final_head == head + len(chunks)
    state = replay_events_through(saved.events, NOW, include_executions=True)
    assert state.available_cash_yen == 1000000 + gross
    assert state.realized_gross_pnl_yen == gross
    assert state.lots["1234"] == []
    assert not state.active_reservations
    sales = [item for item in state.executions if item.event.side == "sell"]
    assert [item.event.execution_id for item in sales] == all_sales
    assert (
        sum(sum(lot.cost_yen for lot in entry.purchase_lots) for entry in sales)
        == 100000 + later_cost
    )
    assert sum(sum(lot.quantity for lot in entry.purchase_lots) for entry in sales) == 150
    for entry in sales:
        for lot in entry.purchase_lots:
            assert lot.converted is (lot.purchase.execution_id == "buy-0")
    if chunks == (100, 50):
        first, last = sales
        assert first.gross_pnl_yen == -5000
        assert last.gross_pnl_yen == 92500 - (later_cost - later_cost // 2)
        (lot,) = last.purchase_lots
        assert (lot.purchase.execution_id, lot.quantity, lot.cost_yen, lot.converted) == (
            "later-buy",
            50,
            later_cost - later_cost // 2,
            False,
        )

    market = _market(tmp_path)
    with closing(sqlite3.connect(market)) as connection, connection:
        connection.execute(
            "UPDATE jquants_daily_bars SET adjustment_factor=2,ex_right_type='2' "
            "WHERE traded_at='2026-10-02'"
        )
    before = (tmp_path / "app.sqlite").read_bytes(), market.read_bytes()
    mocker.patch.object(dashboard, "datetime").now.return_value = NOW
    view = dashboard.build_dashboard(
        DbLedgerSource(tmp_path / "app.sqlite", market), CurrentJpMarketSource()
    )
    assert view.total_capital_yen == 1000000 + gross
    assert view.realized_gross_pnl_yen == gross
    assert view.holding_quantity_unresolved is False
    assert view.holdings == []
    observed_sales = [entry for entry in reversed(view.executions) if entry.side == "sell"]
    assert [entry.gross_pnl_yen for entry in observed_sales] == [
        entry.gross_pnl_yen for entry in sales
    ]
    assert [sum(lot.cost_yen for lot in entry.purchase_lots) for entry in observed_sales] == [
        sum(lot.cost_yen for lot in entry.purchase_lots) for entry in sales
    ]
    assert ((tmp_path / "app.sqlite").read_bytes(), market.read_bytes()) == before


def test_conversion_scope_ends_on_zero_holding_with_open_buy(tmp_path):
    service = _mixed_converted_service(tmp_path, orders=("buy",))
    when = NOW - timedelta(hours=6)
    draft = _converted_sale(service, 150, "entire-holding", when)
    assert draft is not None
    apply_draft(service, draft, human_confirmed=True, now=NOW)
    state = _state(service)
    assert state.lots["1234"] == []
    assert state.active_reservations["buy-reserve"].remaining_quantity == 100
    # The same ticker, and even the same nonretired classification, does not
    # transfer the conversion exception into a new holding episode.
    draft, _ = build_broker_fact_draft(
        service,
        lambda _: "1234",
        decision_reference="synthetic-converted-order",
        side="buy",
        status="filled",
        occurred_at=when + timedelta(minutes=1),
        ticker="1234",
        quantity=100,
        price_yen=Decimal("950"),
        reservation_id="buy-reserve",
        execution_id="new-holding",
        now=NOW,
    )
    assert draft is not None
    apply_draft(service, draft, human_confirmed=True, now=NOW)
    before = service.load_with_head()
    with pytest.raises(PortfolioLedgerError, match="multiple of board_lot"):
        _converted_sale(service, 50, "unconverted-odd", when + timedelta(minutes=2))
    assert service.load_with_head() == before
    assert _state(service).lots["1234"][0].purchase.execution_id == "new-holding"


@pytest.mark.parametrize("reason", ["cancelled", "expired"])
@pytest.mark.parametrize("mode", ["single", "multi", "delayed"])
@pytest.mark.parametrize("guard", ["1750", "1750.1"])
def test_release_after_partial_sell_does_not_value_unfilled_shares(
    tmp_path, mocker, reason, mode, guard
):
    ids = ("sell-reserve", "buy-reserve") if mode == "multi" else ("sell-reserve",)
    service = _mixed_converted_service(
        tmp_path,
        orders=("sell", "buy") if mode == "multi" else ("sell",),
        sell_guard=guard,
    )
    orig, orig_head = service.load_with_head()
    fill_at = NOW - timedelta(hours=5)
    release_at = NOW + timedelta(hours=16)
    report_at = release_at + timedelta(minutes=1)

    def sale():
        return _converted_sale(service, 25, "partial-fill", fill_at, reserved=True)

    def terminal():
        draft, _ = build_broker_fact_draft(
            service,
            lambda _: pytest.fail("saved reservation only"),
            decision_reference="synthetic-converted-order",
            side="sell",
            status=reason,
            occurred_at=release_at,
            reservation_ids=ids,
            now=report_at,
        )
        return draft

    reports = (terminal, sale) if mode == "delayed" else (sale, terminal)
    for report in reports:
        before = service.load_with_head()
        pending = report()
        assert pending is not None
        assert service.load_with_head() == before
        apply_draft(service, pending, human_confirmed=True, now=report_at)
        after = service.load_with_head()
        assert report() is None
        assert service.load_with_head() == after
        if report is sale and mode != "delayed":
            partial_state = _state(service)
            assert partial_state.active_reservations["sell-reserve"].remaining_quantity == 75
            assert partial_state.reserved_cash_yen == (100000 if mode == "multi" else 0)
            assert partial_state.realized_gross_pnl_yen == -3750
    saved, head = service.load_with_head()
    assert head == orig_head + 1 + len(ids)
    assert all(event in saved.events for event in orig.events)
    state = replay_events_through(saved.events, report_at, include_executions=True)
    assert not state.active_reservations
    assert state.reserved_cash_yen == 0
    assert state.available_cash_yen == 766250
    assert state.realized_gross_pnl_yen == -3750
    assert sum(lot.quantity for lot in state.lots["1234"]) == 125
    assert sum(lot.cost_yen for lot in state.lots["1234"]) == 230000
    (sold,) = [entry for entry in state.executions if entry.event.side == "sell"]
    assert sold.gross_pnl_yen == -3750
    (lot,) = sold.purchase_lots
    assert (lot.purchase.execution_id, lot.quantity, lot.cost_yen, lot.converted) == (
        "buy-0",
        25,
        50000,
        True,
    )

    market = _market(tmp_path)
    with closing(sqlite3.connect(market)) as connection, connection:
        connection.execute(
            "UPDATE jquants_daily_bars SET adjustment_factor=2,ex_right_type='2' "
            "WHERE traded_at='2026-10-02'"
        )
        connection.execute("UPDATE jquants_daily_bars SET close=1850 WHERE traded_at='2026-10-05'")
    before = (tmp_path / "app.sqlite").read_bytes(), market.read_bytes()
    mocker.patch.object(dashboard, "datetime").now.return_value = report_at
    view = dashboard.build_dashboard(
        DbLedgerSource(tmp_path / "app.sqlite", market), CurrentJpMarketSource()
    )
    assert view.ledger_error is None
    assert view.holding_quantity_unresolved is False
    assert view.reservations == []
    assert view.available_cash_yen == 766250
    assert view.reserved_cash_yen == 0
    assert view.realized_gross_pnl_yen == -3750
    (holding,) = view.holdings
    assert (holding.quantity, holding.deployed_cost_yen) == (125, 230000)
    sold = next(entry for entry in view.executions if entry.side == "sell")
    assert sold.gross_pnl_yen == -3750
    assert sold.purchase_lots[0].cost_yen == 50000
    assert ((tmp_path / "app.sqlite").read_bytes(), market.read_bytes()) == before


def test_converted_cost_allocation_does_not_cross_new_holding(tmp_path):
    service = _mixed_converted_service(tmp_path, later_price="1800.01")
    when = NOW - timedelta(hours=3)
    close = _converted_sale(service, 150, "true-full-sale", when)
    assert close is not None
    apply_draft(service, close, human_confirmed=True, now=NOW)
    assert not _state(service).lots["1234"]
    reopened, _ = build_broker_fact_draft(
        service,
        lambda _: "1234",
        decision_reference=None,
        direct_fact=True,
        status="filled",
        occurred_at=when + timedelta(minutes=1),
        ticker="1234",
        quantity=1000,
        price_yen=Decimal("10.123"),
        execution_id="new-ordinary-buy",
        sector="synthetic",
        now=NOW,
    )
    assert reopened is not None
    apply_draft(service, reopened, human_confirmed=True, now=NOW)
    before = service.load_with_head()
    bytes_before = (tmp_path / "app.sqlite").read_bytes()
    with pytest.raises(PortfolioLedgerError, match="sell FIFO cost must resolve to whole yen"):
        build_sell_execution_draft(
            service,
            occurred_at=when + timedelta(minutes=2),
            ticker="1234",
            quantity=100,
            price_yen=Decimal("11"),
            execution_id="new-ordinary-sell",
            now=NOW,
        )
    assert service.load_with_head() == before
    assert (tmp_path / "app.sqlite").read_bytes() == bytes_before


def test_converted_cost_allocation_does_not_round_reported_proceeds(tmp_path):
    service = _mixed_converted_service(tmp_path, later_price="1800.01")
    before = service.load_with_head()
    bytes_before = (tmp_path / "app.sqlite").read_bytes()
    # Fifty shares at 1850.01 produce a fractional actual cash notional.
    with pytest.raises(
        PortfolioLedgerError, match="sell execution notional must reconcile to whole yen"
    ):
        build_sell_execution_draft(
            service,
            occurred_at=NOW,
            ticker="1234",
            quantity=50,
            price_yen=Decimal("1850.01"),
            execution_id="fractional-proceeds",
            now=NOW,
        )
    assert service.load_with_head() == before
    assert (tmp_path / "app.sqlite").read_bytes() == bytes_before
