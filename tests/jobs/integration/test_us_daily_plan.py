from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from urllib.parse import parse_qs, urlsplit

import pytest
from tests.helpers.alpaca_assets import SHORT_CLOSE as _ALPACA_CLOSE
from tests.helpers.alpaca_assets import asset as _asset
from tests.helpers.alpaca_assets import receipt as _receipt
from tests.helpers.legacy_us_listing import legacy_us_listing_bytes
from tests.jobs.integration.test_us_technical_input import _CUTOFF as _TECHNICAL_CUTOFF
from tests.jobs.integration.test_us_technical_input import _DAYS, _calendars

from baibai_engine.data_collection.providers.alpaca import MAX_SYMBOLS
from baibai_engine.machine_analysis.observations.stocks.alpaca_listing_input import (
    prepare_alpaca_research_inventory,
)
from baibai_engine.machine_analysis.observations.stocks.listing_master_file import (
    decode_current_listing_market,
    encode_current_listing_master,
)
from baibai_jobs.integration.us_daily_plan import (
    TECHNICAL_STARTER_SESSIONS,
    plan_current_us_daily_prices,
    plan_us_technical_scope,
    starter_history_first,
)
from baibai_jobs.integration.us_technical_handoff import _batches

_FRI = date(2026, 11, 27)
_MON = date(2026, 11, 30)
_MON_CLOCK = datetime(2026, 11, 30, 14, tzinfo=UTC)
_CUTOFF = _MON_CLOCK + timedelta(minutes=20)
_ESTABLISHED = ("BRK.B", "GOOG", *(f"US{i:02}" for i in range(2 * MAX_SYMBOLS)))


def _fixed_current():
    current = decode_current_listing_market(legacy_us_listing_bytes("daily"), "US")
    assert current is not None
    return current


def _plan(current, *, price_session=_FRI, cutoff=_CUTOFF, adjustment="raw"):
    return plan_current_us_daily_prices(
        current,
        today_open=True,
        price_session=price_session,
        cutoff=cutoff,
        adjustment=adjustment,
    )


def test_complete_current_intersection_plans_every_eligible_symbol_for_previous_price_session():
    current = _fixed_current()
    assert current.received_count == 52
    assert len(current.slice.rows) == 53
    assert encode_current_listing_master({"US": current}) == legacy_us_listing_bytes("daily")
    plan = _plan(current)
    assert plan is not None
    assert len(plan.targets) == 42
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
    current = _fixed_current()
    plan = _plan(current, price_session=_MON, adjustment="split")
    assert plan is not None
    assert len(plan.targets) == 45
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
    native = {row.key: row for row in current.slice.rows}
    assert native["XNYS", "WMT"].listing_state == "unverified"
    assert native["XNAS", "WMT"].instrument_id != native["XNYS", "WMT"].instrument_id
    assert (
        native["XNAS", "BOTH"].listing_state == native["XNYS", "BOTH"].listing_state == "unverified"
    )
    assert native["XNAS", "REUSE"].identity_since == _MON
    assert (
        next(t.instrument_id for t in plan.targets if t.listing_key == ("XNAS", "REUSE"))
        == "us:XNAS:REUSE:2026-11-30:9e2d90193cd35722be465cef50f74141"
    )
    assert any(t.listing_key == ("XNYS", "BRK.B") for t in plan.targets)


def test_absent_stale_wrong_identity_or_only_restricted_scope_is_not_an_empty_success():
    healthy = _fixed_current()
    assert healthy.rakuten is not None
    assert _plan(None) is None
    assert _plan(replace(healthy, rakuten=None)) is None
    sell_only = next(row for row in healthy.rakuten.rows if row.state == "sell_only")
    restricted = replace(healthy.rakuten, catalog_count=1, exclusions_count=1, rows=(sell_only,))
    assert _plan(replace(healthy, rakuten=restricted)) is None
    assert _plan(healthy, cutoff=_MON_CLOCK) is None
    assert _plan(healthy, cutoff=_CUTOFF + timedelta(days=1)) is None
    first, *remaining = healthy.rakuten.rows
    mismatched = replace(
        healthy.rakuten, rows=(replace(first, instrument_id="wrong-id"), *remaining)
    )
    assert _plan(replace(healthy, rakuten=mismatched)) is None


def test_session_arguments_do_not_relabel_future_price_or_stale_scope():
    current = _fixed_current()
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
