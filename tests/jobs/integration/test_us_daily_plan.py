from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from urllib.parse import parse_qs, urlsplit

import pytest
from tests.helpers.alpaca_assets import SHORT_CLOSE as _ALPACA_CLOSE
from tests.helpers.alpaca_assets import asset as _asset
from tests.helpers.alpaca_assets import receipt as _receipt
from tests.jobs.integration.test_listing_master_current import (
    _Store,
    read_current_listing_master,
)
from tests.jobs.integration.test_listing_master_rakuten import legacy_us_listing
from tests.jobs.integration.test_us_technical_input import _CUTOFF as _TECHNICAL_CUTOFF
from tests.jobs.integration.test_us_technical_input import _DAYS, _calendars

from baibai_engine.data_collection.providers.alpaca import MAX_SYMBOLS
from baibai_engine.machine_analysis.observations.stocks.alpaca_listing_input import (
    prepare_alpaca_research_inventory,
)
from baibai_engine.machine_analysis.observations.stocks.listing_master import (
    ObservedListing,
)
from baibai_engine.machine_analysis.observations.stocks.listing_master_file import (
    CurrentRakutenScope,
    RakutenBrokerRow,
    active_us_listing_ids,
    active_us_listing_sha256,
    encode_current_listing_master,
)
from baibai_engine.machine_analysis.observations.stocks.us_universe import (
    RakutenOrdinaryRow,
    parse_rakuten_ordinary_snapshot,
    rakuten_listing_key,
)
from baibai_jobs.integration.listing_master_current import LISTING_MASTER_CURRENT_KEY
from baibai_jobs.integration.us_daily_plan import (
    TECHNICAL_STARTER_SESSIONS,
    plan_current_us_daily_prices,
    plan_us_technical_scope,
    starter_history_first,
)
from baibai_jobs.integration.us_technical_handoff import _batches

_FRI = date(2026, 11, 27)
_MON = date(2026, 11, 30)
_FRI_CLOCK = datetime(2026, 11, 27, 14, tzinfo=UTC)
_MON_CLOCK = datetime(2026, 11, 30, 14, tzinfo=UTC)
_CUTOFF = _MON_CLOCK + timedelta(minutes=20)
_ESTABLISHED = ("BRK.B", "GOOG", *(f"US{i:02}" for i in range(2 * MAX_SYMBOLS)))


def _listing(symbol, venue="XNAS", *, kind="not_flagged_fund"):
    return ObservedListing((venue, symbol), f"Synthetic {symbol}", kind)


def _store():
    store = _Store()
    before = (
        _listing("BRK.B", "XNYS"),
        _listing("BRK.A", "XNYS"),
        _listing("WMT", "XNYS"),
        *(_listing(symbol) for symbol in _ESTABLISHED[1:]),
        _listing("REUSE"),
        _listing("SELL"),
        _listing("STOP"),
        _listing("BOTH"),
        _listing("FUND", kind="fund"),
        _listing("BAD P", "XNYS"),
    )
    previous = legacy_us_listing(before, day=_FRI, received=_FRI_CLOCK)
    after = (
        *(row for row in before if row.key not in (("XNYS", "WMT"), ("XNAS", "REUSE"))),
        _listing("IPO"),
        _listing("WMT"),
        replace(_listing("REUSE"), security_name="Different issue after symbol reuse"),
        _listing("BOTH", "XNYS"),
    )
    retained = legacy_us_listing(after, day=_MON, received=_MON_CLOCK, previous=previous)
    store.store_object(LISTING_MASTER_CURRENT_KEY, encode_current_listing_master({"US": retained}))
    return store


def _attach(store, *, catalog=None, restrictions=None, clock=_MON_CLOCK):
    catalog = catalog or (
        "ticker,exchange\nBRK B,NYSE\n"
        + "".join(f"{symbol},NASDAQ\n" for symbol in _ESTABLISHED[1:])
        + "IPO,NASDAQ\nREUSE,NASDAQ\nWMT,NASDAQ\nSTOP,NASDAQ\nFUND,NASDAQ\n"
        "BAD P,NYSE\nMISSING,NASDAQ\nBOTH,NASDAQ\nBRK A,NYSE American\n"
    )
    restrictions = restrictions or (
        "ticker,exchange,restriction\nSELL,NASDAQ,sell_only\nSTOP,NASDAQ,buy_suspended\n"
    )
    snapshot = parse_rakuten_ordinary_snapshot(
        catalog,
        catalog_mode="cash_ordinary_tradable",
        effective_session=_MON,
        catalog_received_at=clock + timedelta(minutes=1),
        reported_count=len(catalog.splitlines()) - 1,
        exclusions_csv=restrictions,
        exclusions_received_at=clock + timedelta(minutes=2),
        exclusions_reported_count=len(restrictions.splitlines()) - 1,
    )
    current = read_current_listing_master(store)["US"]
    # Fixture of an already-bound legacy packet. No obsolete writer or new private master.
    ids = active_us_listing_ids(current)
    states = {
        "buyable": "catalog_target",
        "sell_only": "sell_only",
        "buy_suspended": "buy_suspended",
    }
    rows = tuple(
        sorted(
            (
                RakutenBrokerRow(
                    key,
                    ids[key],
                    row.ticker,
                    states[
                        row.buy_status if isinstance(row, RakutenOrdinaryRow) else row.restriction
                    ],
                )
                for row in (*snapshot.rows, *snapshot.restriction_only)
                if (key := rakuten_listing_key(row.ticker, row.exchange)) in ids
            ),
            key=lambda row: row.listing_key,
        )
    )
    scope = CurrentRakutenScope(
        _MON,
        clock + timedelta(minutes=1),
        clock + timedelta(minutes=2),
        snapshot.reported_count,
        len(restrictions.splitlines()) - 1,
        active_us_listing_sha256(ids),
        rows,
    )
    return replace(current, rakuten=scope)


def _plan(current, *, price_session=_FRI, cutoff=_CUTOFF, adjustment="raw"):
    return plan_current_us_daily_prices(
        current,
        today_open=True,
        price_session=price_session,
        cutoff=cutoff,
        adjustment=adjustment,
    )


def test_complete_current_intersection_plans_every_eligible_symbol_for_previous_price_session():
    current = _attach(_store())
    plan = _plan(current)
    assert plan is not None
    assert (plan.listing_session, plan.price_session) == (_MON, _FRI)
    assert [len(batch.query.symbols) for batch in plan.batches] == [MAX_SYMBOLS, MAX_SYMBOLS, 2]
    assert tuple(target.listing_key[1] for target in plan.targets) == _ESTABLISHED
    ids = {row.key: row.instrument_id for row in current.slice.rows}
    assert all(ids[target.listing_key] == target.instrument_id for target in plan.targets)
    assert tuple(key for batch in plan.batches for key in batch.expected) == tuple(
        (symbol, _FRI) for symbol in _ESTABLISHED
    )
    for batch in plan.batches:
        params = parse_qs(urlsplit(batch.query.url()).query)
        assert params["feed"] == ["sip"]
        assert params["currency"] == ["USD"]
        assert params["asof"] == ["-"]
        assert params["adjustment"] == ["raw"]


def test_same_day_price_is_distinct_from_older_symbol_instance_or_old_venue():
    current = _attach(_store())
    plan = _plan(current, price_session=_MON, adjustment="split")
    assert plan is not None
    assert {symbol for batch in plan.batches for symbol in batch.query.symbols} == {
        *_ESTABLISHED,
        "IPO",
        "REUSE",
        "WMT",
    }
    assert all(
        batch.query.adjustment == "split" and batch.session_dates == (_MON,)
        for batch in plan.batches
    )
    assert any(target.listing_key == ("XNAS", "WMT") for target in plan.targets)
    assert not any(target.listing_key == ("XNYS", "WMT") for target in plan.targets)


def test_absent_stale_wrong_identity_or_only_restricted_scope_is_not_an_empty_success():
    store = _store()
    assert _plan(None) is None
    assert _plan(read_current_listing_master(store)["US"]) is None
    current = _attach(
        store,
        catalog="ticker,exchange\nSELL,NASDAQ\n",
        restrictions="ticker,exchange,restriction\nSELL,NASDAQ,sell_only\n",
    )
    assert _plan(current) is None
    healthy = _attach(_store())
    assert _plan(healthy, cutoff=_MON_CLOCK) is None
    assert _plan(healthy, cutoff=_CUTOFF + timedelta(days=1)) is None
    assert healthy.rakuten is not None
    first, *remaining = healthy.rakuten.rows
    mismatched = replace(
        healthy.rakuten, rows=(replace(first, instrument_id="wrong-id"), *remaining)
    )
    assert _plan(replace(healthy, rakuten=mismatched)) is None


def test_session_arguments_do_not_relabel_future_price_or_stale_scope():
    current = _attach(_store())
    with pytest.raises(ValueError, match="price session cannot follow"):
        _plan(current, price_session=_MON + timedelta(days=1))
    assert (
        plan_current_us_daily_prices(
            current, today_open=False, price_session=_FRI, cutoff=_CUTOFF, adjustment="raw"
        )
        is None
    )


def test_alpaca_split_history_does_not_start_at_current_roster_discovery():
    assets = (_asset(1, "ACTIVE"), _asset(2, "NEW"))
    retained = prepare_alpaca_research_inventory(
        _receipt(assets[0], received_at=_ALPACA_CLOSE - timedelta(days=90))
    ).current
    current = prepare_alpaca_research_inventory(
        _receipt(*assets, received_at=_ALPACA_CLOSE - timedelta(minutes=1)), previous=retained
    ).current

    scope = plan_us_technical_scope(
        current,
        _calendars(),
        cutoff=_TECHNICAL_CUTOFF,
        closed_session_pin=True,
        expected_price_session=_FRI,
    )

    assert scope is not None
    assert scope.calendar.trading_dates == _DAYS
    assert [target.listing_key[1] for target in scope.targets] == ["ACTIVE", "NEW"]
    assert scope.first == {"ACTIVE": 0, "NEW": 0}
    assert starter_history_first(scope) == {
        "ACTIVE": len(_DAYS) - TECHNICAL_STARTER_SESSIONS,
        "NEW": len(_DAYS) - TECHNICAL_STARTER_SESSIONS,
    }
    (batch,) = _batches(replace(scope, first=starter_history_first(scope)))
    assert batch.query.symbols == ("ACTIVE", "NEW")
    assert batch.session_dates == _DAYS[-TECHNICAL_STARTER_SESSIONS:]
