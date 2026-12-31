from __future__ import annotations

import json
import os
import sqlite3
from contextlib import closing
from datetime import date, datetime, timedelta
from pathlib import Path
from stat import S_IMODE

import pytest
import yaml
from tests.helpers.db_seed import seed_ledger
from tests.helpers.screening_sqlite import add_source_coverage
from tools.experiments.measure_limit_outcomes import (
    LimitOutcomeMeasurementError,
    build_limit_outcomes,
    main,
)

from baibai_engine.portfolio.ledger.events import PortfolioLedgerDocument
from baibai_engine.storage.sqlite.source_cache.schema import open_connection
from baibai_web.readmodel.builders import dashboard
from baibai_web.sources.db_sources import CurrentJpMarketSource, DbLedgerSource

ASOF = date(2026, 7, 31)


def _ledger(path: Path, events: list[dict[str, object]]) -> None:
    document = PortfolioLedgerDocument.model_validate(
        {
            "schema_version": 3,
            "portfolio_scope": "repository_only",
            "as_of": "2026-07-31T15:30:00+09:00",
            "estimated_exit_tax_rate_bps": None,
            "estimated_exit_tax_basis": None,
            "events": [
                {
                    "event_id": "opening",
                    "type": "opening_balance",
                    "occurred_at": "2026-06-01T08:00:00+09:00",
                    "amount_yen": 5_000_000,
                },
                *events,
            ],
            "overrides": [],
        }
    )
    seed_ledger(path, document)


def _reservation(
    *,
    reservation_id: str,
    occurred_at: str,
    limit_yen: str,
    decision_reference: str | None,
) -> dict[str, object]:
    return {
        "event_id": f"event-{reservation_id}",
        "type": "reservation",
        "occurred_at": occurred_at,
        "reservation_id": reservation_id,
        "order_id": f"order-{reservation_id}",
        "ticker": "2331",
        "sector": "サービス業",
        "common_factors": [],
        "decision_reference": decision_reference,
        "quantity": 100,
        "price_guard_yen": limit_yen,
        "expires_at": "2026-07-31T15:30:00+09:00",
    }


def _market(path: Path, bars: list[tuple[str, float, float]]) -> None:
    connection = open_connection(path)
    try:
        # この合成calendarは各日を1sessionとする。疎な価格観測から営業日や
        # 権利basisを推定せず、価格のないsessionにもfactorだけを保存する。
        start, end = date(2026, 7, 1), date(2026, 8, 1)
        days = [start + timedelta(days=index) for index in range((end - start).days + 1)]
        connection.executemany(
            "INSERT INTO jquants_market_calendar(day, holiday_division) VALUES (?, '1')",
            [(day.isoformat(),) for day in days],
        )
        add_source_coverage(
            connection,
            source="jquants_market_calendar",
            coverage_key="synthetic-order-window-calendar",
            min_date=start.isoformat(),
            max_date=end.isoformat(),
            record_count=len(days),
        )
        connection.executemany(
            "INSERT INTO jquants_daily_bars(ticker, traded_at, low, close, adjustment_factor) "
            "VALUES ('2331', ?, ?, ?, 1.0)",
            bars,
        )
        connection.executemany(
            "INSERT OR IGNORE INTO jquants_daily_bars(ticker, traded_at, adjustment_factor) "
            "VALUES ('2331', ?, 1.0)",
            [(day.isoformat(),) for day in days],
        )
        connection.commit()
    finally:
        connection.close()


def test_an_expired_order_reports_how_far_the_low_stayed_above_the_limit(tmp_path: Path) -> None:
    app_db = tmp_path / "app.sqlite"
    market = tmp_path / "market.sqlite"
    _ledger(
        app_db,
        [
            _reservation(
                reservation_id="res-1",
                occurred_at="2026-07-01T09:00:00+09:00",
                limit_yen="1000",
                decision_reference="issue-1",
            ),
            {
                "event_id": "release-1",
                "type": "release",
                "occurred_at": "2026-07-10T15:30:00+09:00",
                "reservation_id": "res-1",
                "reason": "expired",
            },
        ],
    )
    _market(
        market,
        [
            ("2026-07-02", 1100.0, 1150.0),
            ("2026-07-09", 1050.0, 1080.0),
        ],
    )

    payload = build_limit_outcomes(app_db=app_db, market_db=market, asof=ASOF)
    order = payload["orders"][0]
    assert order["outcome"] == "expired"
    assert order["window_low_yen"] == pytest.approx(1050.0)
    assert order["distance_to_limit_pct"] == pytest.approx(5.0)
    assert "post_expiry_sessions" not in payload
    assert (
        not {"post_expiry_sessions_observed", "post_window_high_close_yen", "forgone_pct"}
        & order.keys()
    )
    assert not any("forgone" in key for key in payload["summary"]["all_ledger_orders"])


@pytest.mark.parametrize("obsolete", [False, True], ids=["current-market", "obsolete-market"])
def test_same_day_measurement_requires_current_market_schema(tmp_path, capsys, obsolete):
    app, market = tmp_path / "app.sqlite", tmp_path / "market.sqlite"
    order = _reservation(
        reservation_id="same-day",
        occurred_at="2026-07-02T09:00:00+09:00",
        limit_yen="1000",
        decision_reference=None,
    )
    order["expires_at"] = "2026-07-02T15:30:00+09:00"
    _ledger(
        app,
        [
            order,
            {
                "event_id": "same-day-release",
                "type": "release",
                "occurred_at": order["expires_at"],
                "reservation_id": "same-day",
                "reason": "expired",
            },
        ],
    )
    _market(market, [("2026-07-02", 1050.0, 1100.0)])
    if obsolete:
        # Structurally plausible prior-version copy; a same-day read still needs the right schema.
        with closing(sqlite3.connect(market)) as connection, connection:
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            connection.execute(f"PRAGMA user_version={version - 1}")
    before = app.read_bytes(), market.read_bytes()
    rc = main(["--db", str(app), "--sqlite-path", str(market), "--asof", ASOF.isoformat()])
    output = capsys.readouterr()
    if obsolete:
        assert rc == 1
        assert output.out == ""
        assert output.err == "error: limit outcome measurement failed (SQLiteSchemaError)\n"
    else:
        assert rc == 0
        assert output.err == ""
        (measured,) = yaml.safe_load(output.out)["orders"]
        assert measured["window_low_yen"] == 1050
        assert measured["distance_to_limit_pct"] == 5
    assert before == (app.read_bytes(), market.read_bytes())


@pytest.mark.parametrize("future_close", [800.0, 1250.0, 5000.0])
@pytest.mark.parametrize("future_factor", [1.0, 0.5, None])
def test_post_expiry_prices_and_actions_cannot_change_order_diagnostics(
    tmp_path, future_close, future_factor
):
    app, market = _expired_case(tmp_path)
    before = build_limit_outcomes(app_db=app, market_db=market, asof=ASOF)
    with closing(open_connection(market)) as connection, connection:
        connection.execute(
            "UPDATE jquants_daily_bars SET low=?, close=?, adjustment_factor=? "
            "WHERE traded_at='2026-07-13'",
            (future_close, future_close, future_factor),
        )
    after = build_limit_outcomes(app_db=app, market_db=market, asof=ASOF)
    assert before == after
    assert after["orders"][0]["distance_to_limit_pct"] == 5.0


def test_order_low_does_not_require_an_unused_close(tmp_path):
    app, market = _expired_case(tmp_path)
    with closing(open_connection(market)) as connection, connection:
        connection.execute("UPDATE jquants_daily_bars SET close=NULL")
    payload = build_limit_outcomes(app_db=app, market_db=market, asof=ASOF)
    assert payload["orders"][0]["window_low_yen"] == 1050.0


@pytest.mark.parametrize("low", [0.0, -1.0, float("inf")])
def test_invalid_order_window_low_is_not_an_observation(tmp_path, low):
    app, market = _expired_case(tmp_path)
    with closing(open_connection(market)) as connection, connection:
        connection.execute(
            "UPDATE jquants_daily_bars SET low=? WHERE traded_at='2026-07-02'", (low,)
        )
    with pytest.raises(LimitOutcomeMeasurementError, match="order-window price"):
        build_limit_outcomes(app_db=app, market_db=market, asof=ASOF)


def test_imported_orders_are_summarised_apart_from_decision_bound_orders(tmp_path: Path) -> None:
    """取り込み分の約定を規律の成績に数えると、fill 率が実態より良く見える。"""

    app_db = tmp_path / "app.sqlite"
    market = tmp_path / "market.sqlite"
    _ledger(
        app_db,
        [
            _reservation(
                reservation_id="migration-res",
                occurred_at="2026-07-01T09:00:00+09:00",
                limit_yen="1000",
                decision_reference=None,
            ),
            {
                "event_id": "fill-migration",
                "type": "execution",
                "occurred_at": "2026-07-02T09:00:00+09:00",
                "execution_id": "exec-migration",
                "reservation_id": "migration-res",
                "ticker": "2331",
                "side": "buy",
                "quantity": 100,
                "price_yen": "1000",
            },
            _reservation(
                reservation_id="res-decision",
                occurred_at="2026-07-03T09:00:00+09:00",
                limit_yen="900",
                decision_reference="issue-1",
            ),
            {
                "event_id": "release-decision",
                "type": "release",
                "occurred_at": "2026-07-10T15:30:00+09:00",
                "reservation_id": "res-decision",
                "reason": "expired",
            },
        ],
    )
    _market(market, [("2026-07-02", 990.0, 1000.0), ("2026-07-09", 1050.0, 1080.0)])

    payload = build_limit_outcomes(app_db=app_db, market_db=market, asof=ASOF)

    summary = payload["summary"]
    assert summary["all_ledger_orders"]["full_fill_rate_pct"] == pytest.approx(50.0)
    assert summary["decision_bound_orders"]["orders"] == 1
    assert summary["decision_bound_orders"]["full_fill_rate_pct"] == pytest.approx(0.0)
    assert "chase_policy_decision" not in payload


def test_a_missing_market_store_fails_instead_of_reporting_empty_windows(tmp_path: Path) -> None:
    app_db = tmp_path / "app.sqlite"
    _ledger(app_db, [])

    with pytest.raises(LimitOutcomeMeasurementError, match="market store"):
        build_limit_outcomes(app_db=app_db, market_db=tmp_path / "absent.sqlite", asof=ASOF)


@pytest.mark.parametrize("event_kind", ["reservation", "execution", "release"])
def test_events_after_cutoff_do_not_change_observed_order_state(
    tmp_path: Path, event_kind: str
) -> None:
    app_db, market = tmp_path / "app.sqlite", tmp_path / "market.sqlite"
    reservation = _reservation(
        reservation_id="res-cutoff",
        occurred_at="2026-07-31T09:00:00+09:00"
        if event_kind == "reservation"
        else "2026-07-01T09:00:00+09:00",
        limit_yen="1000",
        decision_reference="issue-cutoff",
    )
    events = [reservation]
    if event_kind == "execution":
        events.append(
            {
                "event_id": "fill-cutoff",
                "type": "execution",
                "occurred_at": "2026-07-31T09:00:00+09:00",
                "execution_id": "exec-cutoff",
                "reservation_id": "res-cutoff",
                "ticker": "2331",
                "side": "buy",
                "quantity": 100,
                "price_yen": "1000",
            }
        )
    elif event_kind == "release":
        events.append(
            {
                "event_id": "release-cutoff",
                "type": "release",
                "occurred_at": "2026-07-31T15:30:00+09:00",
                "reservation_id": "res-cutoff",
                "reason": "expired",
            }
        )
    _ledger(app_db, events)
    _market(market, [("2026-07-31", 990.0, 1000.0)])
    original = (app_db.read_bytes(), market.read_bytes())
    before = build_limit_outcomes(app_db=app_db, market_db=market, asof=date(2026, 7, 30))
    if event_kind == "reservation":
        assert before["orders"] == []
    else:
        assert before["orders"][0]["outcome"] == "open"
    after = build_limit_outcomes(app_db=app_db, market_db=market, asof=ASOF)
    assert (
        after["orders"][0]["outcome"]
        == {
            "reservation": "open",
            "execution": "filled",
            "release": "expired",
        }[event_kind]
    )
    assert (app_db.read_bytes(), market.read_bytes()) == original


def test_cli_writes_yaml_and_reports_an_unreadable_ledger(tmp_path: Path) -> None:
    app_db = tmp_path / "app.sqlite"
    market = tmp_path / "market.sqlite"
    _ledger(app_db, [])
    _market(market, [("2026-07-02", 990.0, 1000.0)])
    out = tmp_path / "limits.yaml"

    args = ["--db", str(app_db), "--sqlite-path", str(market), "--asof", ASOF.isoformat()]
    previous_mask = os.umask(0o022)
    try:
        assert main([*args, "--out", str(out)]) == 0
    finally:
        os.umask(previous_mask)
    if os.name == "posix":
        assert S_IMODE(out.stat().st_mode) == 0o600
    payload = yaml.safe_load(out.read_text(encoding="utf-8"))
    assert payload["kind"] == "limit-outcome-aggregate"

    assert (
        main(
            [
                "--db",
                str(tmp_path / "absent.sqlite"),
                "--sqlite-path",
                str(market),
                "--asof",
                ASOF.isoformat(),
            ]
        )
        == 1
    )


def test_broker_states_and_denominators_match_ledger_replay(tmp_path: Path) -> None:
    from datetime import datetime

    from baibai_engine.portfolio.ledger.events import replay_events_through
    from baibai_engine.portfolio.ledger.store import LedgerStoreService

    app_db, market = tmp_path / "app.sqlite", tmp_path / "market.sqlite"
    cases = [
        ("full", 200, None, "filled"),
        ("partial", 100, None, "partially_filled"),
        ("partial-cancel", 100, "cancelled", "cancelled"),
        ("partial-expire", 100, "expired", "expired"),
        ("cancel", 0, "cancelled", "cancelled"),
        ("expire", 0, "expired", "expired"),
        ("open", 0, None, "open"),
        ("reject", 0, "broker_rejected", "broker_rejected"),
        ("changed", 0, "decision_changed", "decision_changed"),
    ]
    events = []
    for name, filled, reason, _outcome in cases:
        reservation = _reservation(
            reservation_id=name,
            occurred_at="2026-07-01T09:00:00+09:00",
            limit_yen="1000",
            decision_reference="assessment",
        )
        reservation.update(quantity=200, expires_at="2026-07-10T15:30:00+09:00")
        events.append(reservation)
        # Multiple fills verify summation and the completion date.
        for i in range(filled // 100):
            events.append(
                dict(
                    event_id=f"fill-{name}-{i}",
                    type="execution",
                    occurred_at=f"2026-07-0{2 + i}T09:00:00+09:00",
                    execution_id=f"exec-{name}-{i}",
                    reservation_id=name,
                    ticker="2331",
                    side="buy",
                    quantity=100,
                    price_yen="1000",
                )
            )
        if reason is not None:
            events.append(
                dict(
                    event_id=f"release-{name}",
                    type="release",
                    occurred_at="2026-07-10T15:30:00+09:00"
                    if reason == "expired"
                    else "2026-07-09T15:30:00+09:00",
                    reservation_id=name,
                    reason=reason,
                )
            )
    events.sort(key=lambda event: event["occurred_at"])
    _ledger(app_db, events)
    _market(market, [("2026-07-02", 990.0, 1000.0)])
    original = app_db.read_bytes(), market.read_bytes()
    payload = build_limit_outcomes(app_db=app_db, market_db=market, asof=date(2026, 8, 1))
    state = replay_events_through(
        LedgerStoreService(app_db).load().events,
        datetime.fromisoformat("2026-08-01T23:59:59+09:00"),
    )
    by_id = {item["reservation_id"]: item for item in payload["orders"]}
    for name, filled, reason, outcome in cases:
        item = by_id[name]
        assert item["outcome"] == outcome
        assert item["release_reason"] == reason
        assert item["filled_quantity"] == filled
        assert item["filled_quantity_pct"] == filled / 2
        active = state.active_reservations.get(name)
        assert item["remaining_quantity"] == (active.remaining_quantity if active else 0)
        assert item["unfilled_quantity"] == 200 - filled
        assert (item["distance_to_limit_pct"] is not None) == (reason == "expired")
    assert by_id["full"]["window_end"] == "2026-07-03"
    summary = payload["summary"]["decision_bound_orders"]
    assert summary["orders"] == 9
    assert summary["filled"] == 1
    assert summary["expired"] == summary["cancelled"] == 2
    assert summary["broker_rejected"] == summary["decision_changed"] == 1
    assert summary["still_open"] == 2
    assert summary["partially_filled_open"] == 1
    assert summary["decided_orders"] == 3
    assert summary["full_fill_rate_pct"] == 33.3
    assert "chase_policy_decision" not in payload
    assert (app_db.read_bytes(), market.read_bytes()) == original


def _expired_case(tmp_path):
    app, market = tmp_path / "app.sqlite", tmp_path / "market.sqlite"
    _ledger(
        app,
        [
            _reservation(
                reservation_id="expired",
                occurred_at="2026-07-01T09:00:00+09:00",
                limit_yen="1000",
                decision_reference="retained-reference",
            ),
            {
                "event_id": "release",
                "type": "release",
                "occurred_at": "2026-07-10T15:30:00+09:00",
                "reservation_id": "expired",
                "reason": "expired",
            },
        ],
    )
    _market(market, [("2026-07-02", 1050.0, 1100.0)])
    return app, market


@pytest.mark.parametrize(
    ("low", "factor", "reason"),
    [
        (None, 1.0, "order_window_low_unobserved"),
        (1050.0, 0.5, "price_basis_unconfirmed"),
        (1050.0, None, "price_basis_unconfirmed"),
    ],
)
def test_missing_order_low_and_unconfirmed_basis_keep_their_own_reason(
    tmp_path, low, factor, reason
):
    app, market = _expired_case(tmp_path)
    with closing(open_connection(market)) as connection, connection:
        connection.execute(
            "UPDATE jquants_daily_bars SET low=?, adjustment_factor=? WHERE traded_at='2026-07-02'",
            (low, factor),
        )
    payload = build_limit_outcomes(app_db=app, market_db=market, asof=date(2026, 8, 1))
    order = payload["orders"][0]
    assert order["outcome"] == "expired"
    assert order["price_comparison_unavailable_reason"] == reason
    assert order["window_low_yen"] is None
    assert order["distance_to_limit_pct"] is None
    assert payload["summary"]["all_ledger_orders"]["price_incomparable_orders"] == 1


def test_cutoff_and_placed_day_use_tokyo_even_for_utc_event(tmp_path):
    app, market = tmp_path / "app.sqlite", tmp_path / "market.sqlite"
    _ledger(
        app,
        [
            _reservation(
                reservation_id="utc",
                occurred_at="2026-07-30T23:30:00Z",
                limit_yen="1000",
                decision_reference=None,
            )
        ],
    )
    _market(market, [("2026-07-31", 1000.0, 1100.0)])
    before = build_limit_outcomes(app_db=app, market_db=market, asof=date(2026, 7, 30))
    assert before["orders"] == []
    after = build_limit_outcomes(app_db=app, market_db=market, asof=ASOF)
    assert after["orders"][0]["placed_on"] == "2026-07-31"


def test_sell_reservations_are_not_counted_as_buy_limit_outcomes(tmp_path):
    app, market = tmp_path / "app.sqlite", tmp_path / "market.sqlite"
    buy = _reservation(
        reservation_id="buy",
        occurred_at="2026-07-01T09:00:00+09:00",
        limit_yen="1000",
        decision_reference="buy-ref",
    )
    sell = _reservation(
        reservation_id="sell",
        occurred_at="2026-07-03T09:00:00+09:00",
        limit_yen="1200",
        decision_reference=None,
    )
    sell["side"] = "sell"
    _ledger(
        app,
        [
            buy,
            {
                "event_id": "fill-buy",
                "type": "execution",
                "occurred_at": "2026-07-02T09:00:00+09:00",
                "execution_id": "exec-buy",
                "reservation_id": "buy",
                "ticker": "2331",
                "side": "buy",
                "quantity": 100,
                "price_yen": "1000",
            },
            sell,
        ],
    )
    _market(market, [("2026-07-02", 990.0, 1000.0)])
    payload = build_limit_outcomes(app_db=app, market_db=market, asof=ASOF)
    assert payload["scope"] == "buy_reservations"
    assert [item["reservation_id"] for item in payload["orders"]] == ["buy"]


@pytest.mark.parametrize("released_at", ["2026-07-10T08:30:00+09:00", "2026-07-09T23:30:00Z"])
def test_expired_window_uses_the_same_tokyo_date_for_any_offset(tmp_path, released_at):
    app, market = tmp_path / "app.sqlite", tmp_path / "market.sqlite"
    reservation = _reservation(
        reservation_id="expired-offset",
        occurred_at="2026-07-01T09:00:00+09:00",
        limit_yen="1000",
        decision_reference=None,
    )
    reservation["expires_at"] = "2026-07-10T08:30:00+09:00"
    _ledger(
        app,
        [
            reservation,
            {
                "event_id": "release-offset",
                "type": "release",
                "occurred_at": released_at,
                "reservation_id": "expired-offset",
                "reason": "expired",
            },
        ],
    )
    _market(market, [("2026-07-09", 1100.0, 1110.0), ("2026-07-10", 1050.0, 1060.0)])
    order = build_limit_outcomes(app_db=app, market_db=market, asof=ASOF)["orders"][0]
    assert order["window_end"] == "2026-07-10"
    assert order["window_low_yen"] == 1050.0


@pytest.mark.parametrize(
    ("expiry", "end", "low", "distance"),
    [
        ("2026-07-05T23:30:00Z", "2026-07-06", 1050.0, 5.0),
        (None, "2026-07-10", 700.0, -30.0),
    ],
    ids=["known-tokyo-expiry", "unknown-expiry"],
)
def test_late_release_does_not_extend_a_known_expiry_price_window(
    tmp_path, expiry, end, low, distance
):
    app, market = tmp_path / "app.sqlite", tmp_path / "market.sqlite"
    reservation = _reservation(
        reservation_id="late-release",
        occurred_at="2026-07-01T09:00:00+09:00",
        limit_yen="1000",
        decision_reference=None,
    )
    reservation["expires_at"] = expiry
    _ledger(
        app,
        [
            reservation,
            {
                "event_id": "release-late",
                "type": "release",
                "occurred_at": "2026-07-10T15:30:00+09:00",
                "reservation_id": "late-release",
                "reason": "expired",
            },
        ],
    )
    _market(
        market,
        [
            ("2026-07-03", 1100.0, 1110.0),
            ("2026-07-06", 1050.0, 1050.0),
            ("2026-07-08", 700.0, 800.0),
        ],
    )
    before = build_limit_outcomes(app_db=app, market_db=market, asof=date(2026, 7, 9))
    assert before["orders"][0]["outcome"] == "open"
    assert before["orders"][0]["window_low_yen"] is None
    after = build_limit_outcomes(app_db=app, market_db=market, asof=ASOF)
    order = after["orders"][0]
    assert order["outcome"] == "expired"
    assert order["window_end"] == end
    assert order["window_low_yen"] == low
    assert order["distance_to_limit_pct"] == pytest.approx(distance)
    assert "期限後の同日価格" in after["interpretation"]


@pytest.mark.parametrize(
    ("expiry", "next_factor", "reported_label", "last_day", "low", "distance", "reason"),
    [
        ("2026-07-09T15:00:00Z", 1.0, None, "2026-07-09", 1050.0, 5.0, None),
        ("2026-07-10T00:00:00+09:00", 0.5, None, "2026-07-09", 1050.0, 5.0, None),
        ("2026-07-09T15:00:00Z", 0.5, "今週中", "2026-07-09", 1050.0, 5.0, None),
        ("2026-07-10T00:00:00.000001+09:00", 1.0, None, "2026-07-10", 700.0, -30.0, None),
        ("2026-07-10T08:30:00+09:00", 1.0, None, "2026-07-10", 700.0, -30.0, None),
        (
            "2026-07-10T08:30:00+09:00",
            0.5,
            None,
            "2026-07-10",
            None,
            None,
            "price_basis_unconfirmed",
        ),
        (None, 1.0, None, "2026-07-10", 700.0, -30.0, None),
    ],
    ids=[
        "utc-midnight",
        "jst-midnight-next-action",
        "midnight-reported-label",
        "one-microsecond-later",
        "same-day-observation",
        "included-action-unconfirmed",
        "no-deadline",
    ],
)
def test_exclusive_midnight_does_not_include_next_day_low_or_action(
    tmp_path, mocker, expiry, next_factor, reported_label, last_day, low, distance, reason
):
    app, market = tmp_path / "app.sqlite", tmp_path / "market.sqlite"
    reservation = _reservation(
        reservation_id="exclusive-end",
        occurred_at="2026-07-09T12:00:00+09:00",
        limit_yen="1000",
        decision_reference="synthetic-ref",
    )
    reservation["expires_at"] = expiry
    reservation["expiry_label"] = reported_label
    _ledger(
        app,
        [
            reservation,
            {
                "event_id": "confirmed-expiry",
                "type": "release",
                "occurred_at": "2026-07-10T17:00:00+09:00",
                "reservation_id": "exclusive-end",
                "reason": "expired",
            },
        ],
    )
    _market(market, [("2026-07-09", 1050.0, 1060.0), ("2026-07-10", 700.0, 710.0)])
    with closing(open_connection(market)) as connection, connection:
        connection.execute(
            "UPDATE jquants_daily_bars SET adjustment_factor=? WHERE traded_at='2026-07-10'",
            (next_factor,),
        )
    before = app.read_bytes(), market.read_bytes()
    # Read the very same order before its confirmed expiry. No automatic release.
    mocker.patch.object(dashboard, "datetime").now.return_value = datetime.fromisoformat(
        "2026-07-09T17:00:00+09:00"
    )
    view = dashboard.build_dashboard(DbLedgerSource(app, market), CurrentJpMarketSource())
    (pending,) = view.reservations
    assert pending.expiry_label == (reported_label or (last_day if expiry else None))
    assert pending.reserved_yen == 100000
    # Once a real expiry fact exists the diagnostic may compare the valid days.
    payload = build_limit_outcomes(app_db=app, market_db=market, asof=ASOF)
    (order,) = payload["orders"]
    assert order["outcome"] == "expired"
    assert (
        order["window_end"],
        order["window_low_yen"],
        order["distance_to_limit_pct"],
        order["price_comparison_unavailable_reason"],
    ) == (last_day, low, distance, reason)
    assert order["filled_quantity"] == 0
    assert order["remaining_quantity"] == 0
    assert payload["summary"]["all_ledger_orders"]["median_low_above_limit_pct"] == distance
    assert payload["summary"]["all_ledger_orders"]["price_incomparable_orders"] == int(
        reason is not None
    )
    assert (app.read_bytes(), market.read_bytes()) == before


@pytest.mark.parametrize("target", ["ledger", "market"])
@pytest.mark.parametrize("alias", ["direct", "symlink", "hardlink"])
def test_cli_never_overwrites_an_input_store(tmp_path: Path, target: str, alias: str) -> None:
    app_db, market = tmp_path / "app.sqlite", tmp_path / "market.sqlite"
    _ledger(app_db, [])
    _market(market, [("2026-07-02", 990.0, 1000.0)])
    source = app_db if target == "ledger" else market
    out = source
    if alias != "direct":
        out = tmp_path / "report.yaml"
        if alias == "symlink":
            out.symlink_to(source)
        else:
            out.hardlink_to(source)
    original = app_db.read_bytes(), market.read_bytes()

    assert (
        main(
            [
                "--db",
                str(app_db),
                "--sqlite-path",
                str(market),
                "--asof",
                ASOF.isoformat(),
                "--out",
                str(out),
            ]
        )
        == 1
    )
    assert (app_db.read_bytes(), market.read_bytes()) == original


@pytest.mark.parametrize(
    ("fault", "error_type"),
    [
        ("ledger_payload", "ValidationError"),
        ("obsolete_schema", "RuntimeError"),
        ("missing_market", "LimitOutcomeMeasurementError"),
        ("market_schema", "SQLiteSchemaError"),
        ("invalid_low", "LimitOutcomeMeasurementError"),
    ],
)
def test_cli_failure_reports_type_without_private_values_or_paths(
    tmp_path, capsys, fault, error_type
):
    private = tmp_path / "PRIVATECANARY"
    private.mkdir()
    app, market = _expired_case(private)
    with closing(sqlite3.connect(app)) as connection, connection:
        if fault == "ledger_payload":
            payload = json.loads(
                connection.execute("SELECT payload FROM ledger_meta").fetchone()[0]
            )
            payload["portfolio_scope"] = "PRIVATECANARY"
            connection.execute("UPDATE ledger_meta SET payload=?", (json.dumps(payload),))
        elif fault == "obsolete_schema":
            connection.execute("PRAGMA user_version=1000000")
    with closing(sqlite3.connect(market)) as connection, connection:
        if fault == "market_schema":
            connection.execute("DROP TABLE jquants_daily_bars")
        elif fault == "invalid_low":
            connection.execute("UPDATE jquants_daily_bars SET low=-1")
    source_bytes = app.read_bytes(), market.read_bytes()
    market_arg = private / "missing.sqlite" if fault == "missing_market" else market
    output = private / "report.yaml"

    assert (
        main(
            [
                "--db",
                str(app),
                "--sqlite-path",
                str(market_arg),
                "--asof",
                ASOF.isoformat(),
                "--out",
                str(output),
            ]
        )
        == 1
    )

    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == f"error: limit outcome measurement failed ({error_type})\n"
    assert "PRIVATECANARY" not in captured.err
    assert str(tmp_path) not in captured.err
    assert not output.exists()
    assert (app.read_bytes(), market.read_bytes()) == source_bytes
    if fault == "missing_market":
        assert not market_arg.exists()


def test_cli_output_failure_keeps_existing_file_without_logging_its_path(tmp_path, capsys):
    app, market = _expired_case(tmp_path)
    output = tmp_path / "PRIVATECANARY.yaml"
    output.write_text("existing private report")
    source_bytes = app.read_bytes(), market.read_bytes()

    assert (
        main(
            [
                "--db",
                str(app),
                "--sqlite-path",
                str(market),
                "--asof",
                ASOF.isoformat(),
                "--out",
                str(output),
            ]
        )
        == 1
    )

    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == "error: limit outcome report write failed (FileExistsError)\n"
    assert "PRIVATECANARY" not in captured.err
    assert str(tmp_path) not in captured.err
    assert output.read_text() == "existing private report"
    assert (app.read_bytes(), market.read_bytes()) == source_bytes
