"""指定・比較した会社だけを固定資料から読み、保有照会以外で台帳を開かない。"""

import json
import sqlite3
from contextlib import closing
from datetime import timedelta
from hashlib import sha256
from pathlib import Path

import pytest
from tests.engine.investment_judgment.workflow.test_discovery_questions import observation
from tests.helpers.archived_technical_financial import seed_archived_context
from tests.helpers.db_seed import seed_ledger
from tests.helpers.ledger import load_portfolio_ledger

from baibai_engine.cli.investment_judgment import main
from baibai_engine.machine_analysis.screening.contracts import ScreeningSelection
from baibai_engine.machine_analysis.screening.discovery_contract import (
    DiscoveryPolicy,
    DiscoverySelection,
    discovery_publication_id,
)
from baibai_engine.machine_analysis.screening.selection_query import read_publication
from baibai_engine.machine_analysis.screening.selection_store import ScreeningSelectionStore


def command(path, app, capsys, known_at, *args, expected=0):
    code = main(
        [
            "selection-context",
            "--request",
            "同じ銘柄の記録を照合",
            "--runs-path",
            str(path),
            "--db",
            str(app),
            "--known-at",
            known_at.isoformat(),
            *args,
        ],
        now=known_at,
    )
    assert code == expected
    return json.loads(capsys.readouterr().out)


def trace_sql(monkeypatch):
    original = sqlite3.connect
    sql = []

    def traced(*args, **kwargs):
        db = original(*args, **kwargs)
        db.set_trace_callback(sql.append)
        return db

    monkeypatch.setattr(sqlite3, "connect", traced)
    return sql


def reads(sql, table):
    return [s for s in sql if f"from {table}" in s.lower()]


@pytest.mark.parametrize("with_earlier_index", [False, True])
@pytest.mark.parametrize("scope", ["discover_new", "specified_stocks", "review_positions"])
@pytest.mark.parametrize("explicit", [False, True])
def test_unindexed_publication_never_opens_archived_evidence(
    tmp_path, monkeypatch, capsys, scope, with_earlier_index, explicit
):
    runs, app = tmp_path / "runs", tmp_path / "app"
    gen, archive, now = seed_archived_context(runs)
    archived_at = now - timedelta(seconds=1)
    if with_earlier_index:
        identity = discovery_publication_id(gen.generation_id)
        ScreeningSelectionStore(runs).publish(
            identity,
            ScreeningSelection(
                gen.generation_id,
                archive.universe_tickers,
                DiscoverySelection(
                    DiscoveryPolicy(), tuple(observation(t) for t in archive.universe_tickers), {}
                ),
            ),
        )
        with closing(sqlite3.connect(runs)) as connection, connection:
            connection.execute(
                "UPDATE screening_selection SET published_at=? WHERE selection_id=?",
                ((archived_at - timedelta(microseconds=1)).isoformat(), identity),
            )
    before = runs.read_bytes()

    def forbidden(*args, **kwargs):
        pytest.fail("implicit unindexed lookup attempted to open evidence or a different edition")

    monkeypatch.setattr("gzip.decompress", forbidden)
    monkeypatch.setattr(
        "baibai_engine.machine_analysis.generation.query.read_research_model_inputs_from_connection",
        forbidden,
    )
    monkeypatch.setattr(
        "baibai_engine.investment_judgment.workflow.selection_query._ledger_positions", forbidden
    )
    tickers = ("--ticker", "2345") if scope == "specified_stocks" else ()
    selection = ("--screening-selection-id", "technical-policy") if explicit else ()
    comparison = ("--compare-ticker", "3456") if scope == "discover_new" else ()
    result = command(
        runs, app, capsys, now, "--scope", scope, *selection, *tickers, *comparison, expected=3
    )
    assert result["status"] == "inputs_required"
    assert result["missing_inputs"] == [{"code": "current_discovery_index_required"}]
    assert result["screening_selection_id"] == "technical-policy"
    assert result["generation_id"] == gen.generation_id
    assert {"candidate_tickers", "repeat_command_args", "model_inputs", "held_tickers"}.isdisjoint(
        result
    )
    assert runs.read_bytes() == before
    assert not app.exists()


@pytest.mark.parametrize("holdings", ["unimported", "empty", "held"])
def test_current_selection_keeps_portfolio_replay_opt_in(tmp_path, monkeypatch, capsys, holdings):
    runs, app = tmp_path / "runs", tmp_path / "app"
    gen, old, _ = seed_archived_context(runs)
    identity = discovery_publication_id(gen.generation_id)
    indexed = ScreeningSelection(
        gen.generation_id,
        old.universe_tickers,
        DiscoverySelection(
            DiscoveryPolicy(), tuple(observation(t) for t in old.universe_tickers), {}
        ),
    )
    ScreeningSelectionStore(runs).publish(identity, indexed)
    now = read_publication(path=runs, selection_id=identity).published_at
    if holdings != "unimported":
        ledger = load_portfolio_ledger(Path("tests/fixtures/portfolio-ledger/representative.yaml"))
        seed_ledger(
            app,
            ledger
            if holdings == "held"
            else ledger.model_copy(update={"events": ledger.events[:1]}),
        )
    before = sha256(app.read_bytes()).hexdigest() if app.exists() else None
    sql = trace_sql(monkeypatch)
    for source in (
        [],
        ["--generation-id", gen.generation_id],
        ["--screening-selection-id", identity],
    ):
        sql.clear()
        specified = command(
            runs, app, capsys, now, "--scope", "specified_stocks", "--ticker", "3456", *source
        )
        assert set(specified["model_inputs"]["securities"]) == {"3456"}
        assert "held_tickers" not in specified
        assert not reads(sql, "ledger_event")
        assert not reads(sql, "ledger_meta")
        sql.clear()
        held = command(runs, app, capsys, now, "--scope", "review_positions", *source)
        expected = ["2331"] if holdings == "held" else []
        assert set(held["model_inputs"]["securities"]) == set(expected)
        assert not held.get("candidate_tickers")
        assert "holding_review_history" not in held
        assert not reads(sql, "investment_proposal")
        assert held["requested_tickers"] == expected
        assert held["held_tickers"] == (None if holdings == "unimported" else expected)
        assert held["holding_scope"] == (
            "no_ledger_record"
            if holdings == "unimported"
            else "current_ledger_replayed_to_fact_cutoff"
        )
        if holdings != "unimported":
            assert len(reads(sql, "ledger_meta")) == len(reads(sql, "ledger_event")) == 1
        restricted = command(
            runs,
            app,
            capsys,
            now,
            "--scope",
            "review_positions",
            "--ticker",
            "2331",
            "--ticker",
            "3456",
            "--compare-ticker",
            "2345",
            *source,
        )
        assert restricted["request"]["requested_tickers"] == ["2331", "3456"]
        assert restricted["requested_tickers"] == ["2331", "3456"]
        assert restricted["requested_not_held"] == (
            None
            if holdings == "unimported"
            else ["3456"]
            if holdings == "held"
            else ["2331", "3456"]
        )
        assert set(restricted["model_inputs"]["securities"]) == set(expected) | {"2345"}

    assert (sha256(app.read_bytes()).hexdigest() if app.exists() else None) == before
