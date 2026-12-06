"""Native master original integrity and idempotent acquisition."""

import json
import sqlite3
from datetime import UTC, date, datetime, timedelta

import pytest
from tests.helpers.lake_release import market_store
from tests.helpers.r2_store import MemoryR2Store
from tests.jobs.integration.test_master_native_models import attempt, records

from baibai_engine.data_collection.providers.jquants.contracts import JQuantsPage
from baibai_engine.data_collection.providers.jquants.master_native import MasterL1
from baibai_engine.machine_analysis.generation.master_inputs import (
    INPUT_PREFIX as MASTER_INPUT_PREFIX,
)
from baibai_engine.storage.json import write_json_atomic
from baibai_jobs.integration.master_native import fixed_input, materialize_saved_input

DAY = date(2026, 11, 4)
AT = datetime(2026, 11, 4, 3, tzinfo=UTC)
NOW = datetime(2026, 11, 4, 7, tzinfo=UTC)


def context(tmp_path, *, attempts=None):
    store = MemoryR2Store()
    owner = MasterL1(store, tmp_path / "native")
    owner.initialize()
    owner.commit(attempts or [attempt("native", day=DAY, at=AT)])
    market = market_store(tmp_path / "market.sqlite", short_sale_reports=())
    with sqlite3.connect(market) as conn:
        conn.execute("INSERT INTO jquants_market_calendar VALUES (?,1)", (DAY.isoformat(),))
    from baibai_engine.data_collection.providers.jquants.calendar_native import (
        CalendarAttempt,
        CalendarL1,
    )

    calendar = CalendarL1(store, tmp_path / "calendar-native-fixture")
    calendar.initialize()
    calendar.commit(
        [
            CalendarAttempt(
                "calendar",
                DAY,
                DAY,
                None,
                (
                    JQuantsPage(
                        "market_calendar",
                        {"from": DAY.isoformat(), "to": DAY.isoformat()},
                        AT,
                        json.dumps({"data": [{"Date": DAY.isoformat(), "HolDiv": "1"}]}).encode(),
                    ),
                ),
            )
        ]
    )
    directory = tmp_path / "input"
    directory.mkdir()
    write_json_atomic(
        directory / "result.json",
        {"group": "tradingview", "created_at": AT.isoformat(), "canonical_generations": {}},
    )
    return store, owner, market, directory


@pytest.mark.parametrize("state", ["unadopted", "failed", "held"])
def test_master_replay_rejects_unresolved_fixed_scope_before_writing(tmp_path, state):
    attempts = [] if state == "unadopted" else [attempt("clean", day=DAY, at=AT)]
    changed = records(DAY)
    changed[0]["CoName"] = "未採用の訂正"
    attempts.append(
        attempt(
            "unresolved",
            day=DAY,
            at=AT if state == "held" else AT + timedelta(minutes=1),
            rows=changed,
            partial=state != "held",
        )
    )
    store, owner, market, _ = context(tmp_path, attempts=attempts)
    head = owner.fixed()
    scope = head.value()["scopes"][DAY.isoformat()]
    assert bool(scope.get("adopted")) == (state != "unadopted")
    assert bool(scope.get("held")) == (state == "held")
    assert scope.get("failure") or scope.get("held")
    saved = fixed_input(store, head, as_of=DAY, evaluated_at=NOW, days=[DAY])
    with sqlite3.connect(market) as conn:
        before = list(conn.iterdump())
    store.get_keys.clear()
    with pytest.raises(ValueError, match="native master replay acquisition is unresolved"):
        materialize_saved_input(store, saved, market=market, days=[DAY], require_resolved=True)
    assert len(store.get_keys) == 2
    assert all(key.startswith(MASTER_INPUT_PREFIX) for key in store.get_keys)
    with sqlite3.connect(market) as conn:
        assert list(conn.iterdump()) == before


def test_native_explicit_dates_do_not_refetch_fulfilled_cohort_dates(tmp_path, monkeypatch):
    from baibai_jobs.acquisition import jquants_master_native

    store, _owner, _market, _directory = context(tmp_path)
    store.close = lambda: None
    monkeypatch.setattr(jquants_master_native, "Boto3R2Store", lambda **_: store)
    monkeypatch.chdir(tmp_path)

    class Client:
        def close(self):
            pass

        def pages(self, *_):
            pytest.fail("fulfilled master must not be requested again")

    monkeypatch.setattr(jquants_master_native, "JQuantsHTTP", lambda *_: Client())
    assert jquants_master_native.main(["acquire", "--asof", DAY.isoformat()]) == 0
    assert not (tmp_path / "stores/market/market.sqlite").exists()
