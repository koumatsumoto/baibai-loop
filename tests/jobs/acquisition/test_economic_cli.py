"""Collection CLI listing stays read-only; refresh reports each source outcome."""

import unittest

import pytest

import baibai_engine.data_collection.acquisition.refresh as acquisition
from baibai_jobs.acquisition.economic_cli import main as economic_main


def test_collection_list_and_help_do_not_load_env_or_create_a_store(tmp_path, monkeypatch, capsys):
    import json
    import sqlite3

    import baibai_jobs.acquisition.economic_cli as economic_cli
    from baibai_jobs import cli

    def unexpected(*args, **kwargs):
        raise AssertionError("read-only Collection command opened a store or loaded env")

    monkeypatch.setattr(economic_cli, "load_project_env", unexpected)
    monkeypatch.chdir(tmp_path)
    before = set(tmp_path.rglob("*"))
    with monkeypatch.context() as guard:
        guard.setattr(sqlite3, "connect", unexpected)
        assert cli.main(["acquire-economic", "list", "--format", "json"]) == 0
        listed = json.loads(capsys.readouterr().out)
        assert "fed-h15" in {item["source_id"] for item in listed}
        with pytest.raises(SystemExit) as help_exit:
            cli.main(["acquire-economic", "--help"])
    assert help_exit.value.code == 0
    assert "refresh" in capsys.readouterr().out
    assert set(tmp_path.rglob("*")) == before


def test_read_retained_native_range_uses_adopted_records_and_receipt_clocks(
    tmp_path, monkeypatch, capsys
):
    import json
    from contextlib import closing
    from datetime import UTC, date, datetime, timedelta

    import baibai_jobs.acquisition.economic_cli as economic_cli
    from baibai_engine.data_collection.receipts.native_sources.confirmations import confirm_snapshot
    from baibai_engine.data_collection.receipts.native_sources.records import store_snapshot
    from baibai_engine.data_collection.receipts.native_sources.store import initialize_database

    path = tmp_path / "economic.sqlite"
    source_id = "boj-new-long-loan-rate"
    observed = date(2026, 10, 1)
    empty = date(2026, 10, 2)
    null = date(2026, 11, 1)
    received = datetime(2026, 12, 28, 3, 51, 1, tzinfo=UTC)
    checked = received + timedelta(hours=1)
    # Selected real official values, synthetic native receipts/confirmation clocks.
    current = [{"survey_date": 202610, "value": 2.209}]
    with closing(initialize_database(path)) as conn, conn:
        confirm_snapshot(
            conn, source_id=source_id, observed_at=observed, fetched_at=received, records=current
        )
        # Same value confirmed again, not a new payload receipt.
        confirm_snapshot(
            conn, source_id=source_id, observed_at=observed, fetched_at=checked, records=current
        )
        # A newer raw row is not selected over the adopted receipt.
        store_snapshot(
            conn,
            source_id=source_id,
            observed_at=observed,
            fetched_at=checked + timedelta(hours=1),
            records=[{"survey_date": 202610, "value": 9}],
        )
        for day, rows in ((empty, []), (null, [{"survey_date": 202611, "value": None}])):
            store_snapshot(
                conn, source_id=source_id, observed_at=day, fetched_at=received, records=rows
            )
        store_snapshot(
            conn,
            source_id="boj-cai",
            observed_at=observed,
            fetched_at=received,
            records=[{"value": 100}],
        )
        store_snapshot(
            conn,
            source_id=source_id,
            observed_at=date(2025, 10, 1),
            fetched_at=received,
            records=[{"value": 1.554}],
        )

    def unexpected(*args, **kwargs):
        raise AssertionError("read must not load environment or acquire source")

    monkeypatch.setattr(economic_cli, "load_project_env", unexpected)
    monkeypatch.setattr(economic_cli, "refresh_sources", unexpected)
    before = path.read_bytes()
    assert (
        economic_main(
            [
                "read",
                source_id,
                "--start",
                observed.isoformat(),
                "--end",
                null.isoformat(),
                "--db",
                str(path),
            ]
        )
        == 0
    )
    stamp = received.isoformat(timespec="microseconds")
    assert json.loads(capsys.readouterr().out) == {
        "source_id": source_id,
        "start": observed.isoformat(),
        "end": null.isoformat(),
        "scope": "current_retained_native_records",
        "days": [
            {
                "observed_at": observed.isoformat(),
                "fetched_at": stamp,
                "checked_at": checked.isoformat(timespec="microseconds"),
                "records": current,
            },
            {
                "observed_at": empty.isoformat(),
                "fetched_at": stamp,
                "checked_at": None,
                "records": [],
            },
            {
                "observed_at": null.isoformat(),
                "fetched_at": stamp,
                "checked_at": None,
                "records": [{"survey_date": 202611, "value": None}],
            },
        ],
    }
    assert path.read_bytes() == before


@pytest.mark.parametrize(
    ("source_id", "args"),
    [
        ("boj-new-long-loan-rate", ["--start", "2026-10-01"]),
        ("boj-new-long-loan-rate", ["--start", "2026-11-01", "--end", "2026-10-01"]),
        (
            "boj-new-long-loan-rate",
            ["--start", "2026-10-01", "--end", "2026-11-01", "--cutoff", "2026-12-29T00:00:00Z"],
        ),
        ("mlit-existing-housing-volume", ["--start", "2026-10-01", "--end", "2026-11-01"]),
        ("meti-ita-food-demand", ["--published-on", "2026-12-16"]),
        (
            "boj-new-long-loan-rate",
            ["--start", "2026-10-01", "--end", "2026-11-01", "--series-code", "DBCA000I"],
        ),
        (
            "boj-new-long-loan-rate",
            ["--published-on", "2026-12-16", "--cutoff", "2026-12-29T00:00:00Z"],
        ),
    ],
)
def test_read_retained_rejects_incompatible_modes_before_opening_store(
    tmp_path, monkeypatch, source_id, args
):
    import baibai_jobs.acquisition.economic_cli as economic_cli

    def unexpected(*args, **kwargs):
        raise AssertionError("invalid read arguments opened a store")

    monkeypatch.setattr(economic_cli, "open_read_only_connection", unexpected)
    assert economic_main(["read", source_id, *args, "--db", str(tmp_path / "absent.db")]) == 1


class EconomicRefreshCliTests(unittest.TestCase):
    def test_refresh_cli_requires_one_range_mode(self) -> None:
        with self.assertRaises(SystemExit):
            economic_main(
                [
                    "refresh",
                    "fed-h15",
                    "--start",
                    "2026-01-01",
                    "--all-history",
                    "--end",
                    "2026-07-20",
                ]
            )
        with self.assertRaises(SystemExit):
            economic_main(["refresh", "fed-h15", "--end", "2026-07-20"])


def test_native_refresh_cli_reports_each_source_failure(tmp_path, monkeypatch, capsys):
    from baibai_engine.data_collection.transport.context import ProviderFetchStoppedError

    def fail(source, **kwargs):
        raise ProviderFetchStoppedError(f"{source.source_id} unavailable")

    monkeypatch.setattr(acquisition, "fetch_native_records", fail)
    status = economic_main(
        [
            "refresh",
            "mof-jgbcm-all",
            "fed-h15",
            "--start",
            "2026-07-20",
            "--end",
            "2026-07-20",
            "--db",
            str(tmp_path / "indicators.sqlite"),
        ]
    )
    assert status == 1
    report = capsys.readouterr().err
    assert "- mof-jgbcm-all: mof-jgbcm-all unavailable" in report
    assert "- fed-h15: fed-h15 unavailable" in report
    assert report.strip().splitlines()[-1] == (
        "error: refresh failed for 2 of 2 sources: mof-jgbcm-all, fed-h15"
    )
