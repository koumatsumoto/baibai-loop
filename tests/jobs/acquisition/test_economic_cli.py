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
        # A previous nonempty raw receipt must not reappear when the current
        # selected receipt for that coordinate is empty.
        store_snapshot(
            conn,
            source_id=source_id,
            observed_at=empty,
            fetched_at=received - timedelta(hours=1),
            records=[{"value": 99}],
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
    full = json.loads(capsys.readouterr().out)
    assert full == {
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
    assert (
        economic_main(
            [
                "read",
                source_id,
                "--start",
                observed.isoformat(),
                "--end",
                null.isoformat(),
                "--nonempty",
                "--db",
                str(path),
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out) == {
        **full,
        "empty_days_omitted": 1,
        "days": [full["days"][0], full["days"][2]],
    }
    assert path.read_bytes() == before


def test_read_exact_native_receipt_does_not_mix_retained_editions_or_checks(
    tmp_path, monkeypatch, capsys
):
    import json
    from contextlib import closing
    from datetime import UTC, date, datetime, timedelta, timezone

    import baibai_jobs.acquisition.economic_cli as economic_cli
    from baibai_engine.data_collection.receipts.native_sources.confirmations import confirm_snapshot
    from baibai_engine.data_collection.receipts.native_sources.records import store_snapshot
    from baibai_engine.data_collection.receipts.native_sources.store import initialize_database

    source_id = "boj-cai"
    first, empty, second, last = map(
        date.fromisoformat, ("2026-08-01", "2026-08-02", "2026-09-01", "2026-10-01")
    )
    old = datetime(2026, 11, 1, 1, 2, 3, 4, tzinfo=UTC)
    new = old + timedelta(days=10)
    first_rows = [{"value": 101}]
    path = tmp_path / "economic.sqlite"
    with closing(initialize_database(path)) as conn, conn:
        confirm_snapshot(
            conn, source_id=source_id, observed_at=first, fetched_at=old, records=first_rows
        )
        store_snapshot(conn, source_id=source_id, observed_at=empty, fetched_at=old, records=[])
        store_snapshot(
            conn, source_id=source_id, observed_at=second, fetched_at=old, records=[{"value": None}]
        )
        # A later confirmation of the same value does not create a new payload receipt.
        confirm_snapshot(
            conn, source_id=source_id, observed_at=first, fetched_at=new, records=first_rows
        )
        confirm_snapshot(
            conn, source_id=source_id, observed_at=second, fetched_at=new, records=[{"value": 102}]
        )
        store_snapshot(
            conn, source_id=source_id, observed_at=last, fetched_at=new, records=[{"value": 103}]
        )
        # The identical receipt clock of a different source grants no extra rows.
        store_snapshot(
            conn,
            source_id="boj-cgpi",
            observed_at=first,
            fetched_at=new,
            records=[{"value": 999}],
        )

    def unexpected(*args, **kwargs):
        raise AssertionError("read must not load environment or acquire source")

    monkeypatch.setattr(economic_cli, "load_project_env", unexpected)
    monkeypatch.setattr(economic_cli, "refresh_sources", unexpected)
    before = path.read_bytes()
    window = ["read", source_id, "--start", first.isoformat(), "--end", last.isoformat()]
    assert economic_main([*window, "--db", str(path)]) == 0
    current = json.loads(capsys.readouterr().out)
    assert current["scope"] == "current_retained_native_records"
    assert [day["fetched_at"] for day in current["days"]] == [
        old.isoformat(timespec="microseconds"),
        old.isoformat(timespec="microseconds"),
        new.isoformat(timespec="microseconds"),
        new.isoformat(timespec="microseconds"),
    ]
    assert current["days"][0]["checked_at"] == new.isoformat(timespec="microseconds")

    def exact(receipt, *flags):
        assert (
            economic_main([*window, "--fetched-at", receipt.isoformat(), *flags, "--db", str(path)])
            == 0
        )
        return json.loads(capsys.readouterr().out)

    full = exact(old)
    assert full == {
        "source_id": source_id,
        "start": first.isoformat(),
        "end": last.isoformat(),
        "scope": "exact_retained_native_receipt",
        "fetched_at": old.isoformat(timespec="microseconds"),
        "not_retained_ranges": [
            {"start": "2026-08-03", "end": "2026-08-31"},
            {"start": "2026-09-02", "end": "2026-10-01"},
        ],
        "days": [
            {"observed_at": first.isoformat(), "records": first_rows},
            {"observed_at": empty.isoformat(), "records": []},
            {"observed_at": second.isoformat(), "records": [{"value": None}]},
        ],
    }
    assert exact(old, "--nonempty") == {
        **full,
        "empty_days_omitted": 1,
        "days": [full["days"][0], full["days"][2]],
    }
    latest = exact(new.astimezone(timezone(timedelta(hours=9))))
    assert latest["fetched_at"] == new.isoformat(timespec="microseconds")
    assert latest["days"] == [
        {"observed_at": second.isoformat(), "records": [{"value": 102}]},
        {"observed_at": last.isoformat(), "records": [{"value": 103}]},
    ]
    assert latest["not_retained_ranges"] == [
        {"start": "2026-08-01", "end": "2026-08-31"},
        {"start": "2026-09-02", "end": "2026-09-30"},
    ]
    absent = exact(new + timedelta(microseconds=1))
    assert absent["days"] == []
    assert absent["not_retained_ranges"] == [{"start": first.isoformat(), "end": last.isoformat()}]
    assert exact(new + timedelta(microseconds=1), "--nonempty") == {
        **absent,
        "empty_days_omitted": 0,
    }

    # Listing identifies historical payload receipts, never confirmation-only
    # clocks, and need not decode the records to discover a candidate edition.
    from baibai_engine.data_collection.receipts.native_sources import records as source_records

    monkeypatch.setattr(source_records, "decode_records", unexpected)
    monkeypatch.setattr(economic_cli, "decode_records", unexpected)
    assert economic_main([*window, "--list-receipts", "--db", str(path)]) == 0
    receipts = json.loads(capsys.readouterr().out)
    assert receipts == {
        "source_id": source_id,
        "start": first.isoformat(),
        "end": last.isoformat(),
        "scope": "retained_native_receipts",
        "receipts": [
            {
                "fetched_at": new.isoformat(timespec="microseconds"),
                "retained_day_count": 2,
                "nonempty_day_count": 2,
                "record_count": 2,
                "first_nonempty_day": second.isoformat(),
                "last_nonempty_day": last.isoformat(),
            },
            {
                "fetched_at": old.isoformat(timespec="microseconds"),
                "retained_day_count": 3,
                "nonempty_day_count": 2,
                "record_count": 2,
                "first_nonempty_day": first.isoformat(),
                "last_nonempty_day": second.isoformat(),
            },
        ],
    }
    assert (
        economic_main(
            [
                "read",
                source_id,
                "--start",
                empty.isoformat(),
                "--end",
                empty.isoformat(),
                "--list-receipts",
                "--db",
                str(path),
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["receipts"] == [
        {
            "fetched_at": old.isoformat(timespec="microseconds"),
            "retained_day_count": 1,
            "nonempty_day_count": 0,
            "record_count": 0,
            "first_nonempty_day": None,
            "last_nonempty_day": None,
        },
    ]
    gap = empty + timedelta(days=1)
    assert (
        economic_main(
            [
                "read",
                source_id,
                "--start",
                gap.isoformat(),
                "--end",
                gap.isoformat(),
                "--list-receipts",
                "--db",
                str(path),
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["receipts"] == []
    assert path.read_bytes() == before


def test_latest_retained_publication_uses_exact_reader_and_japan_date(
    tmp_path, monkeypatch, capsys
):
    import hashlib
    import json
    from contextlib import closing
    from dataclasses import replace
    from datetime import UTC, datetime, timedelta

    import baibai_jobs.acquisition.economic_cli as economic_cli
    from baibai_engine.data_collection.providers import mlit_prime_orders
    from baibai_engine.data_collection.receipts.native_sources.documents import (
        SourceDocument,
        store_document,
    )
    from baibai_engine.data_collection.receipts.native_sources.store import initialize_database

    source_id = "mlit-prime-construction-orders"
    initial = SourceDocument(
        source_id=source_id,
        request_key="2026-12-10",
        source_url="https://www.e-stat.go.jp/stat-search/file-download?statInfId=1&fileKind=0",
        content_type="application/vnd.ms-excel",
        fetched_at=datetime(2026, 12, 10, 5, tzinfo=UTC),
        payload=b"first",
        metadata={"latest_month": "2026-10-01"},
    )
    revised = replace(
        initial, fetched_at=initial.fetched_at + timedelta(hours=1), payload=b"revised"
    )
    # Publication is on the 12th in Japan but the actual receipt is on the 11th in UTC.
    latest = replace(
        initial,
        request_key="2026-12-12",
        fetched_at=datetime(2026, 12, 11, 15, 30, tzinfo=UTC),
        payload=b"next publication",
    )
    path = tmp_path / "economic.sqlite"
    with closing(initialize_database(path)) as conn, conn:
        for doc in (initial, revised, latest):
            store_document(conn, doc)

    def unexpected(*args, **kwargs):
        raise AssertionError("read must not load environment or acquire source")

    monkeypatch.setattr(economic_cli, "load_project_env", unexpected)
    monkeypatch.setattr(economic_cli, "refresh_sources", unexpected)
    monkeypatch.setattr(
        mlit_prime_orders, "_read", lambda body, _month, **_kwargs: [{"edition": body.decode()}]
    )
    before = path.read_bytes()

    def read_at(cutoff, publication):
        args = ["read", source_id, *publication, "--cutoff", cutoff.isoformat(), "--db", str(path)]
        assert economic_main(args) == 0
        return json.loads(capsys.readouterr().out)

    for cutoff, document in (
        (initial.fetched_at, initial),
        (revised.fetched_at, revised),
        (latest.fetched_at - timedelta(microseconds=1), revised),
        (latest.fetched_at, latest),
    ):
        value = read_at(cutoff, ["--latest-retained"])
        assert value["published_on"] == document.request_key
        assert value["received_at"] == document.fetched_at.isoformat()
        assert value["body_sha256"] == hashlib.sha256(document.payload).hexdigest()
        assert value["points"] == [{"edition": document.payload.decode()}]
    assert read_at(latest.fetched_at, ["--published-on", initial.request_key])["points"] == [
        {"edition": "revised"}
    ]
    receipts = read_at(latest.fetched_at, ["--list-receipts"])["receipts"]
    original = receipts[1]
    assert original["request_key"] == initial.request_key
    assert read_at(
        datetime.fromisoformat(original["fetched_at"]),
        ["--published-on", original["request_key"]],
    )["points"] == [{"edition": "first"}]
    selected = read_at(
        latest.fetched_at,
        ["--latest-retained", "--series-code", "private-building", "--series-code", "public-civil"],
    )
    assert selected["body_sha256"] == hashlib.sha256(latest.payload).hexdigest()
    assert list(selected["columns"]) == ["private-building", "public-civil"]
    assert selected["points"] == [{"edition": "next publication"}]
    assert (
        economic_main(
            [
                "read",
                source_id,
                "--latest-retained",
                "--cutoff",
                (initial.fetched_at - timedelta(microseconds=1)).isoformat(),
                "--db",
                str(path),
            ]
        )
        == 1
    )
    assert "no retained publication" in capsys.readouterr().err
    assert path.read_bytes() == before


@pytest.mark.parametrize(
    ("source_id", "old_key", "new_key"),
    [
        ("mhlw-labor-economy", "2025-12-23", "2026-12-22"),
        ("cic-installment-credit-statistics", "FY2025", "FY2026"),
        ("spglobal-jp-pmi-mfg", "2025-12-01", "2026-12-01"),
    ],
)
def test_list_document_receipts_reads_only_actual_metadata(
    tmp_path, monkeypatch, capsys, source_id, old_key, new_key
):
    import json
    import sqlite3
    from contextlib import closing
    from dataclasses import asdict, replace
    from datetime import UTC, datetime, timedelta, timezone

    import baibai_jobs.acquisition.economic_cli as economic_cli
    from baibai_engine.data_collection.receipts.native_sources.documents import (
        PMI_INPUT_TABLE,
        SourceDocument,
        store_document,
    )
    from baibai_engine.data_collection.receipts.native_sources.store import initialize_database

    # The two MHLW publication keys are real; bodies and receipt scenarios are synthetic.
    old = SourceDocument(
        source_id=source_id,
        request_key=old_key,
        source_url="https://example.org/old",
        content_type="application/vnd.ms-excel",
        fetched_at=datetime(2026, 12, 30, 7, 12, 20, 207406, tzinfo=UTC),
        payload=b"original",
        metadata={"edition": "old"},
    )
    new = replace(
        old,
        request_key=new_key,
        source_url="https://example.org/new",
        fetched_at=old.fetched_at + timedelta(microseconds=154181),
        payload=b"new",
        metadata={"edition": "new"},
    )
    corrected = replace(
        old,
        fetched_at=new.fetched_at + timedelta(hours=1),
        payload=b"correction",
        metadata={"edition": "corrected"},
    )
    path = tmp_path / "economic.sqlite"
    with closing(initialize_database(path)) as connection, connection:
        for document in (old, new, corrected, replace(old, source_id="other-source")):
            store_document(connection, document)
        # The planning-only key must never appear as a retained body receipt.
        connection.execute(
            f"CREATE TABLE {PMI_INPUT_TABLE}(source_id TEXT NOT NULL, request_key TEXT NOT NULL, "
            "fetched_at TEXT NOT NULL, source_url TEXT NOT NULL, content_type TEXT NOT NULL, "
            "metadata TEXT NOT NULL, PRIMARY KEY(source_id, request_key))"
        )
        connection.execute(
            f"INSERT INTO {PMI_INPUT_TABLE} VALUES (?,?,?,?,?,?)",
            (
                source_id,
                "planning-only",
                old.fetched_at.isoformat(),
                old.source_url,
                old.content_type,
                "{}",
            ),
        )

    def unexpected(*args, **kwargs):
        raise AssertionError("listing must not load environment or acquire source")

    original_open = economic_cli.open_read_only_connection

    def guarded_open(database):
        connection = original_open(database)

        def allow_metadata_only(action, table, column, _database, _origin):
            if action == sqlite3.SQLITE_READ and (
                (table == "economic_source_documents" and column == "payload")
                or table == PMI_INPUT_TABLE
            ):
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        connection.set_authorizer(allow_metadata_only)
        return connection

    monkeypatch.setattr(economic_cli, "load_project_env", unexpected)
    monkeypatch.setattr(economic_cli, "refresh_sources", unexpected)
    monkeypatch.setattr(economic_cli, "open_read_only_connection", guarded_open)
    before = path.read_bytes()

    def list_at(cutoff, expected):
        assert (
            economic_main(
                [
                    "read",
                    source_id,
                    "--list-receipts",
                    "--cutoff",
                    cutoff.isoformat(),
                    "--db",
                    str(path),
                ]
            )
            == 0
        )
        receipts = []
        for document in expected:
            row = asdict(document)
            del row["payload"]
            row["fetched_at"] = document.fetched_at.isoformat(timespec="microseconds")
            receipts.append(row)
        assert json.loads(capsys.readouterr().out) == {
            "source_id": source_id,
            "scope": "retained_native_document_receipts",
            "cutoff": cutoff.astimezone(UTC).isoformat(timespec="microseconds"),
            "receipts": receipts,
        }

    list_at(old.fetched_at - timedelta(microseconds=1), [])
    list_at(old.fetched_at, [old])
    list_at(new.fetched_at, [old, new])
    list_at(corrected.fetched_at.astimezone(timezone(timedelta(hours=9))), [corrected, old, new])
    assert path.read_bytes() == before


@pytest.mark.parametrize(
    ("source_id", "args"),
    [
        ("mlit-prime-construction-orders", ["--list-receipts"]),
        ("mlit-prime-construction-orders", ["--list-receipts", "--cutoff", "2026-12-29T00:00:00"]),
        *[
            (
                "mlit-prime-construction-orders",
                ["--list-receipts", "--cutoff", "2026-12-29T00:00:00Z", *conflict],
            )
            for conflict in (
                ["--published-on", "2026-12-10"],
                ["--latest-retained"],
                ["--fiscal-year", "2026"],
                ["--start", "2026-10-01"],
                ["--end", "2026-10-31"],
                ["--fetched-at", "2026-12-29T00:00:00Z"],
                ["--nonempty"],
                ["--series-code", "private-building"],
            )
        ],
        ("boj-cai", ["--list-receipts", "--cutoff", "2026-12-29T00:00:00Z"]),
        ("mlit-prime-construction-orders", ["--latest-retained"]),
        (
            "mlit-prime-construction-orders",
            ["--latest-retained", "--cutoff", "2026-12-29T00:00:00"],
        ),
        (
            "mlit-prime-construction-orders",
            [
                "--latest-retained",
                "--published-on",
                "2026-12-10",
                "--cutoff",
                "2026-12-29T00:00:00Z",
            ],
        ),
        (
            "mlit-prime-construction-orders",
            [
                "--latest-retained",
                "--start",
                "2026-10-01",
                "--end",
                "2026-10-31",
                "--cutoff",
                "2026-12-29T00:00:00Z",
            ],
        ),
        (
            "boj-new-long-loan-rate",
            ["--latest-retained", "--cutoff", "2026-12-29T00:00:00Z"],
        ),
        (
            "spglobal-jp-pmi-mfg",
            ["--latest-retained", "--cutoff", "2026-12-29T00:00:00Z"],
        ),
        (
            "cic-installment-credit-statistics",
            ["--latest-retained", "--cutoff", "2026-12-29T00:00:00Z"],
        ),
        (
            "cic-installment-credit-statistics",
            ["--latest-retained", "--fiscal-year", "2025", "--cutoff", "2026-12-29T00:00:00Z"],
        ),
        ("boj-new-long-loan-rate", ["--start", "2026-10-01"]),
        ("boj-cai", ["--fetched-at", "2026-12-29T00:00:00Z"]),
        ("boj-cai", ["--list-receipts"]),
        ("boj-cai", ["--nonempty"]),
        (
            "boj-cai",
            ["--start", "2026-10-01", "--end", "2026-11-01", "--nonempty", "--list-receipts"],
        ),
        (
            "mlit-existing-housing-volume",
            ["--published-on", "2026-12-10", "--cutoff", "2026-12-29T00:00:00Z", "--nonempty"],
        ),
        (
            "boj-cai",
            [
                "--start",
                "2026-10-01",
                "--end",
                "2026-11-01",
                "--list-receipts",
                "--fetched-at",
                "2026-12-29T00:00:00Z",
            ],
        ),
        (
            "mlit-existing-housing-volume",
            ["--start", "2026-10-01", "--end", "2026-11-01", "--list-receipts"],
        ),
        (
            "boj-cai",
            ["--start", "2026-10-01", "--end", "2026-11-01", "--fetched-at", "2026-12-29T00:00:00"],
        ),
        (
            "mlit-existing-housing-volume",
            [
                "--start",
                "2026-10-01",
                "--end",
                "2026-11-01",
                "--fetched-at",
                "2026-12-29T00:00:00Z",
            ],
        ),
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


def test_explicit_retained_china_property_read_uses_source_specific_scope(
    tmp_path, monkeypatch, capsys
):
    import json
    from contextlib import closing
    from datetime import UTC, date, datetime, timedelta
    from hashlib import sha256

    from tests.engine.data_collection.providers import test_world_bis_cn_property as bis_fixture
    from tests.engine.data_collection.providers import test_world_nbs_property as nbs_fixture

    from baibai_engine.data_collection.acquisition.policy import (
        acquisition_groups,
        selected_sources,
    )
    from baibai_engine.data_collection.catalog import load_sources
    from baibai_engine.data_collection.providers.world_bis_cn_property import (
        accepted_document as bis_document,
    )
    from baibai_engine.data_collection.providers.world_nbs_property import (
        accepted_document as nbs_document,
    )
    from baibai_engine.data_collection.receipts.native_sources.documents import store_document
    from baibai_engine.data_collection.receipts.native_sources.store import initialize_database

    received = datetime(2027, 1, 2, tzinfo=UTC)
    nbs = nbs_document(nbs_fixture._body(), url=nbs_fixture.SOURCE_URL, received_at=received)
    bis = bis_document(
        bis_fixture._body(), received_at=received, completed_through=date(2026, 12, 31)
    )
    db = tmp_path / "property.sqlite"
    with closing(initialize_database(db)) as connection, connection:
        assert store_document(connection, nbs)
        assert store_document(connection, bis)
    for document in (nbs, bis):
        assert load_sources()[document.source_id].acquisition == "on_demand"
        assert document.source_id not in selected_sources("world")
        assert document.source_id not in acquisition_groups()
    digest = sha256(db.read_bytes()).hexdigest()
    monkeypatch.setattr(
        acquisition, "refresh_sources", lambda *a, **kw: pytest.fail("unexpected acquisition")
    )

    def read(document, cutoff, *flags):
        return economic_main(
            ["read", document.source_id, "--db", str(db), "--cutoff", cutoff.isoformat(), *flags]
        )

    assert read(nbs, received - timedelta(seconds=1), "--latest-retained") == 1
    assert "no retained" in capsys.readouterr().err
    assert read(bis, received - timedelta(seconds=1), "--latest-retained") == 1
    assert "no retained" in capsys.readouterr().err
    for document in (nbs, bis):
        assert read(document, received, "--latest-retained") == 0
        output = json.loads(capsys.readouterr().out)
        assert output["scope"] == "retained_native_property_document"
        assert output["body_sha256"] == sha256(document.payload).hexdigest()
        assert output["fetched_at"] == received.isoformat(timespec="microseconds")
        assert output["metadata"] == document.metadata
        if document is nbs:
            assert output["request_key"] == "2026-11-30"
            assert output["metadata"]["period_start"] == "2026-01-01"
            assert len(output["rows"]) == 6
        else:
            assert output["request_key"] == "current"
            assert len(output["rows"]) == 12
            assert sum(not row["comparison_eligible"] for row in output["rows"]) == 2
        assert read(document, received, "--published-on", "2026-11-30") == 1
        assert "--latest-retained" in capsys.readouterr().err
    assert sha256(db.read_bytes()).hexdigest() == digest


def test_read_bis_monthly_history_uses_exact_retained_receipt(tmp_path, monkeypatch, capsys):
    import csv
    import io
    import json
    import zipfile
    from contextlib import closing
    from datetime import UTC, date, datetime
    from hashlib import sha256

    import baibai_jobs.acquisition.economic_cli as economic_cli
    from baibai_engine.data_collection.providers.world_macro import accepted_document
    from baibai_engine.data_collection.providers.world_macro_document import (
        BIS_CPI,
        SOURCES,
        request_url,
    )
    from baibai_engine.data_collection.receipts.native_sources.documents import store_document
    from baibai_engine.data_collection.receipts.native_sources.store import initialize_database

    def unexpected(*args, **kwargs):
        raise AssertionError("retained BIS history loaded acquisition environment")

    monkeypatch.setattr(economic_cli, "load_project_env", unexpected)
    text = io.StringIO(newline="")
    writer = csv.writer(text)
    writer.writerow(
        [
            "STRUCTURE",
            "STRUCTURE_ID",
            "ACTION",
            "FREQ:Frequency",
            "REF_AREA:Reference area",
            "UNIT_MEASURE:Unit of measure",
            "TIME_PERIOD:Time period or range",
            "OBS_VALUE:Observation Value",
            "UNIT_MULT:Unit Multiplier",
            "OBS_CONF:Observation confidentiality",
            "OBS_STATUS:Observation Status",
        ]
    )
    for month, value, status in (
        ("2021-12", "0.5", "A: Normal value"),
        ("2026-10", "NaN", "M: Missing value"),
        ("2026-11", "2.5", "A: Normal value"),
    ):
        writer.writerow(
            [
                "dataflow",
                SOURCES[BIS_CPI].edition + ": Consumer prices statistics",
                "I",
                "M: Monthly",
                "JP: Japan",
                "771: Year-on-year changes, in per cent",
                month,
                value,
                "0: Units",
                "F: Free",
                status,
            ]
        )
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("WS_LONG_CPI_csv_flat.csv", text.getvalue())
    payload = stream.getvalue()
    received = datetime(2027, 1, 2, 6, tzinfo=UTC)
    document = accepted_document(
        BIS_CPI,
        payload,
        url=request_url(BIS_CPI, date(2027, 1, 2)),
        received_at=received,
        completed_through=date(2027, 1, 2),
    )
    path = tmp_path / "economic.sqlite"
    with closing(initialize_database(path)) as connection, connection:
        assert store_document(connection, document)
    before = sha256(path.read_bytes()).hexdigest()
    args = [
        "read",
        BIS_CPI,
        "--db",
        str(path),
        "--series-code",
        "JP",
        "--start",
        "2021-12-01",
        "--end",
        "2026-11-30",
    ]
    assert economic_main([*args, "--cutoff", received.isoformat()]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["body_sha256"] == sha256(payload).hexdigest()
    assert result["request_key"] == "current"
    assert result["area_id"] == "JP"
    assert result["measure"] == "771"
    assert result["frequency"] == "monthly"
    assert result["unit"] == "percent"
    assert [(row["period_start"], row["period_end"], row["value"]) for row in result["rows"]] == [
        ("2021-12-01", "2021-12-31", 0.5),
        ("2026-10-01", "2026-10-31", None),
        ("2026-11-01", "2026-11-30", 2.5),
    ]
    assert result["rows"][1]["native_status"] == "M"
    assert len(result["not_returned_periods"]) == 57
    assert "2026-10-01" not in result["not_returned_periods"]
    assert economic_main([*args, "--cutoff", "2027-01-02T05:00:00+00:00"]) == 1
    assert "no retained BIS" in capsys.readouterr().err
    later = [*args[:-1], "2026-12-31"]
    assert economic_main([*later, "--cutoff", received.isoformat()]) == 1
    assert "completed period" in capsys.readouterr().err
    assert sha256(path.read_bytes()).hexdigest() == before


def test_read_hong_kong_fixed_private_consumption_does_not_replace_gdp(
    tmp_path, monkeypatch, capsys
):
    import json
    from contextlib import closing
    from datetime import UTC, date, datetime
    from hashlib import sha256

    import baibai_jobs.acquisition.economic_cli as economic_cli
    from baibai_engine.data_collection.providers.world_macro import accepted_document
    from baibai_engine.data_collection.providers.world_macro_document import request_url
    from baibai_engine.data_collection.providers.world_national_gdp_document import HK_GDP
    from baibai_engine.data_collection.receipts.native_sources.documents import store_document
    from baibai_engine.data_collection.receipts.native_sources.store import initialize_database

    def unexpected(*args, **kwargs):
        raise AssertionError("retained read loaded acquisition environment")

    monkeypatch.setattr(economic_cli, "load_project_env", unexpected)
    rows = [
        {
            "GDP_COMPONENT": code,
            "GDP_COMPONENTDesc": label,
            "freq": "Q",
            "period": period,
            "sv": "SA1",
            "svDesc": measure,
            "figure": value,
            "sd_value": note,
        }
        for code, label, period, measure, value, note in [
            ("", "Total", "202603", "HK$ million", 100, "r"),
            ("", "Total", "202603", "Quarter-to-quarter % change", 1.1, "r"),
            ("", "Total", "202606", "HK$ million", 100, "r"),
            ("", "Total", "202606", "Quarter-to-quarter % change", 0, "r"),
            ("", "Total", "202609", "HK$ million", 102, "r"),
            ("", "Total", "202609", "Quarter-to-quarter % change", 1.9, "r"),
            ("PCE", "Private consumption expenditure", "202609", "HK$ million", 58, "r"),
            (
                "PCE",
                "Private consumption expenditure",
                "202609",
                "Quarter-to-quarter % change",
                0,
                "r,[φ3]",
            ),
        ]
    ]
    trade_components = (
        ("exports_goods", "XG", "Exports of goods (f.o.b.)", 1806253, 1.5),
        ("exports_services", "XS", "Exports of services", 232375, 2.2),
        ("imports_goods", "MG", "Imports of goods (f.o.b.)", 1821184, 1.8),
        ("imports_services", "MS", "Imports of services", 190520, 0.9),
    )
    for _, code, label, level, growth in trade_components:
        rows.extend(
            [
                {
                    **rows[4],
                    "GDP_COMPONENT": code,
                    "GDP_COMPONENTDesc": label,
                    "figure": level,
                },
                {
                    **rows[5],
                    "GDP_COMPONENT": code,
                    "GDP_COMPONENTDesc": label,
                    "figure": growth,
                },
            ]
        )
    for year in (2024, 2025):
        for month in ("03", "06", "09", "12"):
            rows.extend(
                [{**rows[0], "period": f"{year}{month}"}, {**rows[1], "period": f"{year}{month}"}]
            )
    payload = json.dumps(
        {
            "header": {
                "title": "Seasonally adjusted Gross Domestic Product (GDP) and its major expenditure components in chained (2024) dollars, and implicit price deflator (IPD) of GDP",
                "count": {"noOfRecords": len(rows)},
                "status": {"code": 0},
                "tablenote": ["[φ3] Figure denotes increase or decrease of less than 0.05%."],
            },
            "dataSet": rows,
        }
    ).encode()
    received = datetime(2026, 10, 15, 1, tzinfo=UTC)
    document = accepted_document(
        HK_GDP,
        payload,
        url=request_url(HK_GDP, date(2026, 10, 1)),
        received_at=received,
        completed_through=date(2026, 10, 1),
    )
    path = tmp_path / "economic.sqlite"
    with closing(initialize_database(path)) as connection, connection:
        assert store_document(connection, document)
    before = sha256(path.read_bytes()).hexdigest()
    args = ["read", HK_GDP, "--db", str(path), "--series-code", "private_consumption"]
    assert economic_main([*args, "--cutoff", received.isoformat()]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["body_sha256"] == sha256(payload).hexdigest()
    assert result["request_key"] == "current"
    assert {row["measure"]: row["value"] for row in result["rows"]} == {"level": 58, "G1": 0}
    rounded = next(row for row in result["rows"] if row["measure"] == "G1")
    assert rounded["status"] == "r,[φ3]"
    assert "less than 0.05%" in rounded["definition"]
    for component, _, label, level, growth in trade_components:
        trade_args = ["read", HK_GDP, "--db", str(path), "--series-code", component]
        assert economic_main([*trade_args, "--cutoff", received.isoformat()]) == 0
        trade = json.loads(capsys.readouterr().out)
        assert trade["component"] == component
        assert trade["body_sha256"] == result["body_sha256"]
        assert trade["fetched_at"] == result["fetched_at"]
        assert {row["measure"]: row["value"] for row in trade["rows"]} == {
            "level": level,
            "G1": growth,
        }
        assert all(label.lower() in row["definition"] for row in trade["rows"])
        assert {row["period_start"] for row in trade["rows"]} == {"2026-07-01"}
        assert {row["measure"]: row["unit"] for row in trade["rows"]} == {
            "level": "HKD million chained 2024",
            "G1": "percent",
        }
    combined_args = ["read", HK_GDP, "--db", str(path), "--series-code", "exports_goods_services"]
    assert economic_main([*combined_args, "--cutoff", received.isoformat()]) == 1
    assert "unsupported" in capsys.readouterr().err
    assert economic_main([*args, "--cutoff", "2026-10-15T00:00:00+00:00"]) == 1
    assert "no retained" in capsys.readouterr().err
    assert sha256(path.read_bytes()).hexdigest() == before
