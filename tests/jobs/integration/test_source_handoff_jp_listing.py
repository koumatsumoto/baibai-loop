"""Run the real JP-master and market-calendar native owners through source handoff."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta

import pytest
from tests.helpers.master_calendar_native import pinned_jp_listing
from tests.helpers.r2_store import MemoryR2Store
from tests.helpers.screening_sqlite import make_master_records
from tests.jobs.integration.test_listing_master_current import read_current_listing_master

from baibai_engine.data_collection.providers.jquants import http
from baibai_engine.data_collection.providers.jquants.calendar_native import CalendarL1
from baibai_engine.data_collection.providers.jquants.contracts import (
    JQuantsAcquisitionError,
    JQuantsPage,
    JQuantsRateLimitError,
)
from baibai_engine.data_collection.providers.jquants.master_native import PREFIX, MasterL1
from baibai_engine.data_collection.providers.jquants.price_native import PriceL1
from baibai_engine.storage.objects.r2 import R2OperationStopped
from baibai_engine.storage.snapshots import objects
from baibai_jobs.acquisition import (
    jquants_calendar_native,
    jquants_margin_alerts_native,
    jquants_margin_interest_native,
    jquants_master_native,
    jquants_price_native,
    jquants_short_sale_reports_native,
)
from baibai_jobs.integration import jp_listing_refresh, source_handoff
from baibai_jobs.integration.listing_master_current import (
    LISTING_MASTER_CURRENT_KEY,
)

_DAY = date(2026, 11, 27)
_EVALUATED = datetime(2026, 11, 27, 9, tzinfo=UTC)
_RECEIVED = _EVALUATED - timedelta(minutes=1)


class _Store(MemoryR2Store):
    def get_checked_object(self, key, *, max_bytes):
        item = self.get_bytes_with_metadata(key)
        assert item is None or len(item[0]) <= max_bytes
        return item


class _StartClock(datetime):
    @classmethod
    def now(cls, tz=None):
        return (_RECEIVED - timedelta(seconds=2)).astimezone(tz)


class _Client:
    def __init__(self, session, case):
        self.session, self.case, self.calls = session, case, []

    def close(self):
        pass

    def pages(self, source, params):
        self.calls.append(source)
        session = self.session.isoformat()
        query = f"{self.session:%Y%m%d}"
        if source == "market_calendar":
            spans_midnight = self.case.startswith(("delayed-", "rollover-"))
            next_day = self.session + timedelta(days=1)
            assert params == {
                "from": query,
                "to": f"{next_day:%Y%m%d}" if spans_midnight else query,
            }
            division = {"closed": "0", "half": "2", "ambiguous-calendar": "unused"}.get(
                self.case, "1"
            )
            rows = [{"Date": session, "HolDiv": division}]
            if spans_midnight:
                rows.append(
                    {
                        "Date": next_day.isoformat(),
                        "HolDiv": "1" if self.case.endswith(("newer-open", "unproved")) else "0",
                    }
                )
            yield JQuantsPage(source, params, _RECEIVED, json.dumps({"data": rows}).encode())
            return
        if source == "daily_bars":
            assert params == {"date": query}
            rows = [] if self.case == "closed" else [{"Code": "13010", "Date": session, "C": 100}]
            received = _RECEIVED + timedelta(seconds=2 * (self.calls.count(source) - 1))
            yield JQuantsPage(source, params, received, json.dumps({"data": rows}).encode())
            return
        assert source == "master"
        roster_day = self.session + timedelta(days=int(self.case == "delayed-newer-open"))
        assert params == {"date": f"{roster_day:%Y%m%d}"}
        if self.case == "authorization":
            raise JQuantsAcquisitionError("J-Quants HTTP status 403: private test body")
        if self.case == "quota":
            raise JQuantsRateLimitError("private test body")
        if self.case == "closed":
            yield JQuantsPage(source, params, _RECEIVED, b'{"data":[]}')
            return
        day = roster_day + timedelta(days=int(self.case == "wrong-day"))
        rows = make_master_records(day)
        yield JQuantsPage(
            source,
            params,
            _RECEIVED - timedelta(seconds=1),
            json.dumps({"data": rows[:2000], "pagination_key": "next"}).encode(),
        )
        if self.case != "partial":
            yield JQuantsPage(
                source,
                {**params, "pagination_key": "next"},
                _RECEIVED,
                json.dumps({"data": rows[2000:]}).encode(),
            )


@pytest.mark.parametrize(
    ("case", "status", "code"),
    [
        ("open", "updated", 0),
        ("half", "updated", 0),
        ("closed", "closed", 0),
        ("manual-closed", "closed", 0),
        ("wrong-day", "unavailable", 0),
        ("partial", "unavailable", 0),
        ("ambiguous-calendar", "unavailable", 0),
        ("unproved-closure", "unavailable", 0),
        ("authorization", "unavailable", 0),
        ("quota", "provider_halted", 0),
        ("historical", "not_current_session", 0),
        ("delayed-closed-today", "updated", 0),
        ("delayed-newer-open", "updated", 0),
        ("delayed-manual", "not_current_session", 0),
        ("delayed-missing", "not_current_session", 0),
        ("delayed-unproved", "not_current_session", 0),
        ("rollover-closed", "updated", 0),
        ("rollover-newer-open", "not_current_session", 0),
        ("historical-closed-pack-missing", "not_current_session", 0),
        ("credit-incomplete", "updated", 0),
        ("credit-failed", "updated", 1),
        ("credit-held", "updated", 1),
        ("credit-quota", "updated", 1),
        ("credit-store-stop", None, None),
    ],
)
def test_native_current_write_reuses_exact_capture_not_a_second_master_replay(
    tmp_path,
    monkeypatch,
    capsys,
    case,
    status,
    code,
):
    delayed = case.startswith("delayed-")
    rollover = case.startswith("rollover-")
    session = _DAY - timedelta(days=1) if delayed or case.startswith("historical") else _DAY
    store = _Store()
    CalendarL1(store, tmp_path / "init-calendar").initialize()
    MasterL1(store, tmp_path / "init-master").initialize()
    PriceL1(store, tmp_path / "init-price").initialize()
    store.store_object("lake/pointers/market/current.json", b"untouched")
    prior = tmp_path / "prior-listing.json"
    if case == "closed":
        pinned_jp_listing(as_of=session - timedelta(days=1), output=prior)
        store.store_object(LISTING_MASTER_CURRENT_KEY, prior.read_bytes())
    client = _Client(
        session, "closed" if case in {"manual-closed", "historical-closed-pack-missing"} else case
    )
    monkeypatch.setenv(
        "GITHUB_EVENT_NAME",
        "workflow_dispatch" if case in {"manual-closed", "delayed-manual"} else "schedule",
    )
    monkeypatch.setattr(source_handoff, "FINANCIAL_HISTORY_DAYS", 0)
    monkeypatch.setattr(source_handoff, "Boto3R2Store", lambda **_: store)
    monkeypatch.setattr(http, "JQuantsHTTP", lambda *_: client)

    class RunClock(datetime):
        @classmethod
        def now(cls, tz=None):
            now = _EVALUATED + timedelta(days=int(rollover and "master" in client.calls))
            return now.astimezone(tz)

    monkeypatch.setattr(source_handoff, "datetime", RunClock)
    for module in (jquants_master_native, jquants_calendar_native, jquants_price_native):
        monkeypatch.setattr(module, "datetime", _StartClock)
    monkeypatch.setattr(
        jquants_calendar_native,
        "calendar_window",
        lambda *_: (session, session + timedelta(days=int(delayed or rollover))),
    )
    monkeypatch.setattr(objects, "open_lake", lambda **_: pytest.fail("attempted Lake restore"))
    if case == "unproved-closure":
        acquire = jquants_calendar_native.acquire_calendar_native

        def misleading_closure(*args, **kwargs):
            result, fixed = acquire(*args, **kwargs)
            head = fixed.value()
            head["days"][session.isoformat()]["division"] = "0"  # original says open
            return result, replace(fixed, payload=json.dumps(head).encode())

        monkeypatch.setattr(jquants_calendar_native, "acquire_calendar_native", misleading_closure)
    if case in {"delayed-missing", "delayed-unproved"}:
        acquire = jquants_calendar_native.acquire_calendar_native

        def modify_next_day_scope(*args, **kwargs):
            result, fixed = acquire(*args, **kwargs)
            head = fixed.value()
            if case == "delayed-missing":
                del head["days"][_DAY.isoformat()]
            else:
                head["days"][_DAY.isoformat()]["division"] = "0"  # original says open
            return result, replace(fixed, payload=json.dumps(head).encode())

        monkeypatch.setattr(
            jquants_calendar_native, "acquire_calendar_native", modify_next_day_scope
        )
    if case == "historical-closed-pack-missing":
        acquire = jquants_calendar_native.acquire_calendar_native

        def lose_pack_after_receipt(*args, **kwargs):
            result = acquire(*args, **kwargs)
            pack = next(key for key in store.values if "/market-calendar/v1/packs/" in key)
            del store.values[pack]
            store.get_keys.clear()
            return result

        monkeypatch.setattr(
            jquants_calendar_native, "acquire_calendar_native", lose_pack_after_receipt
        )
    observed = []
    for module, name in (
        (jquants_margin_alerts_native, "acquire_margin_alerts_native"),
        (jquants_short_sale_reports_native, "acquire_short_sale_reports_native"),
        (jquants_margin_interest_native, "acquire_margin_interest_native"),
    ):

        def done(*_args, name=name, **_kwargs):
            observed.append(name)
            credit = name == "acquire_margin_interest_native"
            if credit and case == "credit-store-stop":
                raise R2OperationStopped("private test body", http_status=403)
            return {
                "failed": int(credit and case in {"credit-failed", "credit-quota"}),
                "held": int(credit and case == "credit-held"),
                "halted": int(credit and case == "credit-quota"),
                "incomplete": int(credit and case.startswith("credit-")),
                "remaining": {
                    "unknown_calendar_days": ["2026-11-26"]
                    if credit and case == "credit-incomplete"
                    else [],
                    "unknown_incomplete_requests": ["private native receipt"]
                    if credit and case == "credit-incomplete"
                    else [],
                },
                "calendar_sha256": "private calendar digest",
            }

        monkeypatch.setattr(module, name, done)
    refresh = jp_listing_refresh.refresh_current_jp_listings
    examined = []

    def check_no_replay(*args, **kwargs):
        before = len(store.get_keys)
        try:
            return refresh(*args, **kwargs)
        finally:
            assert not any(key.startswith(PREFIX) for key in store.get_keys[before:])
            examined.append(True)

    monkeypatch.setattr(jp_listing_refresh, "refresh_current_jp_listings", check_no_replay)

    def run(directory):
        return source_handoff.main(
            [
                "acquire",
                "--source",
                "jquants-market",
                "--asof",
                session.isoformat(),
                "--directory",
                str(directory),
            ]
        )

    directory = tmp_path / "route"
    if case == "credit-store-stop":
        with pytest.raises(R2OperationStopped) as stopped:
            run(directory)
        assert stopped.value.http_status == 403
        assert observed[-1] == "acquire_margin_interest_native"
        assert not (directory / "result.json").exists()
    else:
        assert run(directory) == code

    assert store.get_bytes("lake/pointers/market/current.json") == b"untouched"
    assert not store.delete_keys
    captured = capsys.readouterr()
    diagnostic = captured.err
    assert "private test body" not in diagnostic + captured.out
    assert "private native receipt" not in captured.out
    assert "private calendar digest" not in captured.out
    summaries = [
        item
        for line in captured.out.splitlines()
        if line.startswith("{") and (item := json.loads(line)).get("source") == "jquants-market"
    ]
    retained = tuple(
        PriceL1(store, tmp_path / "read-price").fixed().requests(store, days=[session])
    )
    assert len(retained) == 1
    assert retained[0].request is not None
    assert retained[0].first_query == {"date": session.isoformat()}
    assert retained[0].request.records() == (
        []
        if client.case == "closed"
        else [{"Code": "13010", "Date": session.isoformat(), "C": 100}]
    )
    if case == "credit-store-stop":
        assert summaries == []
        assert read_current_listing_master(store)["JP"].slice.session == session
        return

    report = json.loads((directory / "result.json").read_bytes())
    assert len(summaries) == 1
    summary = summaries[0]
    assert summary["asof"] == report["asof"]
    assert summary["listing_master_current"] == report["listing_master_current"]
    public_sources = summary["independent_l1"]
    assert public_sources.keys() == report["independent_l1"].keys()
    assert public_sources["daily_bars"] == report["independent_l1"]["daily_bars"]
    assert public_sources["master"] == report["independent_l1"]["master"]
    assert public_sources["market_calendar"] == report["independent_l1"]["market_calendar"]
    if case == "quota":
        assert public_sources["margin_alerts"] == {"halted": 1, "status": "provider_halted"}
        assert public_sources["short_sale_reports"] == public_sources["margin_alerts"]
        assert public_sources["margin_interest"] == public_sources["margin_alerts"]
    else:
        for source in ("margin_alerts", "short_sale_reports", "margin_interest"):
            assert "calendar_sha256" not in public_sources[source]
            assert "remaining" not in public_sources[source]
            for name in ("failed", "held", "halted", "incomplete"):
                assert public_sources[source][name] == report["independent_l1"][source][name]
        assert public_sources["margin_interest"]["unknown_calendar_days"] == int(
            case == "credit-incomplete"
        )
        assert public_sources["margin_interest"]["unknown_incomplete_requests"] == int(
            case == "credit-incomplete"
        )
    assert report["acquisition"]["status"] == "native_l1"
    assert report["asof"] == session.isoformat()
    assert report["listing_master_current"]["status"] == status
    roster_session = _DAY if case == "delayed-newer-open" else session
    assert report["listing_master_current"].get("session") == (
        roster_session.isoformat() if status == "updated" else None
    )
    native_master = report["independent_l1"]["master"]
    assert (native_master.get("status") == "not_required_non_business_day") == (case == "closed")
    if case == "closed":
        assert native_master == {"status": "not_required_non_business_day"}
        assert report["independent_l1"]["daily_bars"]["changed"] == 1
        assert client.calls == ["market_calendar", "daily_bars"]
        assert not any(key.startswith(PREFIX + "packs/") for key in store.put_keys)
    elif case == "rollover-newer-open":
        assert client.calls == ["market_calendar", "daily_bars", "master"]
        assert native_master["failed"] == 0
    elif status == "not_current_session":
        if case == "historical-closed-pack-missing":
            assert not any("/market-calendar/v1/packs/" in key for key in store.get_keys)
        assert client.calls == ["market_calendar", "daily_bars"]
        assert native_master == {"status": "not_current_session"}
        assert not any(key.startswith(PREFIX + "packs/") for key in store.put_keys)
    else:
        assert client.calls == ["market_calendar", "daily_bars", "master"]
        if case == "manual-closed":
            assert native_master["incomplete"] == 1  # explicit raw empty is not a roster
    assert len(examined) == int(case not in {"closed", "quota"} and status != "not_current_session")
    assert ("optional J-Quants margin balance coverage is incomplete" in diagnostic) == (
        case == "credit-incomplete"
    )
    if case.startswith("credit-"):
        assert report["independent_l1"]["margin_interest"]["incomplete"] == 1
    assert len(observed) == (0 if case == "quota" else 3)
    if case == "quota":
        assert report["independent_l1"]["master"]["halted"] == 1
        assert report["independent_l1"]["margin_alerts"]["status"] == "provider_halted"
    if status == "updated":
        result = read_current_listing_master(store)["JP"]
        assert result.slice.session == roster_session
        assert result.received_at == _RECEIVED
        assert result.received_count == 2500
        assert store.put_keys.count(LISTING_MASTER_CURRENT_KEY) == 1
        if rollover:
            return
        second = tmp_path / "repeat"

        class RetryClock(datetime):
            @classmethod
            def now(cls, tz=None):
                return (_RECEIVED + timedelta(seconds=1)).astimezone(tz)

        monkeypatch.setattr(jquants_price_native, "datetime", RetryClock)
        store.get_keys.clear()
        assert run(second) == code
        assert len([key for key in store.get_keys if key.startswith(PREFIX + "packs/")]) == 1
        assert json.loads((second / "result.json").read_bytes())["listing_master_current"] == {
            "status": "unchanged",
            "session": roster_session.isoformat(),
        }
        assert client.calls == ["market_calendar", "daily_bars", "master", "daily_bars"]
        assert store.put_keys.count(LISTING_MASTER_CURRENT_KEY) == 1
    elif case == "closed":
        assert store.get_bytes(LISTING_MASTER_CURRENT_KEY) == prior.read_bytes()
        assert LISTING_MASTER_CURRENT_KEY not in store.put_keys
    else:
        assert LISTING_MASTER_CURRENT_KEY not in store.values
