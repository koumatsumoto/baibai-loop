"""J-Quants writer contracts and retained legacy receipt readback."""

from __future__ import annotations

import hashlib
import sqlite3
from contextlib import closing
from datetime import UTC, date, datetime
from functools import partial

import pyarrow.parquet as pq
import pytest
import requests
from tests.helpers.jquants_receipts import (
    DAY,
    FIRST_AT,
    Session,
    acquire_request,
    body,
    read_complete_request,
    read_request_pages,
    receive,
    source_record,
)
from tests.helpers.lake_policy import narrow_release_policy
from tests.helpers.native_margin_sources import seed_projected_partition
from tests.helpers.price_native import project_price_records, read_price_marks
from tests.helpers.r2_store import MemoryR2Store

from baibai_engine.data_collection.providers.jquants.calendar_native import (
    CalendarAttempt,
    CalendarL1,
)
from baibai_engine.data_collection.providers.jquants.contracts import JQuantsPage
from baibai_engine.data_collection.providers.jquants.http import (
    JQuantsHTTP,
)
from baibai_engine.machine_analysis.observations.jquants_decode import JQuantsProviderError
from baibai_engine.machine_analysis.observations.jquants_writer import (
    store_jquants_all_issues_daily_margin,
    store_jquants_margin_alerts,
    store_jquants_short_sale_reports,
    store_jquants_weekly_margin,
)
from baibai_engine.machine_analysis.observations.prices.calendar_reader import read_market_calendar
from baibai_engine.machine_analysis.observations.prices.price_reader import (
    read_adjustment_factor_bars,
)
from baibai_engine.machine_analysis.observations.trading_activity.snapshot_contracts import (
    JQUANTS_MARGIN_ALERTS,
)
from baibai_engine.storage.snapshots.duck import lake_session
from baibai_engine.storage.snapshots.hydrate import hydrate_market_store
from baibai_engine.storage.snapshots.objects import LakeObjectCache, LocalMirrorSource
from baibai_engine.storage.snapshots.reader import resolve_release
from baibai_engine.storage.snapshots.release import create_release
from baibai_engine.storage.snapshots.writer import export_dataset_snapshot, sealed_sqlite_snapshot
from baibai_engine.storage.sqlite.source_cache.schema import open_connection
from baibai_jobs.integration.calendar_native import model_input as calendar_model_input
from baibai_jobs.publication.datasets import LAKE_DATASETS
from baibai_jobs.publication.policy import release_policy_for_profile

CORRECTION_AT = datetime(2026, 10, 17, 12, 45, tzinfo=UTC)
FIRST_CLOCK = FIRST_AT.isoformat(timespec="microseconds")
CORRECTION_CLOCK = CORRECTION_AT.isoformat(timespec="microseconds")


@pytest.fixture
def db_path(tmp_path):
    path = tmp_path / "market.sqlite"
    open_connection(path).close()
    return path


def coverage(db_path, source):
    with closing(sqlite3.connect(db_path)) as conn:
        return conn.execute(
            "SELECT coverage_key, coverage_start, coverage_end, fetched_at_utc, "
            "record_count, status, error FROM source_coverage WHERE source = ?",
            (source,),
        ).fetchall()


def retained_records(db_path, request_id):
    with closing(sqlite3.connect(db_path)) as connection:
        return read_complete_request(connection, request_id).records()


@pytest.mark.parametrize(
    ("source", "target", "table"),
    [
        ("master", DAY, "jquants_master_snapshots"),
        ("daily_bars", DAY, "jquants_daily_bars"),
        ("financial_summaries", DAY, "jquants_fin_summaries"),
        ("market_calendar", DAY, "jquants_market_calendar"),
        ("margin_interest", "2026-07-24", "jquants_weekly_margin"),
        ("margin_interest", "2026-10-02", "jquants_all_issues_daily_margin"),
        ("margin_alerts", DAY, "jquants_margin_alerts"),
        ("short_sale_reports", DAY, "jquants_short_sale_reports"),
    ],
    ids=(
        "master",
        "bars",
        "financial",
        "calendar",
        "weekly-margin",
        "daily-margin",
        "alerts",
        "short-sale",
    ),
)
def test_legacy_source_only_fixed_release_retains_raw_pages_without_projecting(
    tmp_path, monkeypatch, source, target, table
):
    narrow_release_policy(monkeypatch, datasets=("jquants.source_pages",))
    if source == "master":
        record = {
            "Date": target,
            "Code": "13010",
            "CoName": "Fixture",
            "MktNm": "Prime",
            "S33Nm": "情報・通信業",
            "ProdCat": "011",
        }
    elif source == "daily_bars":
        record = {"Code": "13010", "Date": target, "C": 111.0, "AdjFactor": 1.0}
    elif source == "market_calendar":
        record = {"Date": target, "HolDiv": "1"}
    else:
        record = source_record(source, target)
    query = (
        {"from": target, "to": target}
        if source == "market_calendar"
        else {"disc_date" if source == "short_sale_reports" else "date": target}
    )
    original = tmp_path / "source.sqlite"
    received = Session(body([record]))
    with closing(open_connection(original)) as conn, conn:
        request_id = acquire_request(
            conn,
            JQuantsHTTP("synthetic-test-key", session=received, clock=lambda: FIRST_AT),
            source,
            query,
        )
    assert len(received.calls) == 1
    with closing(sqlite3.connect(original)) as conn:
        expected_request = read_complete_request(conn, request_id)
        if source == "master":
            assert (
                conn.execute("SELECT name FROM sqlite_schema WHERE name=?", (table,)).fetchone()
                is None
            )
        else:
            assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone() == (0,)

    mirror = tmp_path / "mirror"
    with sealed_sqlite_snapshot(sqlite_path=original, mirror_root=mirror) as snapshot:
        exported = export_dataset_snapshot(
            dataset=LAKE_DATASETS["jquants.source_pages"],
            mirror_root=mirror,
            producer_git_commit="a" * 40,
            source_snapshot=snapshot,
            build_id=f"replay-{source}-{target}",
        )
    assert exported.manifest.layer == "l1_source"
    manifest_path, release_manifest = create_release(
        dataset_manifest_paths=[exported.manifest_path],
        mirror_root=mirror,
        release_id=f"source-only-{source}-{target}",
        catalog=LAKE_DATASETS,
        policy=release_policy_for_profile("production"),
    )
    assert set(release_manifest.datasets) == {"jquants.source_pages"}
    source_mirror = LocalMirrorSource(mirror)
    fixed = resolve_release(
        source_mirror,
        release_id=release_manifest.release_id,
        manifest_sha256=hashlib.sha256(manifest_path.read_bytes()).hexdigest(),
    )
    rebuilt = tmp_path / "rebuilt.sqlite"
    open_connection(rebuilt).close()

    def no_http(*_args, **_kwargs):
        pytest.fail("raw-only hydrate/replay attempted HTTP")

    monkeypatch.setattr(requests.Session, "get", no_http)
    monkeypatch.setattr(Session, "get", no_http)
    with lake_session() as session:
        report = hydrate_market_store(
            session,
            release=fixed,
            cache=LakeObjectCache(root=mirror, source=source_mirror),
            store=rebuilt,
            dataset_names=("jquants.source_pages",),
            catalog=LAKE_DATASETS,
        )
    assert report.rows == {"jquants.source_pages": 1}
    with closing(sqlite3.connect(rebuilt)) as conn:
        if source == "master":
            assert (
                conn.execute("SELECT name FROM sqlite_schema WHERE name=?", (table,)).fetchone()
                is None
            )
        else:
            assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone() == (0,)
        assert conn.execute(
            "SELECT COUNT(*) FROM source_coverage WHERE source = ?", (table,)
        ).fetchone() == (0,)
        assert [page.body for page in read_request_pages(conn, request_id)] == [body([record])]
        assert read_complete_request(conn, request_id) == expected_request


@pytest.mark.parametrize(
    ("source", "writer", "scope", "target", "outside", "table", "date_column", "coverage_source"),
    [
        (
            "short_sale_reports",
            store_jquants_short_sale_reports,
            ("requested_start", "requested_end"),
            DAY,
            "2026-10-09",
            "jquants_short_sale_reports",
            "disclosed_at",
            "jquants_short_sale_reports",
        ),
        (
            "margin_interest",
            store_jquants_weekly_margin,
            ("week_end",),
            "2026-07-24",
            "2026-07-17",
            "jquants_weekly_margin",
            "week_end",
            "jquants_weekly_margin",
        ),
        (
            "margin_interest",
            store_jquants_all_issues_daily_margin,
            ("balance_date",),
            "2026-10-02",
            "2026-09-25",
            "jquants_all_issues_daily_margin",
            "balance_date",
            "jquants_all_issues_daily_margin",
        ),
        (
            "margin_alerts",
            store_jquants_margin_alerts,
            ("requested_start", "requested_end"),
            DAY,
            "2026-10-09",
            "jquants_margin_alerts",
            "publication_date",
            "jquants_margin_alerts",
        ),
    ],
    ids=("short-sale", "weekly-margin", "daily-margin", "margin-alert"),
)
def test_complete_empty_receipt_projects_identically_with_or_without_old_rows(
    tmp_path, source, writer, scope, target, outside, table, date_column, coverage_source
):
    target_coverage = []
    for had_rows in (False, True):
        db = tmp_path / ("populated.sqlite" if had_rows else "fresh.sqlite")

        def scope_for(day):
            return dict.fromkeys(scope, date.fromisoformat(day))

        with closing(open_connection(db)) as conn:
            if had_rows:
                with conn:
                    for day in (outside, target):
                        assert (
                            writer(
                                conn,
                                [source_record(source, day)],
                                fetched_at_utc=FIRST_CLOCK,
                                **scope_for(day),
                            )
                            == 1
                        )
            # A projection can succeed before another source fails. Only its caller
            # may commit this replacement and its acquisition coverage.
            before = coverage(db, coverage_source)
            writer(conn, [], fetched_at_utc=CORRECTION_CLOCK, **scope_for(target))
            conn.rollback()
            assert coverage(db, coverage_source) == before
            with closing(sqlite3.connect(db)) as reader:
                assert reader.execute(
                    f"SELECT COUNT(*) FROM {table} WHERE {date_column}=?", (target,)
                ).fetchone() == (int(had_rows),)
            with conn:
                assert writer(conn, [], fetched_at_utc=CORRECTION_CLOCK, **scope_for(target)) == 0

        with closing(sqlite3.connect(db)) as conn:
            assert conn.execute(
                f"SELECT COUNT(*) FROM {table} WHERE {date_column} = ?", (target,)
            ).fetchone() == (0,)
            if had_rows:
                assert conn.execute(
                    f"SELECT COUNT(*) FROM {table} WHERE {date_column} = ?", (outside,)
                ).fetchone() == (1,)
        selected = [
            row for row in coverage(db, coverage_source) if row[1] == target and row[2] == target
        ]
        assert len(selected) == 1
        assert selected[0][3:] == (CORRECTION_CLOCK, 0, "ok", None)
        target_coverage.append(selected[0])
    assert target_coverage[0] == target_coverage[1]


@pytest.mark.parametrize(
    ("field", "bad"),
    [
        ("PubDate", "20261016"),
        ("PubDate", "2026-W42-5"),
        ("PubDate", "2026-10-16junk"),
        ("AppDate", "2026-02-30"),
        ("AppDate", False),
    ],
)
def test_invalid_margin_dates_do_not_certify_phantom_rows(db_path, field, bad):
    day = date.fromisoformat(DAY)
    original = source_record("margin_alerts", DAY)
    mixed = [
        {**original, "Code": "72030", field: bad},
        {**original, "PubDate": DAY + "T00:00:00"},
    ]
    count = seed_projected_partition(
        store_jquants_margin_alerts, db_path, mixed, requested_start=day, requested_end=day
    )
    assert count == 1
    with closing(sqlite3.connect(db_path)) as connection:
        assert connection.execute(
            "SELECT publication_date,ticker,applied_date FROM jquants_margin_alerts"
        ).fetchall() == [(DAY, "1301", DAY)]
    [receipt] = coverage(db_path, "jquants_margin_alerts")
    assert receipt[4:6] == (1, "partial")


@pytest.mark.parametrize(
    ("source", "writer", "day", "scope", "malformed", "table"),
    [
        (
            "margin_interest",
            store_jquants_weekly_margin,
            "2026-07-24",
            ("week_end",),
            {"Date": "2026-07-24garbage"},
            "jquants_weekly_margin",
        ),
        (
            "margin_interest",
            store_jquants_all_issues_daily_margin,
            "2026-10-02",
            ("balance_date",),
            {"Date": "2026-10-02garbage"},
            "jquants_all_issues_daily_margin",
        ),
        (
            "short_sale_reports",
            store_jquants_short_sale_reports,
            DAY,
            ("requested_start", "requested_end"),
            {"CalcDate": False},
            "jquants_short_sale_reports",
        ),
    ],
)
def test_credit_and_report_counts_follow_normalized_rows_without_recounting(
    db_path, source, writer, day, scope, malformed, table
):
    valid = source_record(source, day)
    rejected = {**valid, **malformed}
    # Credit rows collapse by ticker; two identical disclosures have separate ordinals.
    kept = 2 if source == "short_sale_reports" else 1
    with closing(sqlite3.connect(db_path)) as connection, connection:
        for records, expected in (([valid, valid, rejected], kept), ([rejected], 0)):
            statements = []
            connection.set_trace_callback(statements.append)
            count = writer(connection, records, **dict.fromkeys(scope, date.fromisoformat(day)))
            connection.set_trace_callback(None)
            assert not any("COUNT(" in sql.upper() for sql in statements)
            stored = connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            assert count == expected == stored
            assert connection.execute(
                "SELECT record_count,status FROM source_coverage"
            ).fetchall() == [(expected, "partial")]


def test_offline_readers_report_missing_input_without_store_or_http(tmp_path, monkeypatch):
    database = tmp_path / "absent.sqlite"
    day = date.fromisoformat(DAY)

    def unexpected_http(*args, **kwargs):
        pytest.fail("offline reader attempted HTTP")

    monkeypatch.setattr(requests.Session, "get", unexpected_http)
    for read in (
        lambda: read_adjustment_factor_bars(database, day, day),
        lambda: read_market_calendar(database, day, day),
    ):
        assert read() is None
    assert not database.exists()


def test_offline_readers_use_projected_rows_without_writing(db_path, monkeypatch):
    day = date.fromisoformat(DAY)
    project_price_records(
        db_path,
        [
            {"Code": "13010", "Date": DAY, "C": 100.0, "AdjFactor": 1.0},
            {
                **dict.fromkeys(("O", "H", "L", "C", "Vo", "Va")),
                "Code": "130A0",
                "Date": DAY,
                "AdjFactor": 0.5,
                "ExRT": "1",
            },
        ],
    )
    financial_records = [source_record("financial_summaries", DAY)]
    financial_receipt = receive(
        db_path, "financial_summaries", {"date": DAY}, body(financial_records), FIRST_AT
    )
    store = MemoryR2Store()
    calendar_source = CalendarL1(store, db_path.parent / "native")
    calendar_source.initialize()
    calendar_source.commit(
        [
            CalendarAttempt(
                "calendar",
                day,
                day,
                None,
                (
                    JQuantsPage(
                        "market_calendar",
                        {"from": DAY, "to": DAY},
                        FIRST_AT,
                        body([{"Date": DAY, "HolDiv": "3"}]),
                    ),
                ),
            )
        ]
    )
    calendar_model_input(
        store, calendar_source.fixed(), as_of=day, evaluated_at=FIRST_AT, market=db_path
    )
    assert retained_records(db_path, financial_receipt) == financial_records
    original_db = db_path.read_bytes()

    def unexpected_http(*args, **kwargs):
        pytest.fail("offline reader attempted HTTP")

    monkeypatch.setattr(requests.Session, "get", unexpected_http)
    bars = read_price_marks(db_path, {day: {"1301", "130A"}})
    assert bars is not None
    assert [(bar.ticker, bar.close) for bar in bars] == [("1301", 100.0)]
    events = read_adjustment_factor_bars(db_path, day, day)
    assert events is not None
    assert [(event.ticker, event.adjustment_factor, event.ex_right_type) for event in events] == [
        ("130A", 0.5, "1")
    ]
    calendar = read_market_calendar(db_path, day, day)
    assert calendar is not None
    assert calendar[0].is_business_day is False
    assert db_path.read_bytes() == original_db


def _margin_alert_records_2018() -> list[dict[str, object]]:
    """Two real-shaped balances published for code 13090 on the same day."""
    reason = {
        "DailyPublication": "0",
        "Monitoring": "0",
        "PrecautionByJSF": "1",
        "Restricted": "0",
        "RestrictedByJSF": "0",
        "UnclearOrSecOnAlert": "0",
    }
    later = {
        "AppDate": "2018-08-09",
        "Code": "13090",
        "LongNegOut": 1627.0,
        "LongNegOutChg": 2.0,
        "LongOut": 3130.0,
        "LongOutChg": 3.0,
        "LongOutRatio": "*",
        "LongStdOut": 1503.0,
        "LongStdOutChg": 1.0,
        "PubDate": "2018-08-10",
        "PubReason": reason,
        "SLRatio": 34.7,
        "ShrtNegOut": 0.0,
        "ShrtNegOutChg": 0.0,
        "ShrtOut": 1086.0,
        "ShrtOutChg": -37.0,
        "ShrtOutRatio": "*",
        "ShrtStdOut": 1086.0,
        "ShrtStdOutChg": -37.0,
        "TSEMrgnRegCls": "001",
    }
    earlier = {
        **later,
        "AppDate": "2018-08-08",
        "LongNegOut": 1625.0,
        "LongNegOutChg": 5.0,
        "LongOut": 3127.0,
        "LongOutChg": -48.0,
        "LongStdOut": 1502.0,
        "LongStdOutChg": -53.0,
        "SLRatio": 35.9,
        "ShrtOut": 1123.0,
        "ShrtOutChg": -21.0,
        "ShrtStdOut": 1123.0,
        "ShrtStdOutChg": -21.0,
    }
    return [later, earlier]


def test_margin_alert_offline_replay_keeps_distinct_application_dates(db_path, monkeypatch):
    write = partial(
        seed_projected_partition,
        store_jquants_margin_alerts,
        db_path,
        requested_start=date(2018, 8, 10),
        requested_end=date(2018, 8, 10),
    )
    records = _margin_alert_records_2018()
    raw = body([*records, records[0]])
    request_id = receive(db_path, "margin_alerts", {"date": "2018-08-10"}, raw, FIRST_AT)
    with closing(sqlite3.connect(db_path)) as conn:
        request = read_complete_request(conn, request_id)
        assert [page.body for page in request.pages] == [raw]
        assert request.records() == [*records, records[0]]
        assert request.records()[0]["PubReason"] == records[0]["PubReason"]
        assert request.records()[0]["LongOutRatio"] == "*"

    def no_http(*_args, **_kwargs):
        pytest.fail("offline replay attempted HTTP")

    monkeypatch.setattr(requests.Session, "get", no_http)
    assert write(retained_records(db_path, request_id), fetched_at_utc=FIRST_CLOCK) == 2
    assert write(retained_records(db_path, request_id), fetched_at_utc=FIRST_CLOCK) == 2
    with closing(sqlite3.connect(db_path)) as conn:
        rows = conn.execute(
            "SELECT ticker, applied_date, short_outstanding, publication_reason, "
            "short_ratio, long_ratio FROM jquants_margin_alerts ORDER BY applied_date"
        ).fetchall()
    reason = str(records[0]["PubReason"])
    assert rows == [
        ("1309", "2018-08-08", 1123.0, reason, None, None),
        ("1309", "2018-08-09", 1086.0, reason, None, None),
    ]


def test_margin_alert_later_publication_retains_correction_to_old_application(db_path):
    later, earlier = _margin_alert_records_2018()
    first_id = receive(
        db_path, "margin_alerts", {"date": "2018-08-10"}, body([later, earlier]), FIRST_AT
    )
    assert (
        seed_projected_partition(
            store_jquants_margin_alerts,
            db_path,
            retained_records(db_path, first_id),
            requested_start=date(2018, 8, 10),
            requested_end=date(2018, 8, 10),
            fetched_at_utc=FIRST_CLOCK,
        )
        == 2
    )
    correction = {**earlier, "PubDate": "2018-08-11", "LongOut": 3131.0}
    correction_id = receive(
        db_path, "margin_alerts", {"date": "2018-08-11"}, body([correction]), CORRECTION_AT
    )
    assert (
        seed_projected_partition(
            store_jquants_margin_alerts,
            db_path,
            retained_records(db_path, correction_id),
            requested_start=date(2018, 8, 11),
            requested_end=date(2018, 8, 11),
            fetched_at_utc=CORRECTION_CLOCK,
        )
        == 3
    )
    with closing(sqlite3.connect(db_path)) as conn:
        rows = conn.execute(
            "SELECT publication_date, applied_date, long_outstanding FROM jquants_margin_alerts "
            "ORDER BY publication_date, applied_date"
        ).fetchall()
    assert rows == [
        ("2018-08-10", "2018-08-08", 3127.0),
        ("2018-08-10", "2018-08-09", 3130.0),
        ("2018-08-11", "2018-08-08", 3131.0),
    ]


def test_margin_alert_same_three_column_identity_conflict_preserves_stored_rows(db_path):
    write = partial(
        seed_projected_partition,
        store_jquants_margin_alerts,
        db_path,
        requested_start=date(2018, 8, 10),
        requested_end=date(2018, 8, 10),
    )
    later, earlier = _margin_alert_records_2018()
    first_id = receive(
        db_path, "margin_alerts", {"date": "2018-08-10"}, body([later, earlier]), FIRST_AT
    )
    assert write(retained_records(db_path, first_id), fetched_at_utc=FIRST_CLOCK) == 2
    with closing(sqlite3.connect(db_path)) as conn:
        before_rows = conn.execute(
            "SELECT * FROM jquants_margin_alerts ORDER BY applied_date"
        ).fetchall()
        before_coverage = coverage(db_path, "jquants_margin_alerts")
    conflicting = {**earlier, "LongOut": 9999.0}
    conflict_id = receive(
        db_path,
        "margin_alerts",
        {"date": "2018-08-10"},
        body([later, earlier, conflicting]),
        CORRECTION_AT,
    )
    with pytest.raises(JQuantsProviderError, match="conflicting margin alerts observation"):
        write(
            retained_records(db_path, conflict_id),
            fetched_at_utc=CORRECTION_CLOCK,
        )
    with closing(sqlite3.connect(db_path)) as conn:
        assert (
            conn.execute("SELECT * FROM jquants_margin_alerts ORDER BY applied_date").fetchall()
            == before_rows
        )
        assert [page.body for page in read_request_pages(conn, conflict_id)] == [
            body([later, earlier, conflicting])
        ]
    assert coverage(db_path, "jquants_margin_alerts") == before_coverage


def test_margin_alert_lake_round_trip_preserves_three_column_identity(
    db_path, tmp_path, monkeypatch
):
    narrow_release_policy(monkeypatch, datasets=("jquants.margin_alerts",))
    records = _margin_alert_records_2018()
    request_id = receive(db_path, "margin_alerts", {"date": "2018-08-10"}, body(records), FIRST_AT)
    assert (
        seed_projected_partition(
            store_jquants_margin_alerts,
            db_path,
            retained_records(db_path, request_id),
            requested_start=date(2018, 8, 10),
            requested_end=date(2018, 8, 10),
            fetched_at_utc=FIRST_CLOCK,
        )
        == 2
    )
    mirror = tmp_path / "mirror"
    with sealed_sqlite_snapshot(sqlite_path=db_path, mirror_root=mirror) as snapshot:
        exported = export_dataset_snapshot(
            dataset=LAKE_DATASETS["jquants.margin_alerts"],
            mirror_root=mirror,
            producer_git_commit="a" * 40,
            source_snapshot=snapshot,
            build_id="margin-alert-three-column-identity",
        )
    assert JQUANTS_MARGIN_ALERTS.primary_key == ("publication_date", "ticker", "applied_date")
    assert exported.manifest.contract_version == 2
    assert JQUANTS_MARGIN_ALERTS.columns[2].nullable is False
    object_key = exported.manifest.partitions[0].objects[0].key
    assert "contract=v2" in object_key
    arrow_schema = pq.read_schema(mirror / object_key)
    assert arrow_schema.field("applied_date").nullable is False
    assert arrow_schema.metadata is not None
    assert arrow_schema.metadata[b"baibai.primary_key"] == b"publication_date,ticker,applied_date"
    manifest_path, manifest = create_release(
        dataset_manifest_paths=[exported.manifest_path],
        mirror_root=mirror,
        release_id="margin-alert-three-column-identity",
        catalog=LAKE_DATASETS,
        policy=release_policy_for_profile("production"),
    )
    source = LocalMirrorSource(mirror)
    release = resolve_release(
        source,
        release_id=manifest.release_id,
        manifest_sha256=hashlib.sha256(manifest_path.read_bytes()).hexdigest(),
    )
    rebuilt = tmp_path / "rebuilt.sqlite"
    open_connection(rebuilt).close()
    with lake_session() as session:
        report = hydrate_market_store(
            session,
            release=release,
            cache=LakeObjectCache(root=mirror, source=source),
            store=rebuilt,
            dataset_names=("jquants.margin_alerts",),
            catalog=LAKE_DATASETS,
        )
    assert report.rows == {"jquants.margin_alerts": 2}
    with (
        closing(sqlite3.connect(db_path)) as original,
        closing(sqlite3.connect(rebuilt)) as hydrated,
    ):
        assert (
            hydrated.execute("SELECT * FROM jquants_margin_alerts ORDER BY applied_date").fetchall()
            == original.execute(
                "SELECT * FROM jquants_margin_alerts ORDER BY applied_date"
            ).fetchall()
        )
        assert [
            (row[3], row[5])
            for row in hydrated.execute("PRAGMA table_info(jquants_margin_alerts)").fetchall()
        ][:3] == [(1, 1), (1, 2), (1, 3)]
