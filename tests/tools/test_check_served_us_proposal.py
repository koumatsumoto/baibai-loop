"""Verify the immutable US read model against the pinned App without any writes."""

import json
from datetime import timedelta

import pytest
from tests.web.test_us_proposal_materialize import PUBLISHED_US, _save_us
from tools.diagnostics.check_served_proposal import main

from baibai_engine.storage.paths import APPLICATION_DB_PATH
from baibai_engine.storage.sqlite.application.write import initialize_database
from baibai_web.materialize import export_read_models


@pytest.fixture
def captured_us(tmp_path):
    app = tmp_path / APPLICATION_DB_PATH
    app.parent.mkdir(parents=True)
    initialize_database(app)
    earlier = _save_us(app, "us-proposal-synthetic-earlier", comparable=False)
    latest = _save_us(
        app,
        "us-proposal-synthetic-later",
        action="buy",
        basis_kind="price_conditional_entry",
        ceiling="101",
        published_at=PUBLISHED_US + timedelta(minutes=1),
    )
    target = tmp_path / "captured"
    export_read_models(tmp_path, target)
    captured = target / "views" / "latest-us-proposal.json"
    return app, captured, latest, earlier


def args(app, captured, proposal_id=None):
    base = ["--market", "US", "--db", str(app), "--latest-json", str(captured)]
    return base if proposal_id is None else [*base, "--proposal-id", proposal_id]


def test_reads_only_latest_without_writing_or_looking_up_older_reports(
    captured_us, capsys, monkeypatch
):
    app, capture, latest, earlier = captured_us
    before = app.read_bytes(), capture.read_bytes()
    monkeypatch.setattr(
        "baibai_web.sources.us_proposal.published_us_proposal_ids",
        lambda *a, **kw: pytest.fail("acceptance read archived proposals"),
    )
    for wanted in (None, latest.decision.proposal_id):
        assert main(args(app, capture, wanted)) == 0
        logged = capsys.readouterr()
        assert logged.err == ""
        assert logged.out.splitlines() == ["PASS app_us_publication", "PASS captured_us_proposal"]
    assert main(args(app, capture, earlier.decision.proposal_id)) == 1
    assert capsys.readouterr().out == "FAIL app_us_publication\n"
    assert before == (app.read_bytes(), capture.read_bytes())


@pytest.mark.parametrize("use_latest_id", [False, True])
def test_current_acceptance_ignores_unrelated_history_but_compares_current_fields(
    captured_us, capsys, use_latest_id
):
    app, capture, latest, _ = captured_us
    command = args(app, capture, latest.decision.proposal_id if use_latest_id else None)
    body = json.loads(capture.read_bytes())
    body["history"]["proposals"][0]["reason"] = "irrelevant earlier report"
    capture.write_text(json.dumps(body))
    assert main(command) == 0
    assert capsys.readouterr().out.splitlines()[-1] == "PASS captured_us_proposal"

    body["proposal"]["currency"] = "JPY"
    capture.write_text(json.dumps(body))
    assert main(command) == 1
    assert capsys.readouterr().out.splitlines()[-1] == "FAIL captured_us_proposal"


@pytest.mark.parametrize(
    ("field", "replacement", "stage"),
    [
        ("draft_sha256", "0" * 64, "captured_us_proposal"),
        ("currency", "JPY", "captured_us_proposal"),
        ("session_et", "2026-06-01", "captured_us_proposal"),
        ("reason", "private-unexpected-reason", "captured_us_proposal"),
        ("unexpected_outer_field", 42, "captured_us_proposal"),
        ("missing_target", None, "app_us_publication"),
        ("clock", "2026-06-03T17:00:00Z", "app_us_publication"),
    ],
)
def test_rejects_stale_or_mixed_views_even_if_the_same_proposal_id_is_claimed(
    captured_us, capsys, field, replacement, stage
):
    app, capture, latest, _ = captured_us
    body = json.loads(capture.read_bytes())
    expected_id = latest.decision.proposal_id
    if field == "missing_target":
        expected_id = "us-proposal-private-missing"
    elif field == "unexpected_outer_field":
        body[field] = replacement
    elif field == "clock":
        body["generated_at"] = replacement
    else:
        body["proposal"][field] = replacement
    capture.write_text(json.dumps(body))
    assert main(args(app, capture, expected_id)) == 1
    logged = capsys.readouterr()
    assert logged.err == ""
    assert logged.out.splitlines()[-1] == "FAIL " + stage
    assert expected_id not in logged.out
    assert "private" not in logged.out


def test_us_command_does_not_claim_jp_case_completion(captured_us, capsys):
    app, capture, _, _ = captured_us
    with pytest.raises(SystemExit) as error:
        main([*args(app, capture), "--require-completed"])
    assert error.value.code == 2
    assert capsys.readouterr().err == "FAIL arguments\n"
