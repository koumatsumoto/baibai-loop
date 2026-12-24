"""A missing day is not a rejected or incomplete already-adopted projection."""

import shutil
import sqlite3
import time
from contextlib import closing
from datetime import timedelta

import pytest
from tests.helpers import margin_alerts_native as alert_fixture
from tests.helpers import short_sale_reports_native as short_fixture
from tests.helpers.r2_store import MemoryR2Store

from baibai_engine.data_collection.providers.jquants.margin_alerts_native import (
    PREFIX as ALERTS_PREFIX,
)
from baibai_engine.data_collection.providers.jquants.margin_alerts_native import (
    MarginAlertsL1,
)
from baibai_engine.data_collection.providers.jquants.short_sale_reports_native import (
    PREFIX as SHORTS_PREFIX,
)
from baibai_engine.data_collection.providers.jquants.short_sale_reports_native import (
    ShortSaleReportsL1,
)
from baibai_engine.storage.snapshots.writer import sealed_sqlite_snapshot
from baibai_engine.storage.sqlite.source_cache.schema import open_connection
from baibai_jobs.integration import margin_alerts_native, short_sale_reports_native
from baibai_jobs.publication.l1_trading_activity_export import MARGIN_ALERTS, SHORT_SALE_REPORTS


def _rows(path, table):
    with closing(sqlite3.connect(path)) as connection:
        return connection.execute(f"SELECT * FROM {table} ORDER BY 1, 2, 3").fetchall()


@pytest.mark.parametrize(
    ("fixture", "owner_type", "projection", "activity", "prefix"),
    [
        (alert_fixture, MarginAlertsL1, margin_alerts_native, MARGIN_ALERTS, ALERTS_PREFIX),
        (
            short_fixture,
            ShortSaleReportsL1,
            short_sale_reports_native,
            SHORT_SALE_REPORTS,
            SHORTS_PREFIX,
        ),
    ],
    ids=["alerts", "shorts"],
)
@pytest.mark.parametrize(
    "problem",
    [
        "missing",
        "corrected",
        "rejected",
        "failed",
        "held",
        "other-input",
        "no-proof",
        "corrupt-cache",
        "new-failed",
        "new-held",
    ],
)
def test_late_day_cache_requires_prior_proof(
    tmp_path, fixture, owner_type, projection, activity, prefix, problem
):
    store = MemoryR2Store()
    owner = owner_type(store, tmp_path / "native")
    owner.initialize()
    market, mirror = tmp_path / "market.sqlite", tmp_path / "mirror"
    open_connection(market).close()
    end = fixture.DAY
    days = [end - timedelta(days=i) for i in range(20, 0, -1)]
    at = fixture.AT
    for i, day in enumerate(days):
        rows = [] if i == 1 else fixture.records(day)
        if problem == "rejected" and i == 2:
            rows = [{**rows[0], "Code": 1301}]
        owner.commit([fixture.attempt("original-" + day.isoformat(), day=day, rows=rows)])
    if problem == "failed":
        owner.commit(
            [fixture.attempt("failed", day=days[2], at=at + timedelta(hours=1), partial=True)]
        )
    if problem == "held":
        # A tied-clock different observation cannot displace the actual current day.
        owner.commit([fixture.attempt("held", day=days[2], at=at, rows=[])])
    before = projection.model_input(
        store,
        owner.fixed(),
        as_of=end,
        evaluated_at=at + timedelta(hours=1),
        market=market,
        mirror_root=mirror,
    )
    previous_summary = before.descriptor["summary"]
    assert previous_summary["coverage_status"] == "partial"
    assert previous_summary["unavailable_days"] == 1
    assert (previous_summary["partial_days"] > 0) == (problem in {"rejected", "failed", "held"})
    with sealed_sqlite_snapshot(sqlite_path=market, mirror_root=mirror) as snapshot:
        previous = activity.export(
            source_snapshot=snapshot,
            saved=before,
            mirror_root=mirror,
            producer_git_commit="a" * 40,
        ).manifest
    assert previous.coverage_status == "partial"

    baseline = tmp_path / "baseline.sqlite"
    shutil.copyfile(market, baseline)
    owner.commit([fixture.attempt("late", at=at + timedelta(hours=2))])
    if problem == "corrected":
        owner.commit(
            [fixture.attempt("corrected", day=days[3], at=at + timedelta(hours=2), rows=[])]
        )
    if problem == "new-failed":
        owner.commit(
            [fixture.attempt("new-failed", day=days[2], at=at + timedelta(hours=2), partial=True)]
        )
    if problem == "new-held":
        owner.commit([fixture.attempt("new-held", day=days[2], at=at, rows=[])])
    if problem == "corrupt-cache":
        with closing(sqlite3.connect(market)) as connection, connection:
            connection.execute(f"DELETE FROM {activity.dataset.sqlite_table}")
    fixed = owner.fixed()
    kwargs = dict(
        as_of=end, evaluated_at=at + timedelta(hours=3), mirror_root=mirror, previous=previous
    )
    store.get_keys.clear()
    started = time.perf_counter()
    old = projection.model_input(store, fixed, market=baseline, **kwargs)
    elapsed_old = time.perf_counter() - started
    cold_reads = sum(key.startswith(prefix + "packs/") for key in store.get_keys)

    store.get_keys.clear()
    started = time.perf_counter()
    warm = projection.model_input(
        store,
        fixed,
        market=market,
        previous_input=old
        if problem == "other-input"
        else None
        if problem == "no-proof"
        else before,
        **kwargs,
    )
    elapsed_new = time.perf_counter() - started
    warm_reads = sum(key.startswith(prefix + "packs/") for key in store.get_keys)
    assert warm == old
    assert _rows(market, activity.dataset.sqlite_table) == _rows(
        baseline, activity.dataset.sqlite_table
    )
    with closing(sqlite3.connect(market)) as a, closing(sqlite3.connect(baseline)) as b:
        # Source coverage is a semantic part of the existing output, not just row count.
        source = activity.dataset.coverage_source
        sql = "SELECT * FROM source_coverage WHERE source=? ORDER BY coverage_start,coverage_end"
        assert a.execute(sql, (source,)).fetchall() == b.execute(sql, (source,)).fetchall()

    if problem in {"missing", "corrected", "new-failed", "new-held"}:
        assert warm_reads == {"missing": 1, "corrected": 2, "new-failed": 3, "new-held": 2}[problem]
        assert cold_reads >= len(days)
        # Native Parquet object identity, exact encoded bytes and source lineage
        # are unchanged whichever preparation produced the execution copy.
        reports = []
        for source_path, saved in ((market, warm), (baseline, old)):
            with sealed_sqlite_snapshot(sqlite_path=source_path, mirror_root=mirror) as snapshot:
                manifest = activity.export(
                    source_snapshot=snapshot,
                    saved=saved,
                    mirror_root=mirror,
                    producer_git_commit="a" * 40,
                ).manifest
            reports.append((manifest.partitions, manifest.totals, manifest.coverage_status))
        assert reports[0] == reports[1]
    else:
        assert warm_reads == cold_reads
    print(
        f"{projection.__name__.rsplit('.', 1)[-1]} {problem}: raw pack GET {cold_reads}->{warm_reads}; "
        f"local elapsed {elapsed_old:.3f}s->{elapsed_new:.3f}s"
    )
