"""Application publishers must admit the SQLite file opened for the write."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path
from types import ModuleType

import pytest

from baibai_engine.investment_judgment.company_research import store as research
from baibai_engine.investment_judgment.company_research.document import ResearchDraft
from baibai_engine.investment_judgment.market_assessment import service as market
from baibai_engine.investment_judgment.market_assessment.models import MarketContextAssessment
from baibai_engine.storage.sqlite.application.read import connect_read_only
from baibai_engine.storage.sqlite.application.schema import APPLICATION_SCHEMA_VERSION
from baibai_engine.storage.sqlite.application.write import connect_existing, initialize_database
from baibai_engine.storage.sqlite.read import written_schema_version

NOW = datetime.fromisoformat("2026-10-14T18:00:00+09:00")


@pytest.mark.parametrize(
    "publisher",
    [research, market],
    ids=["company-research", "market-assessment"],
)
def test_app_publication_rejects_obsolete_replacement_after_initialization(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, publisher: ModuleType
) -> None:
    database = tmp_path / "app.sqlite"
    replacement = tmp_path / "previous.sqlite"
    initialize_database(replacement)
    # Match table shape so the ordinary INSERT would succeed if admission were skipped.
    with closing(sqlite3.connect(replacement)) as connection, connection:
        connection.execute(f"PRAGMA user_version={APPLICATION_SCHEMA_VERSION - 1}")
    before = replacement.read_bytes()

    def initialize_then_replace(path: Path, **options: bool) -> int:
        version = initialize_database(path, **options)
        assert path == database
        assert version == APPLICATION_SCHEMA_VERSION
        replacement.replace(database)
        return version

    def publish() -> None:
        if publisher == research:
            draft = ResearchDraft.model_validate(
                {
                    "research_id": "app-admission-test",
                    "document": {
                        "ticker": "1234",
                        "as_of": NOW.date(),
                        "investigated_scope": "fixture search",
                        "unresolved_questions": ["fixture question"],
                    },
                }
            )
            research.ResearchStoreService(database, clock=lambda: NOW).save(draft)
        else:
            assessment = MarketContextAssessment.model_validate(
                {
                    "context_id": "market-context-assessment-2026-10-14-app-admission",
                    "as_of": NOW.date(),
                    "known_at": NOW.isoformat(),
                    "published_at": NOW.isoformat(),
                    "summary": "fixture assessment",
                    "inputs": [],
                }
            )
            market.AssessmentService(database, clock=lambda: NOW).publish(
                assessment, expected_head=None
            )

    monkeypatch.setattr(publisher, "initialize_database", initialize_then_replace)
    with pytest.raises(
        RuntimeError, match="application append requires the current existing schema"
    ):
        publish()
    assert not replacement.exists()
    assert database.read_bytes() == before


@pytest.mark.parametrize(
    ("version", "setup"),
    [
        (0, ""),
        (0, "CREATE TABLE unknown_owner(value TEXT)"),
        (0, "CREATE VIEW unknown_owner AS SELECT 1"),
        (0, "PRAGMA application_id = 42"),
        (
            0,
            "CREATE TABLE old_sequence(value INTEGER PRIMARY KEY AUTOINCREMENT); DROP TABLE old_sequence;",
        ),
        (APPLICATION_SCHEMA_VERSION - 1, "CREATE TABLE unknown_owner(value TEXT)"),
    ],
)
def test_app_read_bootstrap_and_append_agree_on_current_admission(tmp_path, version, setup):
    path = tmp_path / "app.sqlite"
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(f"PRAGMA user_version={version}")
        db.executescript(setup)
    before = path.read_bytes()
    if version == 0 and not setup:
        with closing(connect_read_only(path)) as db:
            assert written_schema_version(db) is None
        with pytest.raises(RuntimeError, match="append requires the current existing schema"):
            connect_existing(path)
        assert path.read_bytes() == before
        assert initialize_database(path) == APPLICATION_SCHEMA_VERSION
        with closing(connect_existing(path)) as db:
            assert written_schema_version(db) == APPLICATION_SCHEMA_VERSION
        assert initialize_database(path) == APPLICATION_SCHEMA_VERSION
    else:
        with pytest.raises(RuntimeError, match=r"application schema|application database schema"):
            connect_read_only(path)
        with pytest.raises(RuntimeError, match="explicit semantic cutover"):
            initialize_database(path)
        with pytest.raises(RuntimeError, match="append requires the current existing schema"):
            connect_existing(path)
        assert path.read_bytes() == before
