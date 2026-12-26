"""Current application schema and immutable publication constraints."""

import sqlite3
from contextlib import closing

import pytest

from baibai_engine.storage.sqlite.application import write as application_write
from baibai_engine.storage.sqlite.application.schema import (
    APPLICATION_SCHEMA_VERSION,
    SCHEMA_SQL,
)
from baibai_engine.storage.sqlite.application.write import initialize_database

EXPECTED_TABLES = (
    "company_research",
    "market_context_assessment",
    "market_context_assessment_head",
    "ledger_event",
    "ledger_meta",
    "position_decision_reference",
)


@pytest.fixture
def connection():
    with closing(sqlite3.connect(":memory:")) as connection:
        connection.execute("PRAGMA foreign_keys=ON")
        connection.executescript(SCHEMA_SQL)
        yield connection


def test_schema_has_only_current_research_and_fact_tables(tmp_path):
    path = tmp_path / "app.sqlite"
    assert initialize_database(path) == APPLICATION_SCHEMA_VERSION
    with closing(sqlite3.connect(path)) as connection:
        tables = {
            row[0]
            for row in connection.execute("SELECT name FROM sqlite_schema WHERE type='table'")
        }
        assert tables == set(EXPECTED_TABLES)
        assert connection.execute("PRAGMA user_version").fetchone()[0] == APPLICATION_SCHEMA_VERSION
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
        assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


def test_ledger_keeps_fact_reference_separate_from_proposal_identity(connection):
    ledger_columns = {row[1] for row in connection.execute("PRAGMA table_info(ledger_event)")}
    assert "decision_reference" in ledger_columns
    assert "proposal_id" not in ledger_columns


def test_company_research_is_immutable_and_prior_is_an_existing_other_record(connection):
    values = ("research-one", "1234", "2026-10-29", "2026-10-29T16:00:00+09:00")
    connection.execute(
        "INSERT INTO company_research VALUES (?,?,?,?,?,?,?)", (*values, None, "{}", "0" * 64)
    )
    assert [
        row[2] for row in connection.execute("PRAGMA index_info(company_research_latest_idx)")
    ] == ["ticker", "as_of", "recorded_at", "research_id"]
    for column, value in (("payload", '{"changed":true}'), ("ticker", "5678")):
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            connection.execute(f'UPDATE company_research SET "{column}"=?', (value,))
    for prior, error in (("missing", "FOREIGN KEY"), ("research-two", "CHECK")):
        with pytest.raises(sqlite3.IntegrityError, match=error):
            connection.execute(
                "INSERT INTO company_research VALUES (?,?,?,?,?,?,?)",
                ("research-two", *values[1:], prior, "{}", "0" * 64),
            )


@pytest.mark.parametrize(
    ("origin", "side", "has_proposal", "valid"),
    [
        ("proposal", "buy", True, True),
        ("retained_reference", "buy", False, True),
        ("manual_fact", "buy", False, True),
        ("proposal", "buy", False, False),
        ("retained_reference", "buy", True, False),
        ("manual_fact", "sell", False, False),
        ("unknown", "buy", False, False),
    ],
)
def test_decision_binding_has_three_explicit_origins_and_buy_only(
    connection, origin, side, has_proposal, valid
):
    proposal_id = "archived-proposal-synthetic" if has_proposal else None
    sql = "INSERT INTO position_decision_reference VALUES (?,?,?,?,?,?,?)"
    values = ("synthetic-reference", "1234", side, origin, proposal_id, "synthetic-source", None)
    if valid:
        connection.execute(sql, values)
    else:
        with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
            connection.execute(sql, values)


def test_initialization_failure_rolls_back_schema_and_can_retry(tmp_path, monkeypatch):
    path = tmp_path / "app.sqlite"
    with monkeypatch.context() as patch:
        patch.setattr(application_write, "SCHEMA_SQL", SCHEMA_SQL + "\nINVALID SQL;")
        with pytest.raises(sqlite3.OperationalError):
            initialize_database(path)
    with closing(sqlite3.connect(path)) as connection:
        assert connection.execute("SELECT name FROM sqlite_schema").fetchall() == []
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 0
    assert initialize_database(path) == APPLICATION_SCHEMA_VERSION
