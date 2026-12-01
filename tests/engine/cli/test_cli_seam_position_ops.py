"""Seam coverage for the writer commands a human types by hand.

Every test here drives ``main([...])`` with a real argv list. The layer under
test is the one between argparse and the store: date-only /
``--expires-at`` / ``--as-of`` arrive as text and reach the model as
``datetime`` or ``date``, and ``--estimated-exit-tax-rate-bps`` reaches it as
``int``. A test that constructs those values itself never crosses that layer, so
it stays green while the command rejects every input the runbook asks for.
"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path

import pytest
import yaml
from tests.helpers.db_seed import seed_ledger
from tests.helpers.ledger import load_portfolio_ledger

from baibai_engine.cli.app import main as engine_main
from baibai_engine.cli.operation import main as operation_main
from baibai_engine.cli.portfolio import main as position_main
from baibai_engine.portfolio.ledger.store import LedgerStoreService
from baibai_engine.primitives.yaml import safe_load

ROOT = Path(__file__).resolve().parents[3]
LEDGER = ROOT / "tests/fixtures/portfolio-ledger/representative.yaml"
OPERATION_NOW = datetime.fromisoformat("2026-07-19T12:00:00+09:00")


def test_removed_task_command_is_not_an_operation_alias(tmp_path, capsys):
    db = tmp_path / "app.sqlite"
    with pytest.raises(SystemExit) as error:
        engine_main(["task", "--db", str(db), "list"])
    assert error.value.code == 2
    assert "invalid choice: 'task'" in capsys.readouterr().err
    assert not db.exists()


def _ledger_db(tmp_path: Path) -> Path:
    db = tmp_path / "app.sqlite"
    source = load_portfolio_ledger(LEDGER)
    seed_ledger(db, source)
    return db


def _emitted(capsys: pytest.CaptureFixture[str]) -> dict[str, object]:
    parsed = yaml.safe_load(capsys.readouterr().out)
    assert isinstance(parsed, dict)
    return parsed


@pytest.mark.parametrize("malformed", [False, True])
def test_apply_draft_rejects_ambiguous_or_invalid_yaml_before_cas(tmp_path, capsys, malformed):
    db = _ledger_db(tmp_path)
    service = LedgerStoreService(db)
    before = service.load_with_head()
    # An event ID is opaque, even when it looks like an old migration identifier.
    event_id = "migration-fresh-human-report"
    ledger = ["ledger", "--db", str(db)]
    assert position_main(ledger, now=OPERATION_NOW) == 0
    before_cost = _emitted(capsys)["confirmed_cost_yen"]
    assert isinstance(before_cost, int)
    good, bad = tmp_path / "cost.yaml", tmp_path / "invalid-cost.yaml"
    assert (
        engine_main(
            [
                "portfolio",
                "event-draft",
                "--db",
                str(db),
                "--type",
                "cost",
                "--kind",
                "commission",
                "--event-id",
                event_id,
                "--amount-yen",
                "10",
                "--occurred-at",
                (before[0].as_of + timedelta(days=1)).isoformat(),
                "--out",
                str(good),
            ]
        )
        == 0
    )
    assert _emitted(capsys)["status"] == "draft_created"
    text = good.read_text(encoding="utf-8")
    assert text.count("    amount_yen: 10\n") == 1
    if malformed:
        text += "not_a_valid_mapping: [SYNTHETIC_PRIVATE_LEDGER_VALUE\n"
    else:
        text = text.replace("    amount_yen: 10\n", "    amount_yen: 10\n    amount_yen: 25\n")
    bad.write_text(text, encoding="utf-8")
    before_bytes = db.read_bytes()
    args = ["portfolio", "apply-draft", "--db", str(db), "--confirmed"]

    assert engine_main([*args, str(bad)]) == 2
    emitted = capsys.readouterr()
    assert emitted.out == ""
    assert emitted.err == "error: invalid ledger draft YAML\n"
    assert db.read_bytes() == before_bytes
    assert service.load_with_head() == before

    assert engine_main([*args, str(good)]) == 0
    after = _emitted(capsys)
    assert after["status"] == "applied"
    assert after["event_ids"] == [event_id]
    [added] = [event for event in service.load().events if event.event_id == event_id]
    assert added.model_dump()["amount_yen"] == 10
    saved_bytes = db.read_bytes()
    assert position_main(ledger, now=OPERATION_NOW) == 0
    snapshot = _emitted(capsys)
    assert snapshot["confirmed_cost_yen"] == before_cost + 10
    assert "event_annotations" not in snapshot
    assert db.read_bytes() == saved_bytes


def test_override_draft_cli_writes_the_typed_approval_window(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db = _ledger_db(tmp_path)
    out = tmp_path / "override-draft.yaml"

    code = position_main(
        [
            "override-draft",
            "--override-id",
            "override-20260710-2331",
            "--scope",
            "ticker",
            "--key",
            "2331",
            "--reason",
            "reviewed concentration is intentional",
            "--decision-reference",
            "position-review-20260710-2331",
            "--approved-at",
            "2026-07-10T09:00:00+09:00",
            "--expires-at",
            "2026-08-05T09:00:00+09:00",
            "--db",
            str(db),
            "--out",
            str(out),
        ]
    )

    assert code == 0
    assert capsys.readouterr().out.startswith("status: draft_created")
    draft = safe_load(out.read_text(encoding="utf-8"))
    assert isinstance(draft, dict)
    assert draft["kind"] == "override"
    assert draft["source"]["overrides"] == []
    overrides = draft["replacement"]["overrides"]
    assert [item["override_id"] for item in overrides] == ["override-20260710-2331"]
    # The approval window is what argparse converted and the model re-parsed; a
    # command that handed the model raw text or a naive instant cannot land here.
    assert overrides[0]["approved_at"] == "2026-07-10T09:00:00+09:00"
    assert overrides[0]["expires_at"] == "2026-08-05T09:00:00+09:00"


def test_meta_draft_cli_writes_the_exit_tax_settings_as_scalars(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db = _ledger_db(tmp_path)
    out = tmp_path / "meta-draft.yaml"

    code = position_main(
        [
            "meta-draft",
            "--as-of",
            "2026-07-11T15:30:00+09:00",
            "--estimated-exit-tax-rate-bps",
            "2032",
            "--estimated-exit-tax-basis",
            "ledger_fifo_gross_unrealized_gain",
            "--db",
            str(db),
            "--out",
            str(out),
        ]
    )

    assert code == 0
    assert capsys.readouterr().out.startswith("status: draft_created")
    draft = safe_load(out.read_text(encoding="utf-8"))
    assert isinstance(draft, dict)
    assert draft["kind"] == "meta"
    assert draft["source"]["estimated_exit_tax_rate_bps"] is None
    replacement = draft["replacement"]
    # The rate has to reach the ledger as a number the bounds can be checked
    # against; the text "2032" is neither below 10000 bps nor multipliable.
    assert replacement["estimated_exit_tax_rate_bps"] == 2032
    assert replacement["estimated_exit_tax_basis"] == "ledger_fifo_gross_unrealized_gain"
    assert replacement["as_of"] == "2026-07-11T15:30:00+09:00"


def test_prepare_then_checkpoint_cli_updates_only_notes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from tests.helpers.generated_selection import generated_draft_for, seed_generated_selection

    from baibai_engine.cli.investment_judgment import main as judgment_main
    from baibai_engine.investment_judgment.workflow.operation.service import OperationService

    db, runs, workspace = tmp_path / "app", tmp_path / "runs", tmp_path / "ws"
    draft = tmp_path / "selection.json"
    source = seed_generated_selection(runs=runs, now=OPERATION_NOW)
    draft.write_text(generated_draft_for(source).model_dump_json(), encoding="utf-8")
    prepare = [
        "prepare",
        "--selection-file",
        str(draft),
        "--db",
        str(db),
        "--runs-path",
        str(runs),
        "--workspace",
        str(workspace),
    ]
    assert judgment_main(prepare, now=OPERATION_NOW) == 0
    initial = _emitted(capsys)
    operation_id = initial["operation_id"]
    frozen_contents = (workspace / "domain-inputs.yaml").read_bytes()
    before = OperationService(db).get(operation_id)
    runs.rename(tmp_path / "offline-runs")
    code = operation_main(
        [
            "--db",
            str(db),
            "checkpoint",
            operation_id,
            "--note",
            "fixed research checkpoint",
            "--next",
            "continue only the fixed selection",
        ],
        now=OPERATION_NOW,
    )
    assert code == 0
    emitted = _emitted(capsys)
    assert emitted["operation_id"] == operation_id
    assert "payload" not in emitted
    expected = before.payload.model_copy(
        update={
            "checkpoint": "fixed research checkpoint",
            "next": "continue only the fixed selection",
        }
    )
    assert OperationService(db).get(operation_id) == before.model_copy(update={"payload": expected})
    first_app = db.read_bytes()
    assert (
        operation_main(
            ["--db", str(db), "checkpoint", operation_id, "--note", "fixed research checkpoint"],
            now=OPERATION_NOW,
        )
        == 0
    )
    assert db.read_bytes() == first_app
    capsys.readouterr()
    assert judgment_main(prepare, now=OPERATION_NOW) == 0
    resumed = _emitted(capsys)
    assert resumed["status"] == "resumed"
    assert resumed["operation_id"] == operation_id
    assert resumed["selection_sha256"] == initial["selection_sha256"]
    assert (workspace / "domain-inputs.yaml").read_bytes() == frozen_contents
    assert db.read_bytes() == first_app


@pytest.mark.parametrize("condition", ["default", "legacy_locale", "invalid_utf8"])
def test_prepare_reads_utf8_selection_independent_of_the_locale(
    tmp_path, monkeypatch, capsys, condition
):
    from tests.helpers.generated_selection import generated_draft_for, seed_generated_selection

    from baibai_engine.cli.investment_judgment import main as judgment_main
    from baibai_engine.investment_judgment.workflow.operation.progress import selection_binding
    from baibai_engine.investment_judgment.workflow.operation.service import OperationService

    db, runs, workspace = tmp_path / "app", tmp_path / "runs", tmp_path / "ws"
    draft = tmp_path / "selection.json"
    source = seed_generated_selection(runs=runs, now=OPERATION_NOW, tickers=("1234",))
    content = generated_draft_for(source).model_dump_json().encode("utf-8")
    assert source.selection_summary.encode("utf-8") in content
    original = b'{"invalid_utf8": "\xff"}' if condition == "invalid_utf8" else content
    draft.write_bytes(original)

    if condition == "legacy_locale":
        # Emulate default file decoding on a CP932 system without needing that locale in CI.
        read_text = Path.read_text

        def read_text_with_legacy_locale(path, encoding=None, errors=None, newline=None):
            if path == draft and encoding is None:
                encoding = "cp932"
            return read_text(path, encoding=encoding, errors=errors, newline=newline)

        monkeypatch.setattr(Path, "read_text", read_text_with_legacy_locale)
    code = judgment_main(
        [
            "prepare",
            "--selection-file",
            str(draft),
            "--db",
            str(db),
            "--runs-path",
            str(runs),
            "--workspace",
            str(workspace),
        ],
        now=OPERATION_NOW,
    )
    result = _emitted(capsys)
    assert draft.read_bytes() == original
    if condition == "invalid_utf8":
        assert code == 3
        assert result["status"] == "invalid_source"
        assert result["operation_id"] is None
        assert not db.exists()
        assert not workspace.exists()
    else:
        assert code == 0
        saved = selection_binding(OperationService(db).get(result["operation_id"]).payload)
        assert saved.request == source.request
        assert saved.selection_summary == source.selection_summary


def test_db_init_cli_creates_the_application_database_at_the_current_schema(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db = tmp_path / "app" / "baibai.sqlite"

    code = engine_main(["db", "init", "--db", str(db)])

    assert code == 0
    reported = _emitted(capsys)
    assert reported["path"] == str(db)
    with closing(sqlite3.connect(db)) as connection, connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == reported["user_version"]
        assert (
            connection.execute(
                "SELECT count(*) FROM sqlite_schema WHERE type = 'table' AND name = 'ledger_event'"
            ).fetchone()[0]
            == 1
        )


def test_db_backup_cli_writes_a_snapshot_beside_the_source(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db = tmp_path / "app" / "baibai.sqlite"
    assert engine_main(["db", "init", "--db", str(db)]) == 0
    initialized = _emitted(capsys)

    code = engine_main(["db", "backup", "--db", str(db)])

    assert code == 0
    reported = _emitted(capsys)
    assert reported["status"] == "ok"
    snapshots = sorted((db.parent / "backups").glob("baibai-*.sqlite"))
    assert [str(item) for item in snapshots] == [reported["path"]]
    with closing(sqlite3.connect(snapshots[0])) as connection, connection:
        assert (
            connection.execute("PRAGMA user_version").fetchone()[0] == initialized["user_version"]
        )
