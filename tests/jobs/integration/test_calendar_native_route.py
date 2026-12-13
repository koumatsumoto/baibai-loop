"""Native calendar commits without prior release/L2; quota halts later sources."""

import json
from datetime import datetime, timedelta

from tests.helpers.calendar_native import AT, DAY, attempt
from tests.helpers.r2_store import MemoryR2Store

import baibai_engine.data_collection.providers.jquants.http as http
import baibai_engine.storage.snapshots.objects as objects
import baibai_jobs.integration.source_handoff as handoff
from baibai_engine.data_collection.providers.jquants.calendar_native import (
    HEAD_KEY,
    CalendarL1,
    interval,
)
from baibai_engine.data_collection.providers.jquants.contracts import (
    JQuantsPage,
    JQuantsRateLimitError,
)


def setup(tmp_path, monkeypatch, client):
    store = MemoryR2Store()
    CalendarL1(store, tmp_path / "initialize").initialize()
    from baibai_jobs.acquisition import (
        jquants_margin_alerts_native,
        jquants_margin_interest_native,
        jquants_master_native,
        jquants_price_native,
        jquants_short_sale_reports_native,
    )

    for module, method in (
        (jquants_price_native, "acquire_price_native"),
        (jquants_margin_alerts_native, "acquire_margin_alerts_native"),
        (jquants_short_sale_reports_native, "acquire_short_sale_reports_native"),
        (jquants_margin_interest_native, "acquire_margin_interest_native"),
    ):
        monkeypatch.setattr(
            module,
            method,
            lambda *a, **kw: {
                "failed": 0,
                "held": 0,
                "incomplete": 0,
                "remaining": {"unknown_calendar_days": [], "unknown_incomplete_requests": []},
            },
        )
    monkeypatch.setattr(
        jquants_master_native,
        "acquire_master_native",
        lambda *a, **kw: jquants_master_native.MasterNativeAcquisition(
            {"failed": 0, "held": 0, "incomplete": 0}
        ),
    )
    monkeypatch.setattr(handoff, "Boto3R2Store", lambda **_: store)
    monkeypatch.setattr(http, "JQuantsHTTP", lambda *_: client)
    return store


class Client:
    def __init__(self, failure=None):
        self.failure, self.calls = failure, []

    def close(self):
        pass

    def pages(self, source, params):
        from datetime import date

        self.calls.append((source, params))
        assert source == "market_calendar"
        if self.failure:
            raise self.failure
        yield JQuantsPage(
            source,
            params,
            AT,
            json.dumps(
                {
                    "data": [
                        {"Date": day.isoformat(), "HolDiv": "0"}
                        for day in interval(
                            date.fromisoformat(params["from"]), date.fromisoformat(params["to"])
                        )
                    ]
                }
            ).encode(),
        )


def test_calendar_commit_is_not_dependent_on_old_release_or_l2(tmp_path, monkeypatch):
    store = setup(tmp_path, monkeypatch, Client())
    monkeypatch.setattr(
        objects, "open_lake", lambda **_: (_ for _ in ()).throw(ValueError("old release absent"))
    )
    assert handoff._acquire_market_l1(DAY, tmp_path / "acquire")
    fixed = CalendarL1(store, tmp_path / "cold").fixed()
    assert fixed.plan(start=DAY - timedelta(days=7), end=DAY + timedelta(days=45)) == ()
    assert len(fixed.value()["days"]) == 53
    assert (
        json.loads((tmp_path / "acquire/calendar-native-result.json").read_text())["changed"] == 1
    )


def test_schedule_uses_the_same_calendar_snapshot_as_its_acquisition_result(tmp_path, monkeypatch):
    from baibai_jobs.acquisition import jquants_calendar_native as calendar

    client = Client()
    store = setup(tmp_path, monkeypatch, client)
    monkeypatch.setenv("GITHUB_EVENT_NAME", "schedule")
    acquire = calendar.acquire_calendar_native

    class SessionClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return AT.replace(hour=9).astimezone(tz)

    monkeypatch.setattr(handoff, "datetime", SessionClock)

    def correct_after_acquisition(owner, **kwargs):
        result = acquire(owner, **kwargs, clock=lambda: AT)
        # An independent writer opens the session after this batch has already fixed its calendar.
        owner.commit([attempt("later-open", hour=1)])
        return result

    monkeypatch.setattr(calendar, "acquire_calendar_native", correct_after_acquisition)
    assert handoff._acquire_market_l1(DAY, tmp_path / "first")
    first = json.loads((tmp_path / "first/result.json").read_bytes())
    assert first["independent_l1"]["master"] == {"status": "not_required_non_business_day"}

    monkeypatch.setattr(calendar, "acquire_calendar_native", acquire)
    store.get_keys.clear()
    assert handoff._acquire_market_l1(DAY, tmp_path / "second")
    second = json.loads((tmp_path / "second/result.json").read_bytes())
    assert second["independent_l1"]["master"]["incomplete"] == 0
    assert store.get_keys.count(HEAD_KEY) == 2  # window + final handoff; no caller rereads
    assert len(client.calls) == 1  # the correction was already present for the next cycle


def test_final_calendar_quota_halts_price_master_and_remaining_market_gets(tmp_path, monkeypatch):
    client = Client(JQuantsRateLimitError("quota"))
    setup(tmp_path, monkeypatch, client)
    assert not handoff._acquire_market_l1(DAY, tmp_path / "acquire")
    report = json.loads((tmp_path / "acquire/result.json").read_text())
    sources = report["independent_l1"]
    assert set(sources) == {
        "market_calendar",
        "daily_bars",
        "master",
        "margin_alerts",
        "short_sale_reports",
        "margin_interest",
    }
    assert all(value.get("halted") for value in sources.values())
    assert len(client.calls) == 1
