from __future__ import annotations

import os
import re
import subprocess
import tomllib
from datetime import timedelta
from pathlib import Path

import pytest
import yaml
from tests.helpers.r2_transfer import _environment, _fake_aws, _fake_repo

from baibai_jobs.publication.lease import DAILY_LEASE_TTL, LEASE_TTL

ROOT = Path(__file__).resolve().parents[3]
WORKFLOWS = ROOT / ".github/workflows"


def _workflow(name: str) -> dict[str, object]:
    loaded = yaml.load((WORKFLOWS / name).read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    assert isinstance(loaded, dict)
    return loaded


def _steps(workflow: dict[str, object], job: str) -> list[dict[str, object]]:
    jobs = workflow["jobs"]
    assert isinstance(jobs, dict)
    selected = jobs[job]
    assert isinstance(selected, dict)
    steps = selected["steps"]
    assert isinstance(steps, list)
    return steps


def test_independent_writers_keep_their_non_cancelling_fifo_queues() -> None:
    daily = _workflow("cloud-daily-batch-current.yml")
    us = _workflow("cloud-us-market-inputs.yml")
    materialize = _workflow("cloud-materialize.yml")
    assert "concurrency" not in us  # Standalone recovery does not enter the JP integration queue.
    fifo = {"queue": "max", "cancel-in-progress": "false"}
    assert daily["concurrency"] == {"group": "common-source-integration", **fifo}
    for job in (daily["jobs"]["us-market"], us["jobs"]["acquire"]):
        assert job["concurrency"] == {"group": "us-market-input-writer", **fifo}
    assert daily["jobs"]["daily"]["concurrency"] == {"group": "cloud-publish", **fifo}
    assert materialize["concurrency"] == daily["jobs"]["daily"]["concurrency"]


def test_us_saved_scopes_are_explicit_manual_and_have_no_alpaca_credentials() -> None:
    workflow = _workflow("cloud-us-market-inputs.yml")
    scope = workflow["on"]["workflow_dispatch"]["inputs"]["scope"]
    assert scope["default"] == "acquire"
    assert scope["options"] == ["acquire", "prepare-saved", "acquire-sec-saved"]
    steps = _steps(workflow, "acquire")
    acquire = next(step for step in steps if step.get("id") == "us-market-inputs")
    saved = next(step for step in steps if "--scope prepare-saved" in step.get("run", ""))
    intake = next(step for step in steps if "--scope acquire-sec-saved" in step.get("run", ""))
    named = next(step for step in steps if step.get("name") == "Collect one requested SEC filing")
    assert (
        "github.event_name == 'schedule' || (inputs.scope == 'acquire' && inputs.research_request == '')"
        in acquire["if"]
    )
    assert (
        "github.event_name == 'workflow_dispatch' && inputs.scope == 'acquire' && inputs.research_request != ''"
        in named["if"]
    )
    assert (
        "github.event_name == 'workflow_dispatch' && inputs.scope == 'prepare-saved'" in saved["if"]
    )
    assert (
        "github.event_name == 'workflow_dispatch' && inputs.scope == 'acquire-sec-saved'"
        in intake["if"]
    )
    assert set(saved["env"]) == {
        "RUN_CREATED_AT",
        "SEC_RESEARCH_REQUEST",
        "R2_ACCOUNT_ID",
        "R2_ACCESS_KEY_ID",
        "R2_SECRET_ACCESS_KEY",
    }
    assert set(named["env"]) == set(intake["env"]) == set(saved["env"])
    assert "APCA_API_KEY_ID" in acquire["env"]


@pytest.mark.parametrize(
    ("workflow_name", "job", "first_read", "last_write", "purpose"),
    [
        ("cloud-daily-batch-current.yml", "daily", "pull", "portfolio-views", "daily"),
        (
            "cloud-materialize.yml",
            "materialize",
            "pull-app",
            "Upload serving objects",
            "materialize",
        ),
    ],
)
def test_publication_lease_surrounds_every_cloud_writer(
    workflow_name: str, job: str, first_read: str, last_write: str, purpose: str
) -> None:
    workflow = _workflow(workflow_name)
    selected = workflow["jobs"][job]
    ttl = DAILY_LEASE_TTL if purpose == "daily" else LEASE_TTL
    assert timedelta(minutes=int(selected["timeout-minutes"])) <= ttl - timedelta(minutes=10)
    steps = _steps(workflow, job)
    names = [step.get("id", step.get("name")) for step in steps]
    assert names.index("lease-acquire") < names.index(first_read)
    assert names.index(last_write) < names.index("lease-release")
    acquire = steps[names.index("lease-acquire")]
    release = steps[names.index("lease-release")]
    assert f"--purpose {purpose}" in acquire["run"]
    assert '--handle "$RUNNER_TEMP/publication-lease-handle.json"' in acquire["run"]
    assert "acquired == 'true'" in release["if"]
    assert "always()" in release["if"]
    assert "continue-on-error" not in release
    for step in (acquire, release):
        assert {"R2_ACCOUNT_ID", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY"} <= set(step["env"])


def test_worker_deploy_token_is_limited_to_verified_main_push_or_dispatch() -> None:
    """Check the declared Wrangler entry point and gate without executing a deployment."""
    grants = []
    for path in WORKFLOWS.glob("*.y*ml"):
        workflow = _workflow(path.name)
        for job_id, job in workflow["jobs"].items():
            for scope in (workflow, job, *job.get("steps", [])):
                if "CLOUDFLARE_API_TOKEN" in scope.get("env", {}):
                    assert scope.get("working-directory") == "web/edge"
                    command = scope.get("run", "").strip(" \t\n")
                    assert re.fullmatch(r"npx[ \t]+wrangler[ \t]+deploy", command)
                    guard = scope["if"].removeprefix("${{").removesuffix("}}")
                    grants.append((path.name, job_id, {term.strip() for term in guard.split("&&")}))
    assert grants == [
        (
            "web.yml",
            "quality",
            {
                "success()",
                "env.PRODUCTION == 'true'",
                "steps.deploy-target.outputs.current == 'true'",
            },
        )
    ]

    web = _workflow("web.yml")
    assert web["env"]["PRODUCTION"] == (
        "${{ github.ref == 'refs/heads/main' && "
        "(github.event_name == 'push' || github.event_name == 'workflow_dispatch') }}"
    )
    job = web["jobs"]["quality"]
    steps = _steps(web, "quality")
    assert all("PRODUCTION" not in item.get("env", {}) for item in (job, *steps))
    verify = next(step for step in steps if step.get("id") == "deploy-target")
    assert verify["if"] == "${{ env.PRODUCTION == 'true' }}"
    assert steps.index(verify) < next(
        i for i, step in enumerate(steps) if "CLOUDFLARE_API_TOKEN" in step.get("env", {})
    )


def test_every_setup_uv_step_resolves_one_exact_root_version() -> None:
    config = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    required = config["tool"]["uv"]["required-version"]
    setup_steps: list[dict[str, object]] = []
    for path in WORKFLOWS.glob("*.yml"):
        workflow = _workflow(path.name)
        jobs = workflow["jobs"]
        assert isinstance(jobs, dict)
        for job in jobs.values():
            assert isinstance(job, dict)
            for step in job.get("steps", []):
                if str(step.get("uses", "")).startswith("astral-sh/setup-uv@"):
                    setup_steps.append(step)

    assert re.fullmatch(r"==\d+\.\d+\.\d+", required)
    assert setup_steps
    assert all("version" not in step.get("with", {}) for step in setup_steps)


def test_retained_web_reads_only_portfolio_sources_after_core_persistence():
    steps = _steps(_workflow("cloud-materialize.yml"), "materialize")
    commands = "\n".join(str(step.get("run", "")) for step in steps)
    assert "baibai_jobs.publication.portfolio_current" in commands
    assert "pull-portfolio-market" not in commands
    assert "pull-app" in commands
    assert "r2_transfer.sh pull-market" not in commands
    assert "hydrate-portfolio" not in commands
    assert "hydrate-market" not in commands
    assert "pull-machine" not in commands
    assert "pull-runs" not in commands
    assert "upload-portfolio-views" in commands
    assert "publish-serving-tail" not in commands
    daily = _steps(_workflow("cloud-daily-batch-current.yml"), "daily")
    by_id = {step.get("id"): step for step in daily}
    assert by_id["portfolio-views"]["if"] == (
        "${{ !cancelled() && steps.batch.outcome == 'success' }}"
    )
    assert daily.index(by_id["portfolio-views"]) > daily.index(by_id["source-seal"])
    assert [step.get("id") for step in daily if "pull-app" in step.get("run", "")] == [
        "portfolio-views"
    ]
    portfolio_run = by_id["portfolio-views"]["run"]
    assert portfolio_run.index("pull-app") < portfolio_run.index("baibai_web.materialize")
    assert portfolio_run.index("baibai_web.materialize") < portfolio_run.index(
        "upload-portfolio-views"
    )
    assert "pull-machine" in by_id["pull"]["run"]
    assert "baibai_web" not in by_id["batch"]["run"]
    assert "baibai_web" not in by_id["source-seal"]["run"]


def test_shared_transfer_callers_pass_the_acquired_publication_handle():
    daily = _steps(_workflow("cloud-daily-batch-current.yml"), "daily")
    materialize = _steps(_workflow("cloud-materialize.yml"), "materialize")
    callers = [
        step
        for step in [*daily, *materialize]
        if "r2_transfer.sh pull-machine --daily-preflight" in step.get("run", "")
        or "r2_transfer.sh hydrate-market-for-daily" in step.get("run", "")
        or "r2_transfer.sh upload-portfolio-views" in step.get("run", "")
    ]
    assert len(callers) == 4
    for step in callers:
        assert step["env"]["PUBLICATION_LEASE_HANDLE"] == (
            "${{ runner.temp }}/publication-lease-handle.json"
        )


def test_materialize_keeps_verified_application_independent_of_market_failure():
    steps = _steps(_workflow("cloud-materialize.yml"), "materialize")
    by_id = {step.get("id"): step for step in steps}
    app, materialize = (by_id[name] for name in ("pull-app", "materialize"))
    upload = next(step for step in steps if step.get("name") == "Upload serving objects")
    failure = next(
        step
        for step in steps
        if step.get("name") == "Report retained portfolio market read failure"
    )
    ordered = [
        steps.index(step) for step in (app, materialize, upload, failure, by_id["lease-release"])
    ]
    assert ordered == sorted(ordered)
    assert "jobs/scripts/r2_transfer.sh pull-app" in app["run"]
    assert materialize["if"] == (
        "${{ !cancelled() && steps.lease-acquire.outputs.acquired == 'true' "
        "&& steps.pull-app.outcome == 'success' }}"
    )
    assert "continue-on-error" not in materialize
    assert "baibai_jobs.publication.portfolio_current" in materialize["run"]
    assert (
        failure["if"]
        == "${{ !cancelled() && steps.materialize.outputs.market_outcome == 'failure' }}"
    )
    assert failure["run"].strip() == "exit 1"
    current_revision = by_id["current-revision"]
    assert upload["env"]["GH_TOKEN"] == current_revision["env"]["GH_TOKEN"] == "${{ github.token }}"
    checkout = next(step for step in steps if step.get("uses", "").startswith("actions/checkout@"))
    acquire = by_id["lease-acquire"]
    assert steps.index(checkout) < steps.index(current_revision) < steps.index(acquire)
    assert "if" not in current_revision
    assert "continue-on-error" not in current_revision
    assert upload["if"] == "${{ !cancelled() && steps.materialize.outcome == 'success' }}"


@pytest.mark.parametrize(("main_is_current", "api_exit"), [(True, 0), (False, 0), (True, 1)])
def test_materialize_checks_main_before_acquiring_the_lease(tmp_path, main_is_current, api_exit):
    steps = _steps(_workflow("cloud-materialize.yml"), "materialize")
    script = next(step["run"] for step in steps if step.get("id") == "current-revision")
    checked_out = "a" * 40
    current = checked_out if main_is_current else "b" * 40
    # Exercise the actual workflow shell, not a second implementation.
    stubs = f"""
git() {{ [[ "$*" == 'rev-parse HEAD' ]] || return 99; echo {checked_out}; }}
gh() {{
  [[ "$*" == "api --method GET repos/koumatsumoto/baibai-loop/git/ref/heads/main --jq .object.sha" ]] || return 99
  echo {current}
  return {api_exit}
}}
"""
    result = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", stubs + script],
        cwd=tmp_path,
        env={**os.environ, "GITHUB_REPOSITORY": "koumatsumoto/baibai-loop"},
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == (0 if main_is_current and not api_exit else 1)
    if not main_is_current:
        assert "regenerate views from the current main" in result.stderr


@pytest.mark.parametrize("advanced", [False, True])
def test_materialize_rechecks_main_at_transfer_start(tmp_path, advanced):
    steps = _steps(_workflow("cloud-materialize.yml"), "materialize")
    precheck = next(s for s in steps if s.get("id") == "current-revision")
    upload = next(s for s in steps if s.get("name") == "Upload serving objects")
    root = _fake_repo(tmp_path)
    binaries, calls = _fake_aws(tmp_path)
    sha = "a" * 40
    env = {
        **_environment(binaries, calls),
        "GITHUB_ACTIONS": "true",
        "GITHUB_REPOSITORY": "owner/repo",
        "GITHUB_SHA": sha,
        "RUNNER_TEMP": str(tmp_path),
    }
    for binary, variable in (("git", "GITHUB_SHA"), ("gh", "VISIBLE_MAIN")):
        stub = binaries / binary
        stub.write_text(f'#!/bin/sh\necho "${variable}"\n')
        stub.chmod(0o755)
    views = tmp_path / "serving/views"
    views.mkdir(parents=True)
    (views / "portfolio-dashboard.json").write_text('{"synthetic": true}')

    def run(step, main):
        return subprocess.run(
            ["bash", "-euo", "pipefail", "-c", step["run"]],
            cwd=root,
            env={**env, "VISIBLE_MAIN": main},
            capture_output=True,
            text=True,
            check=False,
        )

    assert run(precheck, sha).returncode == 0
    result = run(upload, "b" * 40 if advanced else sha)
    commands = calls.read_text().splitlines() if calls.exists() else []
    assert result.stdout == result.stderr == ""
    assert (tmp_path / "materialize-upload-private.log").stat().st_mode & 0o777 == 0o600
    assert sum(command.startswith("s3 cp ") for command in commands) == (0 if advanced else 1)
    assert result.returncode == (1 if advanced else 0)


@pytest.mark.parametrize("materialize_exit", [0, 1, 3, 41])
def test_standalone_operation_marks_only_completed_app_fallback_uploadable(
    tmp_path, materialize_exit
):
    steps = _steps(_workflow("cloud-materialize.yml"), "materialize")
    step = next(step for step in steps if step.get("id") == "materialize")
    output = tmp_path / "step-output"
    stubs = """
uv() {
    [[ "$*" == "run python -m baibai_jobs.publication.portfolio_current --output-dir $RUNNER_TEMP/serving --scratch $RUNNER_TEMP" ]] || return 98
    echo "synthetic-private-diagnostic"
    return "$MATERIALIZE_EXIT"
}
"""
    result = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", stubs + step["run"]],
        cwd=tmp_path,
        env={
            **os.environ,
            "RUNNER_TEMP": str(tmp_path),
            "GITHUB_OUTPUT": str(output),
            "MATERIALIZE_EXIT": str(materialize_exit),
        },
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == (0 if materialize_exit == 3 else materialize_exit)
    assert result.stdout == result.stderr == ""
    assert (tmp_path / "materialize-private.log").read_text() == "synthetic-private-diagnostic\n"
    if materialize_exit in (0, 3):
        assert output.read_text() == (
            "market_outcome=success\n" if materialize_exit == 0 else "market_outcome=failure\n"
        )
    else:
        assert not output.exists()


def test_standalone_materialize_job_runs_only_on_main() -> None:
    workflow = _workflow("cloud-materialize.yml")
    assert workflow["jobs"]["materialize"]["if"] == "${{ github.ref == 'refs/heads/main' }}"


@pytest.mark.parametrize("transfer_exit", [0, 31])
def test_manual_display_uses_only_current_and_preserves_transfer_outcome(tmp_path, transfer_exit):
    workflow = _workflow("cloud-materialize.yml")
    assert set(workflow["on"]) == {"workflow_dispatch", "workflow_call"}
    assert not workflow["on"]["workflow_call"]
    view = workflow["on"]["workflow_dispatch"]["inputs"]["view"]
    assert view["default"] == "portfolio"
    assert view["options"] == ["portfolio", "world"]
    steps = _steps(workflow, "materialize")
    assert "machine_bundle" not in str(steps)
    by_id = {step.get("id", step.get("name")): step for step in steps}
    assert steps.index(by_id["lease-acquire"]) < steps.index(by_id["materialize"])
    assert by_id["pull-app"]["if"] == "${{ inputs.view != 'world' }}"
    world = by_id["Publish independent world view"]
    assert "inputs.view == 'world'" in world["if"]
    assert "baibai-jobs world-view publish" in world["run"]
    assert "pull-app" not in world["run"]
    assert steps.index(world) < steps.index(by_id["lease-release"])
    scripts = tmp_path / "jobs/scripts"
    scripts.mkdir(parents=True)
    transfer = scripts / "r2_transfer.sh"
    transfer.write_text(f'#!/bin/sh\nprintf "%s\n" "$@" >> calls\nexit {transfer_exit}\n')
    transfer.chmod(0o755)
    for id_, expected in (
        ("Upload serving objects", ["upload-portfolio-views", str(tmp_path / "serving")]),
    ):
        result = subprocess.run(
            ["bash", "-euo", "pipefail", "-c", by_id[id_]["run"]],
            cwd=tmp_path,
            env={**os.environ, "RUNNER_TEMP": str(tmp_path)},
            check=False,
        )
        assert result.returncode == transfer_exit
        calls = tmp_path / "calls"
        assert calls.read_text().splitlines() == expected
        calls.unlink()
