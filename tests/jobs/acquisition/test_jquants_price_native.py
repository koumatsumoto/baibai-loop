"""Independent daily price acquisition survives unrelated projection/publication failures."""

import gzip
import json
from datetime import UTC, date, datetime, timedelta

import pytest
from tests.helpers.jquants_receipts import Session, body
from tests.helpers.r2_store import MemoryR2Store

from baibai_engine.data_collection.providers.jquants.contracts import (
    JQuantsAcquisitionError,
    JQuantsPage,
)
from baibai_engine.data_collection.providers.jquants.http import JQuantsHTTP
from baibai_engine.data_collection.providers.jquants.price_native import (
    PREFIX,
    PriceAttempt,
    PriceL1,
)
from baibai_engine.machine_analysis.observations.prices.from_l1 import rebuild_price_days
from baibai_jobs.acquisition.jquants_price_native import acquire_price_native

DAY = date(2026, 11, 2)
AT = datetime(2026, 11, 3, tzinfo=UTC)


class Client:
    def __init__(self, at=AT, *, close=100, partial=False, no_pages=False):
        self.at, self.close_value, self.partial, self.no_pages = at, close, partial, no_pages
        self.calls = []

    def close(self):
        pass

    def pages(self, source, params):
        self.calls.append((source, params))
        if not self.no_pages:
            yield JQuantsPage(
                source,
                params,
                self.at,
                json.dumps(
                    {
                        "data": [{"Code": "13010", "Date": DAY.isoformat(), "C": self.close_value}],
                        **({"pagination_key": "next"} if self.partial else {}),
                    }
                ).encode(),
            )
        if self.partial or self.no_pages:
            raise JQuantsAcquisitionError("provider interrupted")


def test_price_acquires_equal_and_corrected_cycles_without_any_l2(tmp_path):
    store = MemoryR2Store()
    PriceL1(store, tmp_path / "init").initialize()
    snapshots = []
    for count, value in enumerate((100, 100, 110)):
        clock = AT + timedelta(hours=count)
        owner = PriceL1(store, tmp_path / str(count))
        report = acquire_price_native(
            owner,
            start=DAY,
            end=DAY,
            revision_overlap_days=7,
            client=Client(clock, close=value),
            clock=lambda clock=clock: clock,
        )
        assert report["equal" if count == 1 else "changed"] == 1
        snapshots.append(owner.fixed())
    assert len([key for key in store.values if key.startswith(PREFIX + "packs/")]) == 2
    assert next(snapshots[0].requests(store, days=[DAY])).request.records()[0]["C"] == 100
    assert next(snapshots[2].requests(store, days=[DAY])).request.records()[0]["C"] == 110


@pytest.mark.parametrize("no_pages", [False, True])
def test_price_partial_or_no_page_failure_is_durable_and_recoverable(tmp_path, no_pages):
    store = MemoryR2Store()
    owner = PriceL1(store, tmp_path / "work")
    owner.initialize()
    report = acquire_price_native(
        owner,
        start=DAY,
        end=DAY,
        revision_overlap_days=0,
        client=Client(partial=not no_pages, no_pages=no_pages),
        clock=lambda: AT,
    )
    assert report["failed"] == 1
    failed = owner.fixed()
    assert next(failed.requests(store, days=[DAY])).error is not None
    fresh = PriceL1(store, tmp_path / "next")
    later = AT + timedelta(hours=1)
    assert (
        acquire_price_native(
            fresh,
            start=DAY,
            end=DAY,
            revision_overlap_days=0,
            client=Client(later),
            clock=lambda: later,
        )["changed"]
        == 1
    )
    assert failed.value()["scopes"][DAY.isoformat()]["failure"]
    assert fresh.fixed().value()["scopes"][DAY.isoformat()]["failure"] is None


@pytest.mark.parametrize("defect", ["backwards_clock", "duplicate_data"])
def test_ambiguous_price_wire_retains_evidence_without_replacing_confirmed_day(tmp_path, defect):
    store = MemoryR2Store()
    owner = PriceL1(store, tmp_path / "normal")
    owner.initialize()
    assert (
        acquire_price_native(
            owner, start=DAY, end=DAY, revision_overlap_days=0, client=Client(), clock=lambda: AT
        )["changed"]
        == 1
    )
    previous_scope = owner.fixed().value()["scopes"][DAY.isoformat()]
    maximum_stamp = AT + timedelta(seconds=3)
    native_price = {"Code": "13010", "Date": DAY.isoformat(), "C": 190}
    if defect == "backwards_clock":
        stamps = (maximum_stamp, AT + timedelta(seconds=2))
        raw_bodies = (body([], cursor="next"), body([native_price]))
    else:
        stamps = (maximum_stamp,)
        raw_bodies = (body([native_price])[:-1] + b', "data": []}',)
    session = Session(*raw_bodies)
    clock = iter(stamps)
    suspect = PriceL1(store, tmp_path / "suspect")
    report = acquire_price_native(
        suspect,
        start=DAY,
        end=DAY,
        revision_overlap_days=0,
        client=JQuantsHTTP("synthetic", session=session, clock=lambda: next(clock)),
        clock=lambda: AT + timedelta(seconds=1),
    )
    assert report["failed"] == 1
    assert report["changed"] == 0
    assert len(session.calls) == len(raw_bodies)
    fixed = suspect.fixed()
    head = fixed.value()
    scope = head["scopes"][DAY.isoformat()]
    assert scope["adopted"] == previous_scope["adopted"]
    assert scope["confirmed_at"] == previous_scope["confirmed_at"]
    assert scope["last_attempt_at"] == maximum_stamp.isoformat()
    pack = head["receipts"][scope["failure"]]["pack"]
    [stored] = json.loads(gzip.decompress(store.values[PREFIX + f"packs/{pack}.json.gz"].body))
    retained_attempt = PriceAttempt.from_value(stored)
    assert tuple(page.body for page in retained_attempt.pages) == raw_bodies
    assert tuple(page.received_at for page in retained_attempt.pages) == stamps
    projected = rebuild_price_days(tuple(fixed.requests(store, days=[DAY])), days=[DAY])[DAY]
    assert projected.request_id == previous_scope["adopted"]
    assert projected.incomplete_requests == 1
    assert projected.rows[0][5] == 100


@pytest.mark.parametrize(
    ("other_code", "time_suffix"), [("13010", ""), ("13011", ""), ("13010", "T00:00:00")]
)
def test_price_wrong_date_on_later_page_is_retained_but_never_adopted(
    tmp_path, other_code, time_suffix
):
    store = MemoryR2Store()
    owner = PriceL1(store, tmp_path / "first")
    owner.initialize()
    first = acquire_price_native(
        owner, start=DAY, end=DAY, revision_overlap_days=0, client=Client(), clock=lambda: AT
    )
    assert first["changed"] == 1
    normal = owner.fixed()
    good_id = normal.value()["scopes"][DAY.isoformat()]["adopted"]

    second_at = AT + timedelta(hours=1)
    request_day = DAY.strftime("%Y%m%d")
    source_day = DAY.isoformat()
    no_trade = dict.fromkeys(("O", "H", "L", "C", "Vo", "Va"))
    first_body = body([{"Code": "13010", "Date": source_day, **no_trade}], cursor="next")
    wrong_day = (DAY - timedelta(days=1)).isoformat() + time_suffix
    second_body = body([{"Code": other_code, "Date": wrong_day, "C": 777}])
    session = Session(first_body, second_body)
    client = JQuantsHTTP("synthetic", session=session, clock=lambda: second_at)
    next_owner = PriceL1(store, tmp_path / "wrong")
    report = acquire_price_native(
        next_owner,
        start=DAY,
        end=DAY,
        revision_overlap_days=0,
        client=client,
        clock=lambda: second_at,
    )
    assert [meta["params"] for _, meta in session.calls] == [
        {"date": request_day},
        {"date": request_day, "pagination_key": "next"},
    ]
    assert report["failed"] == 1
    assert report["changed"] == report["equal"] == report["halted"] == 0

    fixed = next_owner.fixed()
    head = fixed.value()
    scope = head["scopes"][source_day]
    assert scope["adopted"] == good_id
    assert scope["confirmed_at"] == normal.value()["scopes"][source_day]["confirmed_at"]
    failed_id = scope["failure"]
    assert failed_id
    assert DAY in fixed.plan(start=DAY, end=DAY + timedelta(days=8), revision_overlap_days=7)

    pack = head["receipts"][failed_id]["pack"]
    [saved] = json.loads(gzip.decompress(store.values[PREFIX + f"packs/{pack}.json.gz"].body))
    attempt = PriceAttempt.from_value(saved)
    assert attempt.request_id == failed_id
    assert next_owner.commit([attempt])["retried"] == [failed_id]
    assert next_owner.fixed().payload == fixed.payload
    assert [page.body for page in attempt.pages] == [first_body, second_body]
    assert all(page.received_at == second_at for page in attempt.pages)
    retained = tuple(fixed.requests(store, days=[DAY]))
    bad = next(item for item in retained if item.request_id == failed_id)
    assert bad.request is None
    assert bad.error is not None
    projected = rebuild_price_days(retained, days=[DAY])[DAY]
    assert projected.incomplete_requests == 1
    assert projected.request_id == good_id
    assert projected.rows[0][5] == 100
    assert next(normal.requests(store, days=[DAY])).request_id == good_id

    third_at = second_at + timedelta(hours=1)
    recovered = PriceL1(store, tmp_path / "recovered")
    corrected = Session(body([{"Code": "13010", "Date": source_day, "C": 105}]))
    report = acquire_price_native(
        recovered,
        start=DAY,
        end=DAY,
        revision_overlap_days=0,
        client=JQuantsHTTP("synthetic", session=corrected, clock=lambda: third_at),
        clock=lambda: third_at,
    )
    assert report["changed"] == 1
    assert recovered.fixed().value()["scopes"][source_day]["failure"] is None
    assert DAY not in recovered.fixed().plan(
        start=DAY, end=DAY + timedelta(days=8), revision_overlap_days=7
    )
    assert json.loads(gzip.decompress(store.values[PREFIX + f"packs/{pack}.json.gz"].body)) == [
        saved
    ]


def test_same_day_null_and_nonprimary_issue_do_not_fail_l1_scope(tmp_path):
    store = MemoryR2Store()
    owner = PriceL1(store, tmp_path)
    owner.initialize()
    data = [
        {
            "Code": "13010",
            "Date": DAY.isoformat(),
            **dict.fromkeys(("O", "H", "L", "C", "Vo", "Va")),
        },
        {"Code": "13011", "Date": DAY.isoformat(), "C": 100},
    ]
    client = JQuantsHTTP("synthetic", session=Session(body(data)), clock=lambda: AT)
    report = acquire_price_native(
        owner, start=DAY, end=DAY, revision_overlap_days=0, client=client, clock=lambda: AT
    )
    assert report["changed"] == 1
    assert report["failed"] == 0
    [retained] = owner.fixed().requests(store, days=[DAY])
    assert retained.request.records() == data
    projected = rebuild_price_days([retained], days=[DAY])[DAY]
    assert projected.status == "ok"
    assert projected.excluded_count == 1
    assert len(projected.rows) == 1
    assert projected.rows[0][2:8] == (None,) * 6


def native_market_dependencies(store, tmp_path, monkeypatch):
    from tests.helpers.margin_interest_native import calendar

    from baibai_jobs.acquisition import jquants_calendar_native, jquants_master_native

    calendar(store, tmp_path / "calendar", DAY, DAY)
    monkeypatch.setattr(jquants_calendar_native, "calendar_window", lambda *a: (DAY, DAY))
    report = {"failed": 0, "held": 0, "incomplete": 0}
    monkeypatch.setattr(jquants_calendar_native, "acquire_calendar_native", lambda *a, **kw: report)
    monkeypatch.setattr(
        jquants_master_native,
        "acquire_master_native",
        lambda *a, **kw: jquants_master_native.MasterNativeAcquisition(report),
    )


@pytest.mark.parametrize("provider_stops", [False, True])
def test_price_commits_before_an_independent_source_failure(tmp_path, monkeypatch, provider_stops):
    import baibai_engine.data_collection.providers.jquants.http as http
    import baibai_engine.storage.snapshots.objects as objects
    import baibai_jobs.integration.source_handoff as handoff
    from baibai_engine.data_collection.providers.jquants.contracts import JQuantsRateLimitError
    from baibai_jobs.acquisition import (
        jquants_calendar_native,
        jquants_margin_alerts_native,
        jquants_master_native,
    )

    class Store(MemoryR2Store):
        def close(self):
            pass

    store = Store()
    PriceL1(store, tmp_path / "init").initialize()
    native_market_dependencies(store, tmp_path, monkeypatch)
    monkeypatch.setattr(handoff, "FINANCIAL_HISTORY_DAYS", 0)

    def native_store(*, bucket, verify_put_with_head):
        assert verify_put_with_head is False
        return store

    monkeypatch.setattr(handoff, "Boto3R2Store", native_store)
    order = []
    calendar = jquants_calendar_native.acquire_calendar_native
    master = jquants_master_native.acquire_master_native

    class TracedClient(Client):
        def pages(self, source, params):
            order.append(source)
            if provider_stops:
                raise JQuantsRateLimitError("fixture quota exhausted")
            yield from super().pages(source, params)

    def acquire_calendar(*args, **kwargs):
        order.append("calendar")
        return calendar(*args, **kwargs)

    def acquire_master(*args, **kwargs):
        order.append("master")
        fixed = PriceL1(store, tmp_path / "before-master").fixed()
        assert next(fixed.requests(store, days=[DAY])).request.records()[0]["C"] == 100
        return master(*args, **kwargs)

    def fail_source(*args, **kwargs):
        order.append("margin_alerts")
        raise ValueError("independent source unavailable")

    monkeypatch.setattr(http, "JQuantsHTTP", lambda _: TracedClient())
    monkeypatch.setattr(jquants_calendar_native, "acquire_calendar_native", acquire_calendar)
    monkeypatch.setattr(jquants_master_native, "acquire_master_native", acquire_master)

    monkeypatch.setattr(jquants_margin_alerts_native, "acquire_margin_alerts_native", fail_source)
    monkeypatch.setattr(objects, "open_lake", lambda **_: pytest.fail("legacy lake was opened"))
    if provider_stops:
        assert handoff._acquire_market_l1(DAY, tmp_path / "acquire") is False
        assert order == ["calendar", "daily_bars"]
        fixed = PriceL1(store, tmp_path / "cold-reader").fixed()
        assert next(fixed.requests(store, days=[DAY])).error == "JQuantsRateLimitError"
        assert json.loads((tmp_path / "acquire" / "master-native-result.json").read_bytes()) == {
            "halted": 1,
            "status": "provider_halted",
        }
        return
    with pytest.raises(ValueError, match="independent source unavailable"):
        handoff._acquire_market_l1(DAY, tmp_path / "acquire")
    assert order == ["calendar", "daily_bars", "master", "margin_alerts"]
    fixed = PriceL1(store, tmp_path / "cold-reader").fixed()
    assert next(fixed.requests(store, days=[DAY])).request.records()[0]["C"] == 100
    assert (
        json.loads((tmp_path / "acquire" / "price-native-result.json").read_bytes())["changed"] == 1
    )


def test_final_rate_limit_halts_shared_quota_after_preserving_price_failure(tmp_path):
    from baibai_engine.data_collection.providers.jquants.contracts import JQuantsRateLimitError

    class LimitedClient(Client):
        def pages(self, source, params):
            raise JQuantsRateLimitError("quota exhausted")
            yield

    store = MemoryR2Store()
    owner = PriceL1(store, tmp_path)
    owner.initialize()
    report = acquire_price_native(
        owner, start=DAY, end=DAY, revision_overlap_days=0, client=LimitedClient(), clock=lambda: AT
    )
    assert report["failed"] == report["halted"] == 1
    assert next(owner.fixed().requests(store, days=[DAY])).error == "JQuantsRateLimitError"


def test_price_cli_acquisition_replay_and_fixed_head_rebuild(tmp_path, monkeypatch):
    import pyarrow.parquet as pq

    from baibai_jobs import cli
    from baibai_jobs.acquisition import jquants_price_native as acquisition
    from baibai_jobs.integration import price_native as integration

    class Store(MemoryR2Store):
        def close(self):
            pass

    store = Store()
    monkeypatch.setattr(acquisition, "Boto3R2Store", lambda **_: store)
    monkeypatch.setattr(integration, "Boto3R2Store", lambda **_: store)
    monkeypatch.setattr(acquisition, "JQuantsHTTP", lambda _: Client())
    work = str(tmp_path / "work")
    assert cli.main(["jquants-price-native", "initialize", "--directory", work]) == 0
    assert (
        cli.main(
            [
                "jquants-price-native",
                "acquire",
                "--directory",
                work,
                "--start",
                DAY.isoformat(),
                "--end",
                DAY.isoformat(),
            ]
        )
        == 0
    )
    assert cli.main(["jquants-price-native", "commit-work", "--directory", work]) == 0
    assert (
        cli.main(
            [
                "rebuild-price-native",
                "--work-directory",
                str(tmp_path / "read"),
                "--start",
                DAY.isoformat(),
                "--end",
                DAY.isoformat(),
                "--output",
                str(tmp_path / "output"),
            ]
        )
        == 0
    )
    assert pq.read_table(tmp_path / "output" / "daily_bars.parquet").to_pylist()[0]["close"] == 100
    assert (tmp_path / "output" / "head.json").read_bytes() == PriceL1(
        store, tmp_path / "cold"
    ).fixed().payload


@pytest.mark.parametrize("conflict", [False, True])
def test_native_storage_or_writer_failure_stops_before_other_sources(
    tmp_path, monkeypatch, conflict
):
    import baibai_engine.data_collection.providers.jquants.http as http
    import baibai_engine.storage.snapshots.objects as objects
    import baibai_jobs.acquisition.jquants_price_native as acquisition
    import baibai_jobs.integration.source_handoff as handoff
    from baibai_engine.storage.objects.r2 import LakeCASConflict, R2Error

    class Store(MemoryR2Store):
        def close(self):
            pass

    store = Store()
    native_market_dependencies(store, tmp_path, monkeypatch)
    monkeypatch.setattr(handoff, "Boto3R2Store", lambda **_: store)
    monkeypatch.setattr(http, "JQuantsHTTP", lambda _: Client())
    failure = LakeCASConflict if conflict else R2Error

    def failed(*args, **kwargs):
        raise failure("storage failed")

    monkeypatch.setattr(acquisition, "acquire_price_native", failed)
    from baibai_jobs.acquisition import jquants_master_native

    monkeypatch.setattr(
        jquants_master_native,
        "acquire_master_native",
        lambda *a, **kw: pytest.fail("another source started after global storage failure"),
    )
    monkeypatch.setattr(
        objects, "open_lake", lambda **_: pytest.fail("legacy started after global storage failure")
    )
    with pytest.raises(failure, match="storage failed"):
        handoff._acquire_market_l1(DAY, tmp_path / "work")
