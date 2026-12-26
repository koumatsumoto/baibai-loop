"""新規exportの衝突は既存の下書きや公開済み正本を壊さない。"""

import json
from pathlib import Path

import pytest
from tests.helpers.calculation_inputs import NOW

from baibai_engine.cli import (
    _record_output,
    company_research,
    investment_judgment,
)


@pytest.mark.parametrize("collision", ["existing", "dangling_symlink", "concurrent"])
def test_authoring_export_never_replaces_an_existing_path(tmp_path, monkeypatch, capsys, collision):
    output = tmp_path / "draft.json"
    missing_target = tmp_path / "missing-target"
    called = []

    def scaffold(**_kwargs):
        called.append(True)
        if collision == "concurrent":
            output.write_text("another author's draft", encoding="utf-8")
        return {"synthetic": "draft"}

    if collision == "existing":
        output.write_text("another author's draft", encoding="utf-8")
    elif collision == "dangling_symlink":
        output.symlink_to(missing_target)
    monkeypatch.setattr(company_research, "scaffold_research", scaffold)
    args = ["company-research", "scaffold", "--ticker", "1234", "--asof", "2026-10-14"]
    assert (
        investment_judgment.main(
            [*args, "--db", str(tmp_path / "app"), "--out", str(output)], now=NOW
        )
        == 4
    )
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "already exists" in captured.err
    assert called == ([True] if collision == "concurrent" else [])
    if collision == "dangling_symlink":
        assert output.is_symlink()
        assert output.readlink() == missing_target
        assert not missing_target.exists()
    else:
        assert output.read_text(encoding="utf-8") == "another author's draft"


def test_failed_export_preserves_successful_authoritative_save(tmp_path, monkeypatch, capsys):
    app, source, output = tmp_path / "app", tmp_path / "input.json", tmp_path / "export.json"
    authored = {
        "research_id": "synthetic-research",
        "document": {
            "ticker": "1234",
            "as_of": "2026-10-14",
            "investigated_scope": "追加の原典を確認中",
            "unresolved_questions": ["継続利益を確認する"],
        },
    }
    get_args = ["get", "--research-id", authored["research_id"]]
    source.write_text(json.dumps(authored), encoding="utf-8")
    before = source.read_bytes()

    def failed_export(_path: Path, _content: str):
        raise OSError("synthetic export failure")

    monkeypatch.setattr(_record_output, "write_text_new", failed_export)
    assert (
        investment_judgment.main(
            ["company-research", "save", str(source), "--db", str(app), "--out", str(output)],
            now=NOW,
        )
        == 3
    )
    captured = capsys.readouterr()
    acknowledgment = json.loads(captured.out)
    assert captured.err == (
        "error: record saved; output export failed; use get with the returned reference\n"
    )
    assert source.read_bytes() == before
    assert not output.exists()
    assert (
        investment_judgment.main(
            [
                "company-research",
                *get_args,
                "--sha256",
                acknowledgment["reference"]["payload_sha256"],
                "--db",
                str(app),
            ],
            now=NOW,
        )
        == 0
    )
    record = json.loads(capsys.readouterr().out)
    assert acknowledgment == {
        "status": "saved_output_failed",
        "reference": record["reference"],
        "recorded_at": record["recorded_at"],
    }
    assert (
        investment_judgment.main(
            ["company-research", "save", str(source), "--db", str(app)], now=NOW
        )
        == 0
    )
    retried = json.loads(capsys.readouterr().out)
    assert retried == record
