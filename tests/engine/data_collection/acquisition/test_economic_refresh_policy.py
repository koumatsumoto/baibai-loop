import sqlite3
from contextlib import closing
from datetime import UTC, date, datetime, timedelta

import pytest

from baibai_engine.data_collection.acquisition.policy import (
    explicit_recovery_ranges,
    recent_start,
    recovery_ranges,
    retains_all_returned_periods,
    source_policy,
)
from baibai_engine.data_collection.acquisition.refresh import (
    SourceRefreshFailure,
    SourceRefreshSuccess,
    refresh_sources,
)
from baibai_engine.data_collection.catalog import load_sources
from baibai_engine.data_collection.receipts.native_sources.store import (
    initialize_database,
    record_source_run,
)

END = date(2026, 10, 23)


def attempt(conn, start, end, status="ok", *, source_id="estat-cpi"):
    record_source_run(
        conn,
        source_id=source_id,
        start=start,
        end=end,
        started_at=datetime(2026, 10, 23, tzinfo=UTC),
        status=status,
        record_count=0,
    )


def test_windows_preserve_revision_and_publication_lag_without_expanding_daily_options():
    catalog = load_sources()
    for source_id in ("fred-payems", "fred-a191rl1q225sbea", "boj-tankan-lmfg"):
        policy = source_policy(catalog[source_id])
        assert policy.lookback_days == 370
        assert END - timedelta(days=policy.lookback_days) < date(2026, 7, 1)
    assert source_policy(catalog["jquants-options-n225"]).lookback_days == 14
    assert source_policy(catalog["jquants-trades-spec"]).lookback_days == 60
    assert recent_start(catalog["fred-payems"], END) == END - timedelta(days=370)
    assert recent_start(catalog["matsui-margin"], END) == END
    assert {
        source_policy(s).acquisition_group
        for s in catalog.values()
        if s.provider.startswith("jquants_")
    } == {"jquants"}


def test_provider_owned_capability_matches_catalog_recovery_policy():
    # These providers retain their returned scope without calendar-gap retries.
    full_returned = {
        "fred_csv",
        "cao_consumer_confidence",
        "cic_installment",
        "tsr_bankruptcies",
        "mhlw_dispensing_medias",
        "mhlw_labor_economy",
        "mlit_existing_housing",
        "mlit_prime_orders",
        "zenshinhoren_credit_guarantee",
        "meti_commerce_channels",
        "meti_ita_food_demand",
        "meti_plastic_film",
        "world_macro",
        "oecd_bop",
        "world_policy_official",
        "world_jp_customs_trade",
        "world_us_tic_monthly",
        "world_nbs_cn_property",
        "world_bis_cn_property_prices",
        "world_wdi_asean_annual",
        "world_oecd_employment_rate",
        "world_oecd_fixed_capital_formation",
    }
    for source in load_sources().values():
        prior = source.provider in full_returned or (
            source.provider == "boj_timeseries" and source.frequency == "quarterly"
        )
        assert retains_all_returned_periods(source) is prior, source.source_id


def test_recovery_does_not_hide_a_failed_old_range_behind_a_narrow_new_success(tmp_path):
    source = load_sources()["estat-cpi"]
    with closing(initialize_database(tmp_path / "source.sqlite")) as conn, conn:
        attempt(conn, date(2024, 1, 1), date(2024, 2, 1), "failed")
        attempt(conn, date(2026, 9, 1), END)
        assert recovery_ranges(conn, source, END)[0][0] == date(2024, 1, 1)


def test_recovery_uses_contiguous_success_ranges_and_finds_internal_gaps(tmp_path):
    source = load_sources()["estat-cpi"]
    with closing(initialize_database(tmp_path / "source.sqlite")) as conn, conn:
        attempt(conn, date(2024, 1, 1), date(2024, 2, 1))
        attempt(conn, date(2024, 3, 1), END)
        assert recovery_ranges(conn, source, END) == ((date(2024, 2, 2), date(2024, 2, 29)),)
        attempt(conn, date(2024, 1, 15), date(2024, 3, 3))
        assert recent_start(source, END) == END - timedelta(days=370)
        assert recovery_ranges(conn, source, END) == ()


def test_recovery_reads_partial_days_only_inside_gaps_between_successes(tmp_path):
    from unittest.mock import call, patch

    import baibai_engine.data_collection.acquisition.policy as policy

    source = load_sources()["multpl-sp500-pe"]
    sid = source.source_id
    first = date(1871, 1, 1)
    last = recent_start(source, END) - timedelta(days=1)
    weekend = date(2024, 2, 3)
    with (
        closing(initialize_database(tmp_path / "source.sqlite")) as conn,
        conn,
        patch.object(policy, "stored_days", wraps=policy.stored_days) as reads,
    ):
        attempt(conn, first, date(2024, 2, 2), source_id=sid)
        attempt(conn, date(2024, 2, 5), last - timedelta(days=1), source_id=sid)
        assert recovery_ranges(conn, source, END) == ((weekend, date(2024, 2, 4)), (last, last))
        assert reads.call_args_list == [
            call(conn, weekend, date(2024, 2, 4), source_id=sid),
            call(conn, last, last, source_id=sid),
        ]
        reads.reset_mock()
        attempt(conn, weekend, END, source_id=sid)
        assert recovery_ranges(conn, source, END) == ()
        reads.assert_not_called()


def test_first_recent_refresh_is_distinct_from_explicit_history_rebuild(tmp_path, monkeypatch):
    import baibai_engine.data_collection.acquisition.refresh as acquisition

    starts = []

    def fetch(source, *, start, **kwargs):
        starts.append(start)
        return {END: [{"native": "value"}]}

    monkeypatch.setattr(acquisition, "fetch_native_records", fetch)
    path = tmp_path / "source.sqlite"
    result = refresh_sources(["fred-payems"], db_path=path, start=None, end=END, recent=True)
    assert isinstance(result[0], SourceRefreshSuccess)
    assert starts == [END - timedelta(days=370)]
    refresh_sources(["fred-payems"], db_path=path, start=None, end=END)
    assert starts[-1] == date(1900, 1, 1)


@pytest.mark.parametrize("recent", [True, False])
def test_current_page_cannot_claim_a_historical_recovery(tmp_path, monkeypatch, recent):
    import baibai_engine.data_collection.acquisition.refresh as acquisition

    monkeypatch.setattr(
        acquisition,
        "fetch_source_documents",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("historical page fetched")),
    )
    outcomes = refresh_sources(
        ["matsui-margin"],
        db_path=tmp_path / "source.sqlite",
        start=None,
        end=date(2000, 1, 1),
        recent=recent,
    )
    assert isinstance(outcomes[0], SourceRefreshFailure)
    assert "current-only" in outcomes[0].message


def test_delayed_live_refresh_moves_only_current_pages_to_the_actual_jst_day(tmp_path, monkeypatch):
    import baibai_engine.data_collection.acquisition.refresh as acquisition

    now = datetime(2026, 11, 1, 15, 1, tzinfo=UTC)
    actual_day = date(2026, 11, 2)
    cycle_day = date(2026, 11, 1)
    calls = {}

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz or UTC)

    def fetch_documents(source, *, start, end, **kwargs):
        calls[source.source_id] = (start, end)
        return ()

    def fetch_records(source, *, start, end, **kwargs):
        calls[source.source_id] = (start, end)
        return {}

    monkeypatch.setattr(acquisition, "datetime", Clock)
    monkeypatch.setattr(acquisition, "fetch_source_documents", fetch_documents)
    monkeypatch.setattr(acquisition, "fetch_native_records", fetch_records)
    database = tmp_path / "source.sqlite"
    outcomes = refresh_sources(
        ["matsui-margin", "fed-h15"],
        db_path=database,
        start=None,
        end=cycle_day,
        recent=True,
        current_only_now=True,
    )
    assert all(isinstance(item, SourceRefreshSuccess) for item in outcomes)
    assert calls["matsui-margin"] == (actual_day, actual_day)
    assert calls["fed-h15"][1] == cycle_day
    assert outcomes[0].start == outcomes[0].end == actual_day
    assert outcomes[1].end == cycle_day
    with closing(initialize_database(database)) as conn:
        rows = conn.execute(
            "SELECT range_start, range_end FROM economic_source_runs WHERE source_id = ?",
            ("matsui-margin",),
        ).fetchall()
    assert [tuple(row) for row in rows] == [(actual_day.isoformat(), actual_day.isoformat())]


def test_failed_all_history_attempt_does_not_reopen_itself_during_recent_refresh(tmp_path):
    from baibai_engine.data_collection.receipts.native_sources.records import store_snapshot

    source = load_sources()["fred-payems"]
    with closing(initialize_database(tmp_path / "source.sqlite")) as conn, conn:
        attempt(conn, date(1900, 1, 1), END, "failed", source_id=source.source_id)
        store_snapshot(
            conn,
            source_id=source.source_id,
            observed_at=date(1900, 1, 1),
            fetched_at=datetime(2026, 10, 23, tzinfo=UTC),
            records=[],
        )
        assert recent_start(source, END) == END - timedelta(days=370)
        assert recovery_ranges(conn, source, END) == ()
        assert conn.execute("SELECT status FROM economic_source_runs").fetchone()[0] == "failed"
        # FRED's next request is always complete; calendar backfill gaps do not
        # imply a separate recoverable historical request for this provider.
        assert explicit_recovery_ranges(conn, source, END) == ()


@pytest.mark.parametrize(
    "source_id", ["mhlw-labor-economy", "meti-plastic-film-production", "mhlw-dispensing-medias"]
)
def test_current_rolling_publication_has_no_calendar_gap_recovery(tmp_path, source_id):
    source = load_sources()[source_id]
    with closing(initialize_database(tmp_path / "source.sqlite")) as conn, conn:
        attempt(conn, date(2025, 8, 1), date(2025, 9, 30), source_id=source.source_id)
        attempt(conn, date(2025, 8, 1), END, "failed", source_id=source.source_id)
        assert recovery_ranges(conn, source, END) == ()
        assert explicit_recovery_ranges(conn, source, END) == ()


def test_partially_received_native_days_are_not_reacquired_as_missing_history(tmp_path):
    from baibai_engine.data_collection.receipts.native_sources.records import store_snapshot

    source = load_sources()["estat-cpi"]
    with closing(initialize_database(tmp_path / "source.sqlite")) as conn, conn:
        attempt(conn, date(2024, 1, 1), date(2024, 1, 31))
        attempt(conn, date(2024, 3, 1), END)
        store_snapshot(
            conn,
            source_id=source.source_id,
            observed_at=date(2024, 2, 1),
            fetched_at=datetime(2026, 10, 23, tzinfo=UTC),
            records=[],
        )
        assert recovery_ranges(conn, source, END) == ((date(2024, 2, 2), date(2024, 2, 29)),)


def test_pmi_partial_pdf_months_cover_history_even_when_the_range_failed(tmp_path):
    from baibai_engine.data_collection.receipts.native_sources.documents import (
        SourceDocument,
        store_document,
    )

    source = load_sources()["spglobal-jp-pmi-mfg"]
    with closing(initialize_database(tmp_path / "source.sqlite")) as conn, conn:
        record_source_run(
            conn,
            source_id=source.source_id,
            start=date(2025, 1, 1),
            end=date(2025, 10, 1),
            started_at=datetime(2025, 10, 1, tzinfo=UTC),
            status="failed",
            record_count=9,
        )
        for month in range(1, 10):
            day = date(2025, month, 1)
            store_document(
                conn,
                SourceDocument(
                    source_id=source.source_id,
                    request_key=day.isoformat(),
                    source_url="https://example.com/release.pdf",
                    content_type="application/pdf",
                    fetched_at=datetime(2025, 10, 1, tzinfo=UTC),
                    payload=b"%PDF original",
                    metadata={"observed_at": day.isoformat()},
                ),
            )
        assert recovery_ranges(conn, source, END) == ((date(2025, 10, 1), date(2025, 10, 17)),)


@pytest.mark.parametrize("explicit", [False, True])
def test_pmi_recovery_plans_from_receipt_metadata_without_reading_pdf_bodies(tmp_path, explicit):
    from baibai_engine.data_collection.receipts.native_sources.documents import (
        SourceDocument,
        store_document,
    )

    source = load_sources()["spglobal-jp-pmi-mfg"]
    first = date(2024 if explicit else 2025, 1, 1)
    finish = date(2025, 12, 31) if explicit else date(2025, 10, 1)
    last = finish if explicit else recent_start(source, END) - timedelta(days=1)
    planner = explicit_recovery_ranges if explicit else recovery_ranges
    with closing(initialize_database(tmp_path / "source.sqlite")) as conn, conn:
        record_source_run(
            conn,
            source_id=source.source_id,
            start=first,
            end=finish,
            started_at=datetime(2026, 10, 23, tzinfo=UTC),
            status="failed",
            record_count=2,
        )
        for month, phase in ((1, "final"), (2, "flash")):
            day = first.replace(month=month)
            store_document(
                conn,
                SourceDocument(
                    source_id=source.source_id,
                    request_key=day.isoformat(),
                    source_url="https://example.com/release.pdf",
                    content_type="application/pdf",
                    fetched_at=datetime(2026, 10, 23, tzinfo=UTC),
                    payload=b"%PDF original",
                    metadata={"observed_at": day.isoformat(), "phase": phase},
                ),
            )
        conn.set_authorizer(
            lambda action, table, column, *_: (
                sqlite3.SQLITE_DENY
                if action == sqlite3.SQLITE_READ
                and table == "economic_source_documents"
                and column == "payload"
                else sqlite3.SQLITE_OK
            )
        )
        assert planner(conn, source, END) == ((first.replace(month=2), last),)
