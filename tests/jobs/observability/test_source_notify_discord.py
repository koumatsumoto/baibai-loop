import json
from pathlib import Path

import pytest
import yaml

from baibai_jobs.observability import source_discord


@pytest.mark.parametrize(
    ("acquired", "staged", "expected_calls"),
    [
        ("success", "success", 0),
        ("success", "skipped", 1),
        ("skipped", "success", 0),
        ("skipped", "failure", 1),
        ("failure", "failure", 1),
        ("failure", "success", 1),
        ("cancelled", "skipped", 1),
        ("success", "failure", 1),
        ("success", "cancelled", 1),
    ],
)
def test_source_notice_reports_receipts_not_publication(
    monkeypatch, mocker, capsys, acquired, staged, expected_calls
):
    monkeypatch.setenv("SOURCE_GROUP", "economic-boj")
    monkeypatch.setenv("ASOF", "2026-10-24")
    monkeypatch.setenv("ACQUIRE_RESULT", acquired)
    monkeypatch.setenv("STAGE_RESULT", staged)
    deliver = mocker.patch.object(source_discord, "deliver", return_value=None)
    assert source_discord.main() == 0
    assert deliver.call_count == expected_calls
    text = capsys.readouterr().out
    assert "情報取得（economic-boj）" in text
    assert "対象日: 2026-10-24" in text
    assert (
        f"取得ジョブ: {source_discord.step_label(acquired)} / "
        f"private受領: {source_discord.step_label(staged)}"
    ) in text
    assert (
        "この通知は情報源の取得・受領結果です。L2候補の生成や割安評価の公開を示しません。" in text
    )


def test_notification_failure_is_visible_but_does_not_replace_acquisition_result(
    monkeypatch, mocker, capsys
):
    monkeypatch.setenv("ACQUIRE_RESULT", "failure")
    monkeypatch.setenv("STAGE_RESULT", "success")
    mocker.patch.object(source_discord, "deliver", return_value="delivery failed: http 500")
    assert source_discord.main() == 0
    assert "source notification failed: delivery failed: http 500" in capsys.readouterr().err


def test_source_failure_has_batch_identity_and_suppresses_run_preview(monkeypatch, mocker):
    monkeypatch.setenv("SOURCE_GROUP", "external-monex")
    monkeypatch.setenv("ASOF", "2026-10-25")
    monkeypatch.setenv("ACQUIRE_RESULT", "failure")
    monkeypatch.setenv("STAGE_RESULT", "success")
    monkeypatch.setenv(
        "EXTERNAL_RECEIPT",
        json.dumps(
            {
                "source": "monex",
                "status": "ready_for_integration",
                "state_counts": {"success": 8, "normal_null": 2, "failure": 1, "unattempted": 3},
            }
        ),
    )
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_SERVER_URL", "https://github.com")
    monkeypatch.setenv("GITHUB_REPOSITORY", "owner/repo")
    monkeypatch.setenv("GITHUB_RUN_ID", "12")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "2")
    deliver = mocker.patch.object(source_discord, "deliver", return_value=None)
    assert source_discord.main() == 0
    text = deliver.call_args.args[1]
    assert text.startswith("**[FAILED] 情報取得（external-monex）**")
    assert "Executor: GitHub Actions" in text
    assert "取得ジョブ: 失敗 / private受領: 成功" in text
    assert "統合用に保存済み（取得成功8件・正常欠測2件・取得失敗1件・未試行3件）" in text
    assert "公開を示しません" in text
    assert text.endswith("Run: <https://github.com/owner/repo/actions/runs/12/attempts/2>")


@pytest.mark.parametrize(
    ("stage", "receipt", "expected"),
    [
        ("success", {"status": "already_published"}, "同じ取得分の統合: 確定済み"),
        ("success", {"status": "already_partially_published"}, "同じ取得分の統合: 部分確定済み"),
        ("success", {"status": "ready_for_integration", "state_counts": {"success": 2}}, ""),
        ("success", {"source": "kabumap", "status": "already_published"}, ""),
        ("failure", {"status": "already_published"}, ""),
        ("success", {}, ""),
    ],
)
def test_external_notice_only_reports_matching_verified_receipts(
    monkeypatch, mocker, capsys, stage, receipt, expected
):
    monkeypatch.setenv("SOURCE_GROUP", "external-monex")
    monkeypatch.setenv("ACQUIRE_RESULT", "failure")
    monkeypatch.setenv("STAGE_RESULT", stage)
    raw = json.dumps({"source": "monex", **receipt}) if receipt else ""
    monkeypatch.setenv("EXTERNAL_RECEIPT", raw)
    deliver = mocker.patch.object(source_discord, "deliver", return_value=None)
    assert source_discord.main() == 0
    deliver.assert_called_once()
    text = capsys.readouterr().out
    if expected:
        assert expected in text
    else:
        assert "統合" not in text


@pytest.mark.parametrize(
    ("source", "acquired", "staged", "flag", "quiet"),
    [
        ("economic-spglobal_pmi", "failure", "success", "true", True),
        ("economic-spglobal_pmi", "failure", "failure", "true", False),
        ("economic-spglobal_pmi", "cancelled", "success", "true", False),
        ("economic-spglobal_pmi", "failure", "success", "false", False),
        ("economic-fred_csv", "failure", "success", "true", False),
    ],
)
def test_only_confirmed_pmi_refusal_with_saved_receipts_is_quiet(
    monkeypatch, mocker, capsys, source, acquired, staged, flag, quiet
):
    monkeypatch.setenv("SOURCE_GROUP", source)
    monkeypatch.setenv("ACQUIRE_RESULT", acquired)
    monkeypatch.setenv("STAGE_RESULT", staged)
    monkeypatch.setenv("EXPECTED_UNAVAILABLE", flag)
    deliver = mocker.patch.object(source_discord, "deliver", return_value=None)
    assert source_discord.main() == 0
    assert deliver.call_count == (0 if quiet else 1)
    assert ("[UNAVAILABLE]" in capsys.readouterr().out) is quiet


@pytest.mark.parametrize(
    ("acquired", "staged", "headline", "receipt", "alert"),
    [
        ("success", "native", "[OK]", "対象外（native L1を直接処理）", False),
        ("failure", "native", "[FAILED]", "対象外（native L1を直接処理）", True),
        ("cancelled", "skipped", "[CANCELLED]", "未実行", True),
        ("failure", "success", "[FAILED]", "成功", True),
        ("success", "unknown", "[UNKNOWN]", "未確認", True),
    ],
)
def test_source_notice_preserves_independent_receipt_disposition(
    monkeypatch, mocker, capsys, acquired, staged, headline, receipt, alert
):
    monkeypatch.setenv("SOURCE_GROUP", "jquants-market")
    monkeypatch.setenv("ACQUIRE_RESULT", acquired)
    monkeypatch.setenv("STAGE_RESULT", staged)
    deliver = mocker.patch.object(source_discord, "deliver", return_value=None)
    assert source_discord.main() == 0
    text = capsys.readouterr().out
    assert text.startswith(f"**{headline} 情報取得")
    assert f"private受領: {receipt}\n" in text
    assert "L2候補の生成や割安評価の公開を示しません" in text
    assert deliver.call_count == int(alert)


@pytest.mark.parametrize(
    "workflow_name", ["cloud-market-source.yml", "cloud-economic-source-current.yml"]
)
def test_notifier_reads_real_stage_outcome_not_absence_of_an_id(workflow_name):
    path = Path(__file__).resolve().parents[3] / ".github/workflows" / workflow_name
    jobs = yaml.load(path.read_text(), Loader=yaml.BaseLoader)["jobs"]
    outputs = jobs["acquire"]["outputs"]
    env = next(step["env"] for step in jobs["notify"]["steps"] if "env" in step)
    assert outputs["handoff"] == "${{ steps.stage.outputs.handoff }}"
    assert "steps.stage.outcome" in outputs["stage_result"]
    assert "steps.stage.outputs.handoff == '' && 'unknown'" in outputs["stage_result"]
    assert "needs.acquire.outputs.stage_result" in env["STAGE_RESULT"]
    assert "'failure'" not in env["STAGE_RESULT"]
    assert env["ACQUIRE_RESULT"] == "${{ needs.acquire.result }}"
    receipt_step = next(
        step for step in jobs["acquire"]["steps"] if "private receipts saved" in step.get("run", "")
    )
    assert "steps.stage.outcome == 'success'" in receipt_step["if"]
    assert "steps.stage.outputs.handoff != ''" in receipt_step["if"]
    if workflow_name == "cloud-market-source.yml":
        assert outputs["native_l1"] == "${{ steps.acquire.outputs.native_l1 }}"
        assert "needs.acquire.outputs.native_l1 == 'true'" in env["STAGE_RESULT"]
        assert "'skipped' && 'native'" in env["STAGE_RESULT"]
