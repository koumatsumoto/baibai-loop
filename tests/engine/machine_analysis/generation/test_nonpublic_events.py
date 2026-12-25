"""Only the last observed complete supervisory list can establish event research."""

import sqlite3
from contextlib import closing
from datetime import UTC, date, datetime

from tests.helpers.lake_release import market_store

from baibai_engine.machine_analysis.generation.nonpublic_events import read_nonpublic_events

_FLAG = "監理銘柄（確認中）"


def mark(connection, day, *, source=_FLAG, received=None):
    connection.execute(
        "INSERT INTO jpx_regulation_sources VALUES (?,?,?)",
        (day, source, received or f"{day}T08:00:00+00:00"),
    )


def record(
    connection,
    day,
    ticker,
    *,
    kind="nonpublic_related",
    flag=_FLAG,
    received=None,
    reason_bundle="reason-bundle",
    designated="2026-11-30",
):
    connection.execute(
        "INSERT INTO jpx_regulation_flags(asof_date,source_name,ticker,flag,fetched_at_utc,"
        "designated_on,reason_kind,list_bundle_id,list_resource_name,reason_bundle_id,"
        "reason_resource_name) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (
            day,
            "整理銘柄",
            ticker,
            flag,
            received or f"{day}T08:00:00+00:00",
            designated,
            kind,
            "list-bundle",
            "整理銘柄",
            reason_bundle,
            "reason:7630",
        ),
    )


def test_complete_list_clock_and_independent_positive_reason(tmp_path):
    path = market_store(tmp_path / "market.sqlite")
    with closing(sqlite3.connect(path)) as connection, connection:
        mark(connection, "2026-12-23")
        record(connection, "2026-12-23", "7630")
        record(connection, "2026-12-23", "7133")
        # A legacy screenshot/old projection does not establish a complete supervisory list.
        mark(connection, "2026-12-24", source="整理銘柄")
        assert set(
            read_nonpublic_events(
                connection, as_of=date(2026, 12, 24), cutoff=datetime(2026, 12, 24, 12, tzinfo=UTC)
            )
        ) == {"7630", "7133"}
        mark(connection, "2026-12-25", received="2026-12-25T08:00:00+00:00")
        record(connection, "2026-12-25", "7630", received="2026-12-25T08:30:00+00:00")
        record(connection, "2026-12-25", "1813", received="2026-12-25T10:00:00+00:00")
        record(connection, "2026-12-25", "7034", kind="other")
        record(connection, "2026-12-25", "5380", kind="unknown")
        record(connection, "2026-12-25", "7886", flag="監理銘柄（審査中）")
        record(connection, "2026-12-25", "2673", reason_bundle=None)
        record(connection, "2026-12-25", "9999", designated="2026-12-26")
        # The later list and reasons may only affect a model after their actual capture.
        older = read_nonpublic_events(
            connection, as_of=date(2026, 12, 25), cutoff=datetime(2026, 12, 25, 7, tzinfo=UTC)
        )
        assert set(older) == {"7630", "7133"}
        assert older["7630"]["observed_on"] == "2026-12-23"
        unresolved = read_nonpublic_events(
            connection, as_of=date(2026, 12, 25), cutoff=datetime(2026, 12, 25, 8, tzinfo=UTC)
        )
        assert not unresolved
        current = read_nonpublic_events(
            connection, as_of=date(2026, 12, 25), cutoff=datetime(2026, 12, 25, 9, tzinfo=UTC)
        )
        assert current == {
            "7630": {
                "flag": _FLAG,
                "reason_kind": "nonpublic_related",
                "observed_on": "2026-12-25",
                "observed_at": "2026-12-25T08:30:00+00:00",
                "designated_on": "2026-11-30",
                "list_bundle_id": "list-bundle",
                "list_resource_name": "整理銘柄",
                "reason_bundle_id": "reason-bundle",
                "reason_resource_name": "reason:7630",
            }
        }
        later = read_nonpublic_events(
            connection, as_of=date(2026, 12, 25), cutoff=datetime(2026, 12, 25, 12, tzinfo=UTC)
        )
        assert set(later) == {"7630", "1813"}
        # A fresh complete empty snapshot clears prior designations (not proof of settlement).
        mark(connection, "2026-12-26")
        assert (
            read_nonpublic_events(
                connection, as_of=date(2026, 12, 26), cutoff=datetime(2026, 12, 26, 12, tzinfo=UTC)
            )
            == {}
        )


def test_sealed_model_generation_projects_only_positive_event(tmp_path, mocker):
    from tests.helpers.financial_native import fixed_empty_financial_input
    from tests.helpers.master_calendar_native import pinned_jp_listing, seed_listing_session
    from tests.helpers.model_generation import materialize_generation

    from baibai_engine.machine_analysis.generation import inputs
    from baibai_engine.machine_analysis.models.company_financials.metrics.models import (
        DEFAULT_TTM_RULES,
    )
    from baibai_engine.machine_analysis.models.company_growth.models import InputRelease
    from baibai_engine.machine_analysis.screening.policies.discovery import project_discovery_row
    from baibai_engine.storage.snapshots.writer import sealed_sqlite_snapshot

    day = date(2026, 1, 5)
    tickers = ("7034", "7630")
    path = market_store(
        tmp_path / "market.sqlite", daily_bars=tuple((t, str(day), 1240.0, 1.0) for t in tickers)
    )
    seed_listing_session(path, day)
    with closing(sqlite3.connect(path)) as connection, connection:
        mark(connection, str(day))
        record(connection, str(day), "7630", designated="2025-12-30")
        record(connection, str(day), "7034", kind="other", designated="2025-12-30")
    before = path.read_bytes()
    reader = mocker.spy(inputs, "read_nonpublic_events")
    with sealed_sqlite_snapshot(sqlite_path=path, mirror_root=tmp_path / "lake") as snapshot:
        complete = materialize_generation(
            inputs.read_and_generate_models(
                generation_id="event-test",
                current_master=pinned_jp_listing(as_of=day, tickers=tickers),
                financial_input=fixed_empty_financial_input(tmp_path / "financial", day),
                market_snapshot=snapshot,
                market_release=InputRelease(release_id="fixed", manifest_sha256="a" * 64),
                economic_input=None,
                as_of=day,
                evaluation_time=datetime(2026, 1, 6, tzinfo=UTC),
                ttm_rules=DEFAULT_TTM_RULES,
                tickers=tickers,
            )
        )
    assert reader.call_count == 1
    assert complete.subject_plan["7630"] == complete.subject_plan["7034"]
    assert (
        complete.result("market_context", "7630").payload["nonpublic_event"]["reason_kind"]
        == "nonpublic_related"
    )
    assert "nonpublic_event" not in complete.result("market_context", "7034").payload
    for ticker in tickers:
        records = tuple(model for model in complete.models if model.subject == ticker)
        row = project_discovery_row(ticker, models=records, metadata=complete)
        assert (row["screening_lane"] == "conditional_event_research") == (ticker == "7630")
        assert all(
            "nonpublic_event" not in model.payload
            for model in records
            if model.model_id != "market_context"
        )
    assert path.read_bytes() == before
