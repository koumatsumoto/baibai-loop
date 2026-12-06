"""現行writerの入口と排他。終了した旧Actionsの一覧は参照しない。"""

import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[3]
MAIN = (
    "koumatsumoto/baibai-loop/.github/workflows/cloud-economic-sources-current.yml@refs/heads/main"
)


def _workflow(name):
    return yaml.load(
        (ROOT / ".github" / "workflows" / f"{name}.yml").read_text(), Loader=yaml.BaseLoader
    )


@pytest.mark.parametrize(
    "name",
    [
        "cloud-article-sources",
        "cloud-article-sources-current",
        "cloud-daily-batch",
        "cloud-economic-source",
        "cloud-economic-sources",
    ],
)
def test_retired_workflow_keeps_no_trigger_or_writer(name):
    workflow = _workflow(name)
    assert set(workflow["on"]) == {"workflow_call"}
    assert workflow["permissions"] == {}
    assert set(workflow["jobs"]) == {"retired"}
    assert workflow["jobs"]["retired"]["if"] == "${{ false }}"
    assert "secrets" not in str(workflow)


def test_private_sources_follow_plan_and_only_the_current_main_caller():
    parent = _workflow("cloud-economic-sources-current")
    plan = parent["jobs"]["plan"]
    assert set(parent["on"]) == {"schedule", "workflow_dispatch"}
    assert "needs" not in plan
    assert set(parent["jobs"]) == {"plan", "source", "notify-plan-failure"}
    source = parent["jobs"]["source"]
    assert source["needs"] == "plan"
    assert "if" not in source  # Matrix expansions require the plan's default success.
    assert source["strategy"]["matrix"]["include"] == "${{ fromJSON(needs.plan.outputs.groups) }}"
    child = _workflow("cloud-economic-source-current")
    assert child["jobs"]["acquire"]["if"] == "${{ github.workflow_ref == '" + MAIN + "' }}"
    assert set(child["on"]) == {"workflow_call"}
    assert set(source["with"]) == set(child["on"]["workflow_call"]["inputs"])
    report = parent["jobs"]["notify-plan-failure"]
    assert report["needs"] == "plan"
    assert "needs.plan.result == 'failure' || needs.plan.result == 'cancelled'" in report["if"]


@pytest.mark.parametrize(
    ("workflow", "job", "step", "group", "module", "command"),
    [
        ("cloud-daily-batch-current", "daily", "lease-acquire", "", "publication.lease", "acquire"),
        (
            "cloud-economic-source-current",
            "acquire",
            "stage",
            "fred_csv",
            "integration.economic_handoff",
            "stage-fred",
        ),
        (
            "cloud-economic-source-current",
            "acquire",
            "stage",
            "estat",
            "integration.economic_handoff",
            "stage",
        ),
    ],
)
@pytest.mark.parametrize("result", [0, 41])
def test_actual_steps_run_once_without_old_run_inventory_and_preserve_failure(
    tmp_path, workflow, job, step, group, module, command, result
):
    owner = _workflow(workflow)["jobs"][job]
    shell = next(row["run"] for row in owner["steps"] if row.get("id") == step)
    stub = tmp_path / "uv"
    stub.write_text('#!/bin/sh\nprintf "%s\\n" "$*"\nexit "$EXIT_CODE"\n')
    stub.chmod(0o755)
    run = subprocess.run(
        ["/bin/bash", "-eu", "-c", shell],
        env={
            "PATH": str(tmp_path),
            "EXIT_CODE": str(result),
            "RUNNER_TEMP": str(tmp_path),
            "GROUP": group,
            "SOURCE_ID": "fixture",
            "STAGE_ID": f"{group}-2026-12-06-1-2",
        },
        text=True,
        capture_output=True,
        check=False,
    )
    assert run.returncode == result, run.stderr
    calls = run.stdout.splitlines()
    assert len(calls) == 1
    assert calls[0].startswith(f"run python -m baibai_jobs.{module} {command} ")
    if command == "acquire":
        assert calls[0].endswith(
            f"--purpose daily --handle {tmp_path}/publication-lease-handle.json"
        )
    else:
        assert f"--stage-id {group}-2026-12-06-1-2" in calls[0]
