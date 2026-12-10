"""日次の選抜は、締切に見えていた同じ世代の本文だけを返す。"""

import gzip
import sqlite3
from contextlib import closing
from datetime import UTC, date, datetime, timedelta

import pytest
from tests.helpers.model_generation import publish_machine_generation

from baibai_engine.investment_judgment.workflow import selection_query
from baibai_engine.investment_judgment.workflow.selection import ResearchRequest
from baibai_engine.machine_analysis.screening.discovery_contract import discovery_publication_id

NOW = datetime(2026, 10, 25, 9, tzinfo=UTC)
AS_OF = date(2026, 10, 23)


@pytest.mark.parametrize("case", ["wrong_owner", "same_owner", "future_wrong_owner", "absent"])
def test_explicit_selection_checks_visible_owner_before_reading_body(tmp_path, monkeypatch, case):
    runs = tmp_path / "runs"
    for release, digest in (("requested", "a"), ("other", "b")):
        publish_machine_generation(
            runs, release_id=release, release_sha256=digest * 64, as_of=AS_OF
        )
    selected_owner = "models-requested"
    selection_id = discovery_publication_id(selected_owner)
    published_at = NOW + timedelta(seconds=1) if case == "future_wrong_owner" else NOW
    with closing(sqlite3.connect(runs)) as conn, conn:
        conn.execute(
            "UPDATE screening_selection SET payload_gzip=?, published_at=? WHERE selection_id=?",
            (b"broken body", published_at.isoformat(), selection_id),
        )
    statements = []
    connect = selection_query.connect_runs_read_only

    def traced(path):
        connection = connect(path)
        connection.set_trace_callback(statements.append)
        return connection

    monkeypatch.setattr(selection_query, "connect_runs_read_only", traced)
    if case == "same_owner":
        error, reason = gzip.BadGzipFile, "Not a gzipped file"
    elif case in {"future_wrong_owner", "absent"}:
        error, reason = ValueError, "unknown or not yet published screening selection"
    else:
        error, reason = ValueError, "screening selection differs from the chosen generation"
    with pytest.raises(error, match=reason):
        selection_query.load_generated_selection_context(
            request=ResearchRequest(
                text="指定した選抜の原本", scope="specified_stocks", requested_tickers=("1234",)
            ),
            generation_id=selected_owner if case == "same_owner" else "models-other",
            screening_selection_id="not-found" if case == "absent" else selection_id,
            research_as_of=AS_OF,
            known_at=NOW,
            runs_path=runs,
            db_path=tmp_path / "app",
        )
    assert statements
    assert any("payload_gzip" in sql for sql in statements) == (case == "same_owner")
    assert not (tmp_path / "app").exists()
