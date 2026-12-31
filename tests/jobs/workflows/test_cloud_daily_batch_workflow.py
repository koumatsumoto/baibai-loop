"""共通統合はモデルとlake releaseを固定して公開し、Web生成に成功条件を委ねない。"""

import os
import sqlite3
import subprocess
from contextlib import closing
from datetime import timedelta
from pathlib import Path

import pytest
import yaml

from baibai_jobs.observability.watchdog import RESULT_STEP_PREFIX
from baibai_jobs.publication.lease import DAILY_LEASE_TTL

ROOT = Path(__file__).resolve().parents[3]
WORKFLOW_PATH = ROOT / ".github" / "workflows" / "cloud-daily-batch-current.yml"


@pytest.fixture(scope="module")
def workflow():
    return yaml.load(WORKFLOW_PATH.read_text(), Loader=yaml.BaseLoader)


@pytest.fixture(scope="module")
def us_workflow():
    path = WORKFLOW_PATH.with_name("cloud-us-market-inputs.yml")
    return yaml.load(path.read_text(), Loader=yaml.BaseLoader)


@pytest.fixture(scope="module")
def steps(workflow):
    return workflow["jobs"]["daily"]["steps"]


@pytest.fixture(scope="module")
def by_id(steps):
    return {step["id"]: step for step in steps if "id" in step}


def test_common_integration_runs_without_acquisition(workflow):
    job = workflow["jobs"]["daily"]
    assert int(job["timeout-minutes"]) == 210
    assert timedelta(minutes=int(job["timeout-minutes"])) == DAILY_LEASE_TTL - timedelta(minutes=10)
    assert "needs" not in job
    for secret in ("JQUANTS_API_KEY", "EDINET_API_KEY", "ESTAT_APP_ID"):
        assert secret not in str(job)
    for source in ("MASTER", "CALENDAR", "PRICE", "FINANCIAL"):
        assert f"BAIBAI_{source}_NATIVE" not in str(workflow)


def test_core_order_and_source_receipts_survive_without_web(steps, by_id):
    ids = [step.get("id") for step in steps]
    for first, second in (
        ("validate-input", "setup"),
        ("hydrate", "source-integration"),
        ("source-integration", "listing-master"),
        ("listing-master", "batch"),
        ("batch", "source-seal"),
        ("source-seal", "source-check"),
    ):
        assert ids.index(first) < ids.index(second)
    assert "uv run baibai-jobs model-integration" in by_id["batch"]["run"]
    assert "--lease-handle" in by_id["batch"]["run"]
    assert '--integration-report "$RUNNER_TEMP/integration/applied.json"' in by_id["batch"]["run"]
    assert not {"publish-lake", "upload-stores", "publish-serving"} & by_id.keys()
    assert by_id["source-seal"]["if"] == ("${{ always() && steps.batch.outcome == 'success' }}")
    assert '--daily-readback-notice "$RUNNER_TEMP/batch-notice.json"' in by_id["source-seal"]["run"]
    assert "--daily-mirror stores" in by_id["source-seal"]["run"]
    check = by_id["source-check"]
    assert "steps.source-seal.outcome == 'success'" in check["if"]
    assert "continue-on-error" not in check
    assert 'integration.sources check --directory "$RUNNER_TEMP/integration"' in check["run"]


def test_optional_edinet_acceptance_is_before_any_model_publication(workflow, steps, by_id):
    declaration = workflow["on"]["workflow_dispatch"]["inputs"]["edinet_metrics_acceptance"]
    assert declaration["type"] == "string"
    assert declaration["required"] == "false"
    gate = by_id["edinet-metrics-acceptance"]
    assert (
        by_id["source-integration"]["env"]["EDINET_METRICS_ACCEPTANCE"]
        == gate["env"]["EDINET_METRICS_ACCEPTANCE"]
    )
    assert gate["if"] == "${{ inputs.edinet_metrics_acceptance != '' }}"
    ids = [step.get("id") for step in steps]
    assert (
        ids.index("source-integration")
        < ids.index("edinet-metrics-acceptance")
        < ids.index("batch")
    )
    assert "continue-on-error" not in gate
    assert gate["env"]["R2_STOP_ON_REJECTION"] == "1"
    assert gate["run"].index("integration.sources check") < gate["run"].index(
        "integration.edinet_metric_acceptance"
    )
    assert "${{ inputs." not in gate["run"]
    assert '"$RUNNER_TEMP/integration/applied.json"' in gate["run"]
    assert "if" not in by_id["batch"]  # GitHub's normal success condition, never always().


def test_ordinary_daily_applies_current_sources_without_edinet_migration_review(
    workflow, steps, by_id
):
    assert set(workflow["on"]["workflow_dispatch"]["inputs"]) == {
        "scope",
        "edinet_metrics_acceptance",
    }
    ids = [step.get("id") for step in steps]
    assert (
        ids.index("lease-acquire")
        < ids.index("pull")
        < ids.index("hydrate")
        < ids.index("source-integration")
        < ids.index("edinet-metrics-acceptance")
        < ids.index("batch")
    )
    assert [
        step["id"]
        for step in steps
        if "integration.edinet_metric_acceptance" in step.get("run", "")
    ] == ["edinet-metrics-acceptance"]
    assert "if" not in by_id["source-integration"]


def test_current_daily_has_no_article_replay_entrypoint(workflow, by_id):
    assert "article_semantic_recovery" not in workflow["on"]["workflow_dispatch"]["inputs"]
    assert "article-semantic-recovery" not in by_id
    assert "article-semantic-readback" not in by_id
    assert "article_semantic_recovery" not in str(workflow)
    assert "--article-semantic-" not in str(workflow)
    assert "source-inputs" not in by_id  # Only retired article planning used it.
    assert "integration.sources inputs" not in str(workflow)


@pytest.mark.parametrize(
    ("source_exit", "acceptance_exit", "calls"), [(41, 0, 1), (0, 42, 2), (0, 0, 2)]
)
def test_acceptance_phase_does_not_continue_after_a_failed_check(
    tmp_path, by_id, source_exit, acceptance_exit, calls
):
    binary = tmp_path / "bin"
    binary.mkdir()
    uv = binary / "uv"
    uv.write_text(
        '#!/bin/sh\nprintf "%s\\n" "$*" >> "$RUNNER_TEMP/calls"\n'
        f'case "$*" in *integration.sources*) exit {source_exit};; *) exit {acceptance_exit};; esac\n'
    )
    uv.chmod(0o755)
    completed = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", by_id["edinet-metrics-acceptance"]["run"]],
        env={
            **os.environ,
            "PATH": str(binary) + os.pathsep + os.environ["PATH"],
            "RUNNER_TEMP": str(tmp_path),
            "EDINET_METRICS_ACCEPTANCE": '{"quoted":"$(exit 99)"}',
        },
        capture_output=True,
        check=False,
    )
    assert completed.returncode == (source_exit or acceptance_exit)
    assert len((tmp_path / "calls").read_text().splitlines()) == calls
    assert (tmp_path / "edinet-metrics-acceptance.json").read_text() == '{"quoted":"$(exit 99)"}'


def test_notifications_and_credentials_remain_scoped(steps, by_id):
    notify = by_id["notify"]
    assert notify["if"] == "${{ always() }}"
    assert notify["continue-on-error"] == "true"
    assert "--publish-serving-outcome" not in notify["run"]
    for obsolete in ("--publish-lake-outcome", "--upload-stores-outcome"):
        assert obsolete not in notify["run"]
    assert "${{ inputs." not in notify["run"]
    for step in steps:
        if step.get("id") != "notify":
            assert "DISCORD_WEBHOOK_URL" not in str(step)
        assert "cancelled()" not in step.get("run", "")
        if step.get("id") in ("setup", "sync", "validate-input"):
            assert "R2_SECRET_ACCESS_KEY" not in str(step)
    assert (
        notify["name"] == RESULT_STEP_PREFIX + "${{ steps.source-plan.outputs.asof || 'unknown' }}"
    )


def test_named_daily_steps_reach_the_notifier_in_execution_order(by_id):
    from baibai_jobs.observability.discord import STEP_ORDER

    tracked = {
        step: "machine-publication" if step == "batch" else step
        for step in by_id
        if step not in {"cancellation", "notify"}
    }
    assert tuple(tracked.values()) == STEP_ORDER
    for step, label in tracked.items():
        assert f'--{label}-outcome "${{{{ steps.{step}.outcome }}}}"' in by_id["notify"]["run"]


@pytest.mark.parametrize("exit_code", [0, 1, 2, 127])
def test_failed_machine_publication_never_reports_ready_or_starts_another_process(
    tmp_path, by_id, exit_code
):
    binary = tmp_path / "bin"
    binary.mkdir()
    uv = binary / "uv"
    uv.write_text(f'#!/bin/sh\nprintf "%s\n" "$*" >> "$RUNNER_TEMP/calls"\nexit {exit_code}\n')
    uv.chmod(0o755)
    output = tmp_path / "outputs"
    result = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", by_id["batch"]["run"]],
        cwd=tmp_path,
        env={
            **os.environ,
            "PATH": str(binary) + os.pathsep + os.environ["PATH"],
            "RUNNER_TEMP": str(tmp_path),
            "GITHUB_OUTPUT": str(output),
            "INTEGRATION_ASOF": "2026-10-25",
            "LISTING_MASTER_AVAILABLE": "false",
        },
        capture_output=True,
        check=False,
    )
    assert result.returncode == exit_code
    calls = (tmp_path / "calls").read_text().splitlines()
    assert len(calls) == 1
    assert calls[0].startswith("run baibai-jobs model-integration ")
    assert "--daily-origin" in calls[0]
    assert "--listing-master-unavailable" in calls[0]
    values = dict(line.split("=", 1) for line in output.read_text().splitlines())
    assert values == {"exit_code": str(exit_code)}


@pytest.mark.parametrize("pin_exit", [0, 1, 3, 41])
def test_daily_l2_and_web_share_one_optional_listing_pin(tmp_path, by_id, pin_exit):
    runner = tmp_path / "runner temp"
    runner.mkdir()
    path = runner / "current-listing-master.json"
    if pin_exit == 3:
        # Even a stray file cannot become a fallback when pinning failed to
        # establish the current source for this execution.
        path.write_bytes(b"not this run's checked input")
    binary = tmp_path / "bin"
    binary.mkdir()
    uv = binary / "uv"
    uv.write_text(
        """#!/usr/bin/env python3
import os
import sys
from pathlib import Path

args = sys.argv[1:]
runner = Path(os.environ["RUNNER_TEMP"])
pin = runner / "current-listing-master.json"
if args[1:4] == ["python", "-m", "baibai_jobs.integration.listing_master_current"]:
    phase = "pin"
    assert Path(args[args.index("--output") + 1]) == pin
else:
    phase = "l2" if args[1:3] == ["baibai-jobs", "model-integration"] else "web"
    if os.environ["PIN_EXIT"] == "0":
        assert Path(args[args.index("--current-listing-master") + 1]) == pin
        assert pin.read_bytes() == b"same listing input"
        assert "--listing-master-unavailable" not in args
    else:
        assert "--current-listing-master" not in args
        assert ("--listing-master-unavailable" in args) == (phase == "l2")
    if phase == "web":
        assert args[1:4] == ["python", "-m", "baibai_web.materialize"]
with (runner / "calls").open("a") as log:
    print(phase, file=log)
if phase == "pin":
    if exit_code := int(os.environ["PIN_EXIT"]):
        raise SystemExit(exit_code)
    with pin.open("xb") as output:
        output.write(b"same listing input")
"""
    )
    uv.chmod(0o755)
    scripts = tmp_path / "jobs/scripts"
    scripts.mkdir(parents=True)
    transfer = scripts / "r2_transfer.sh"
    transfer.write_text('#!/bin/sh\nprintf "%s\n" "$1" >> "$RUNNER_TEMP/calls"\n')
    transfer.chmod(0o755)
    env = {
        **os.environ,
        "PATH": str(binary) + os.pathsep + os.environ["PATH"],
        "RUNNER_TEMP": str(runner),
        "GITHUB_OUTPUT": str(tmp_path / "output"),
        "INTEGRATION_ASOF": "2026-11-27",
        "PIN_EXIT": str(pin_exit),
    }
    for phase in ("listing-master", "batch", "portfolio-views"):
        completed = subprocess.run(
            ["bash", "-euo", "pipefail", "-c", by_id[phase]["run"]],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            check=False,
        )
        if completed.returncode:
            break
        if phase == "listing-master":
            assert (b"::warning::" in completed.stdout) == (pin_exit == 3)
            output = (tmp_path / "output").read_text()
            assert output == ("available=false\n" if pin_exit == 3 else "available=true\n")
            env["LISTING_MASTER_AVAILABLE"] = output.strip().removeprefix("available=")
    stopped = pin_exit not in (0, 3)
    assert completed.returncode == (pin_exit if stopped else 0)
    assert (runner / "calls").read_text().splitlines() == (
        ["pin"] if stopped else ["pin", "l2", "pull-app", "web", "upload-portfolio-views"]
    )


def test_listing_pin_status_remains_part_of_github_success_gate(by_id):
    pin = by_id["listing-master"]
    assert "if" not in pin
    assert "continue-on-error" not in pin
    assert pin["env"]["R2_STOP_ON_REJECTION"] == "1"
    assert "if" not in by_id["batch"]  # Genuine R2 failures still stop publication.
    for phase in ("batch", "portfolio-views"):
        assert by_id[phase]["env"]["LISTING_MASTER_AVAILABLE"] == (
            "${{ steps.listing-master.outputs.available }}"
        )


@pytest.mark.parametrize("available", [None, "", "unknown"])
def test_batch_never_assumes_a_missing_or_invalid_listing_pin_outcome(tmp_path, by_id, available):
    binary = tmp_path / "bin"
    binary.mkdir()
    uv = binary / "uv"
    uv.write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> "$RUNNER_TEMP/calls"\n')
    uv.chmod(0o755)
    env = {
        **os.environ,
        "PATH": str(binary) + os.pathsep + os.environ["PATH"],
        "RUNNER_TEMP": str(tmp_path),
        "GITHUB_OUTPUT": str(tmp_path / "output"),
        "INTEGRATION_ASOF": "2026-10-25",
    }
    env.pop("LISTING_MASTER_AVAILABLE", None)
    if available is not None:
        env["LISTING_MASTER_AVAILABLE"] = available
    result = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", by_id["batch"]["run"]],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        check=False,
    )
    assert result.returncode != 0
    assert not (tmp_path / "calls").exists()


def test_main_dispatch_only_offers_scope_and_edinet_cutover(workflow, by_id):
    inputs = workflow["on"]["workflow_dispatch"]["inputs"]
    assert set(inputs) == {
        "edinet_metrics_acceptance",
        "scope",
    }
    assert "jp-input-probe" not in by_id
    scope = inputs["scope"]
    assert (scope["type"], scope["required"], scope["default"]) == ("choice", "true", "daily")
    assert scope["options"] == ["daily", "saved-inputs", "edinet-v43-cutover"]
    for step in ("validate-input", "batch"):
        assert "--preserve-existing-generations" not in by_id[step]["run"]


def test_invalid_date_never_emits_workflow_outputs(tmp_path, steps, by_id):
    validate = by_id["validate-input"]
    assert all("secrets." not in str(step) for step in steps[: steps.index(validate) + 1])
    output = tmp_path / "outputs"
    value = '{"as_of":"2026-11-24\\nasof=2099-01-01"}'
    result = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", validate["run"]],
        env={
            **os.environ,
            "EDINET_METRICS_ACCEPTANCE": value,
            "GITHUB_EVENT_NAME": "workflow_dispatch",
            "PYTHONPATH": str(ROOT / "jobs/src"),
            "GITHUB_OUTPUT": str(output),
        },
        capture_output=True,
        check=False,
    )
    assert result.returncode == 2
    assert value.encode() not in result.stderr
    assert not output.exists()


def test_integration_date_uses_original_run_and_manual_clock(by_id, tmp_path):
    from datetime import UTC, date, datetime

    from baibai_jobs.schedule import integration_target_date

    original = datetime(2026, 10, 23, 13, 43, tzinfo=UTC)
    assert integration_target_date(original, scheduled=True) == date(2026, 10, 23)
    morning = datetime(2026, 10, 24, 0, 1, tzinfo=UTC)
    assert integration_target_date(morning, scheduled=False) == date(2026, 10, 24)
    assert integration_target_date(morning, scheduled=True) == date(2026, 10, 23)

    # An explicit JP date does not consult run metadata or the machine clock.
    assert by_id["clock"]["if"] == "${{ steps.validate-input.outputs.asof == '' }}"
    plan = by_id["source-plan"]
    assert plan["env"]["MANUAL_ASOF"] == "${{ steps.validate-input.outputs.asof }}"
    output = tmp_path / "outputs"
    subprocess.run(
        ["bash", "-euo", "pipefail", "-c", plan["run"]],
        env={"MANUAL_ASOF": "2026-10-22", "GITHUB_OUTPUT": str(output)},
        check=True,
    )
    assert output.read_text() == "asof=2026-10-22\n"


def test_economic_l1_follows_machine_admission_but_is_independent_of_hydration(steps, by_id):
    ids = [step.get("id") for step in steps]
    assert ids.index("lease-acquire") < ids.index("pull") < ids.index("economic-l1")
    assert "jobs/scripts/r2_transfer.sh pull-machine --daily-preflight" in by_id["pull"]["run"]
    assert by_id["economic-l1"]["env"]["ASOF"] == "${{ steps.pull.outputs.asof }}"
    assert by_id["source-integration"]["env"]["ASOF"] == "${{ steps.pull.outputs.asof }}"
    assert by_id["batch"]["env"]["INTEGRATION_ASOF"] == "${{ steps.pull.outputs.asof }}"
    assert "publication-lease-handle.json" in by_id["pull"]["env"]["PUBLICATION_LEASE_HANDLE"]
    assert "if" not in by_id["pull"]
    assert "continue-on-error" not in by_id["pull"]
    assert "if" not in by_id["economic-l1"]  # Normal success only, not an always() publisher.
    for later in ("market-plan", "hydrate", "source-integration", "batch"):
        assert ids.index("economic-l1") < ids.index(later)
    hydrate = by_id["hydrate"]
    assert ids.index("market-plan") < ids.index("hydrate") < ids.index("source-integration")
    assert "else\n  jobs/scripts/r2_transfer.sh hydrate-market-for-daily\nfi" in hydrate["run"]
    assert (
        hydrate["env"]["PUBLICATION_LEASE_HANDLE"]
        == (by_id["pull"]["env"]["PUBLICATION_LEASE_HANDLE"])
    )
    assert "if" not in hydrate
    assert "continue-on-error" not in hydrate
    assert "economic_sources" in by_id["economic-l1"]["run"]
    assert "--lease-handle" in by_id["economic-l1"]["run"]
    assert "continue-on-error" not in by_id["economic-l1"]
    assert "pull-indicators" not in by_id["source-seal"]["run"]
    assert "--economic-report-path" in by_id["notify"]["run"]
    assert "--economic-l1-outcome" in by_id["notify"]["run"]


def _admits(
    condition,
    *,
    event,
    ref,
    scope="",
    research_request="",
    repository="koumatsumoto/baibai-loop",
):
    # These routing guards only use string equality, AND, OR and parentheses.
    # Bind context as values; a changed or unknown expression must not silently pass.
    predicate = condition.removeprefix("${{").removesuffix("}}")
    values = {
        "repository": repository,
        "ref": ref,
        "event_name": event,
        "scope": scope,
        "research_request": research_request,
    }
    for field in (
        "github.repository",
        "github.ref",
        "github.event_name",
        "inputs.scope",
        "inputs.research_request",
    ):
        name = field.split(".")[1]
        predicate = predicate.replace(field, f"(:{name} COLLATE NOCASE)")
    predicate = predicate.replace("&&", " AND ").replace("||", " OR ")
    with closing(sqlite3.connect(":memory:")) as db:
        return bool(db.execute("SELECT " + predicate, values).fetchone()[0])


@pytest.mark.parametrize(
    ("event", "scope", "ref", "integration", "us"),
    [
        ("schedule", "", "refs/heads/main", True, False),
        ("workflow_dispatch", None, "refs/heads/main", True, True),
        ("workflow_dispatch", "saved-inputs", "refs/heads/main", True, False),
        ("workflow_dispatch", "edinet-v43-cutover", "refs/heads/main", True, False),
        ("workflow_dispatch", "edinet-v43-cutover", "refs/heads/topic", False, False),
        ("schedule", "edinet-v43-cutover", "refs/heads/main", True, False),
        ("workflow_dispatch", "receipt-storage-cutover", "refs/heads/main", False, False),
        ("workflow_dispatch", "unknown", "refs/heads/main", False, False),
        ("workflow_dispatch", "daily", "refs/heads/topic", False, False),
        ("workflow_dispatch", "saved-inputs", "refs/heads/topic", False, False),
        ("pull_request", "daily", "refs/heads/main", False, False),
    ],
)
def test_daily_routes_the_actual_trigger_without_waiting_for_us(
    workflow, event, scope, ref, integration, us
):
    if scope is None:  # The operator presses Run workflow without changing the form.
        scope = workflow["on"]["workflow_dispatch"]["inputs"]["scope"]["default"]
    jobs = workflow["jobs"]
    assert _admits(jobs["daily"]["if"], event=event, ref=ref, scope=scope) is integration
    assert not _admits(
        jobs["daily"]["if"], event=event, ref=ref, scope=scope, repository="fork/example"
    )
    assert _admits(jobs["us-market"]["if"], event=event, ref=ref, scope=scope) is us
    assert "needs" not in jobs["daily"]
    assert "retirement" not in jobs
    assert "needs" not in jobs["us-market"]


@pytest.mark.parametrize(
    ("event", "ref", "repository", "allowed"),
    [
        ("schedule", "refs/heads/main", "koumatsumoto/baibai-loop", True),
        ("workflow_dispatch", "refs/heads/main", "koumatsumoto/baibai-loop", True),
        ("workflow_dispatch", "refs/heads/topic", "koumatsumoto/baibai-loop", False),
        ("workflow_dispatch", "refs/tags/main", "koumatsumoto/baibai-loop", False),
        ("workflow_dispatch", "refs/heads/main", "fork/example", False),
        ("pull_request", "refs/heads/main", "koumatsumoto/baibai-loop", False),
    ],
)
def test_economic_plan_starts_only_for_the_current_main_entry(event, ref, repository, allowed):
    path = WORKFLOW_PATH.with_name("cloud-economic-sources-current.yml")
    plan = yaml.load(path.read_text(), Loader=yaml.BaseLoader)["jobs"]["plan"]
    assert _admits(plan["if"], event=event, ref=ref, repository=repository) is allowed


def test_only_standalone_us_recovery_accepts_a_private_research_reference(us_workflow, workflow):
    assert set(us_workflow["on"]["workflow_dispatch"]["inputs"]) == {"scope", "research_request"}
    assert (
        us_workflow["on"]["workflow_dispatch"]["inputs"]["research_request"]["required"] == "false"
    )
    job = us_workflow["jobs"]["acquire"]
    step = next(step for step in job["steps"] if step.get("id") == "us-market-inputs")
    assert "SEC_RESEARCH_REQUEST" not in step["env"]
    named = next(
        step for step in job["steps"] if step.get("name") == "Collect one requested SEC filing"
    )
    assert named["env"]["SEC_RESEARCH_REQUEST"] == "${{ inputs.research_request }}"
    saved = next(step for step in job["steps"] if "--scope prepare-saved" in step.get("run", ""))
    assert saved["env"]["SEC_RESEARCH_REQUEST"] == "${{ inputs.research_request }}"
    intake = next(
        step for step in job["steps"] if "--scope acquire-sec-saved" in step.get("run", "")
    )
    assert intake["env"]["SEC_RESEARCH_REQUEST"] == "${{ inputs.research_request }}"
    for event, scope, digest, selected in (
        ("schedule", "", "", step),
        ("workflow_dispatch", "acquire", "", step),
        ("workflow_dispatch", "acquire", "digest", named),
        ("workflow_dispatch", "prepare-saved", "", saved),
        ("workflow_dispatch", "prepare-saved", "digest", saved),  # CLI rejects before opening I/O.
        ("workflow_dispatch", "acquire-sec-saved", "", intake),
        ("workflow_dispatch", "acquire-sec-saved", "digest", intake),  # Same CLI rejection.
    ):
        assert [
            candidate
            for candidate in (step, named, saved, intake)
            if _admits(
                candidate["if"],
                event=event,
                ref="refs/heads/main",
                scope=scope,
                research_request=digest,
            )
        ] == [selected]
    assert "SEC_RESEARCH_REQUEST" not in str(workflow)
    assert "research_request" not in workflow["on"]["workflow_dispatch"]["inputs"]
    assert set(us_workflow["jobs"]) == {"acquire"}
    guard = us_workflow["jobs"]["acquire"]["if"]
    assert workflow["on"]["schedule"] == [{"cron": "43 13 * * *"}]
    assert us_workflow["on"]["schedule"] == [{"cron": "43 21 * * *"}]
    assert _admits(guard, event="schedule", ref="refs/heads/main")
    assert not _admits(guard, event="schedule", ref="refs/heads/topic")
    assert not _admits(guard, event="schedule", ref="refs/heads/main", repository="fork/example")
    assert _admits(guard, event="workflow_dispatch", ref="refs/heads/main")
    assert not _admits(guard, event="workflow_dispatch", ref="refs/heads/topic")
    assert not _admits(
        guard, event="workflow_dispatch", ref="refs/heads/main", repository="fork/example"
    )


@pytest.mark.parametrize("entry", ["daily", "standalone"])
def test_only_us_input_steps_receive_their_required_secrets(workflow, us_workflow, entry):
    containing, job = (
        (workflow, workflow["jobs"]["us-market"])
        if entry == "daily"
        else (us_workflow, us_workflow["jobs"]["acquire"])
    )
    assert job["permissions"] == {"contents": "read", "actions": "read"}
    assert "continue-on-error" not in job
    assert all("continue-on-error" not in step for step in job["steps"])
    assert "APCA_" not in str(workflow["jobs"]["daily"])
    assert "SEC_CONTACT_EMAIL" not in str(containing)
    assert "secrets." not in str([containing.get("env", {}), job.get("env", {})])
    r2_secrets = {"R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY"}
    acquisition_secrets = r2_secrets | {"APCA_API_KEY_ID", "APCA_API_SECRET_KEY"}
    saved_steps = [
        step
        for step in job["steps"]
        if any(
            scope in step.get("run", "")
            for scope in ("--scope prepare-saved", "--scope acquire-sec-saved")
        )
    ]
    assert len(saved_steps) == 2 * int(entry == "standalone")
    for step in job["steps"]:
        if step.get("id") == "us-market-inputs":
            expected = acquisition_secrets
        elif step in saved_steps or step.get("name") == "Collect one requested SEC filing":
            expected = r2_secrets
        else:
            assert "secrets." not in str(step)
            continue
        env = step["env"]
        assert {key: value for key, value in env.items() if "secrets." in value} == {
            key: "${{ secrets." + key + " }}" for key in expected
        }
        assert env["R2_ACCOUNT_ID"] == "${{ vars.R2_ACCOUNT_ID }}"


@pytest.mark.parametrize("exit_code", [0, 1])
@pytest.mark.parametrize(
    ("entry", "event"),
    [
        ("standalone", "schedule"),
        ("daily", "workflow_dispatch"),
        ("standalone", "workflow_dispatch"),
    ],
)
def test_us_job_uses_own_clock_without_jp_asof_and_preserves_exit(
    tmp_path, workflow, us_workflow, entry, exit_code, event
):
    job = workflow["jobs"]["us-market"] if entry == "daily" else us_workflow["jobs"]["acquire"]
    steps = {step["id"]: step for step in job["steps"] if "id" in step}
    assert "if" not in steps["clock"]  # A JP override cannot replace the US session clock.
    assert steps["clock"]["env"] == {"GH_TOKEN": "${{ github.token }}"}
    assert steps["clock"]["run"] == "bash jobs/scripts/original-run-clock.sh"
    step = steps["us-market-inputs"]
    assert step["env"]["RUN_CREATED_AT"] == "${{ steps.clock.outputs.created_at }}"
    assert "ASOF" not in str(step)
    script = Path("jobs/scripts/acquire-us-market-inputs.sh")
    assert step["run"].strip() == f"bash {script}"
    (tmp_path / script).parent.mkdir(parents=True)
    (tmp_path / script).write_bytes((ROOT / script).read_bytes())
    uv = tmp_path / "uv"
    uv.write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" > "$RUNNER_TEMP/calls"\nexit {exit_code}\n')
    uv.chmod(0o755)
    origin = "2026-11-28T13:43:00Z"
    result = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", step["run"]],
        cwd=tmp_path,
        env={
            "PATH": str(tmp_path) + os.pathsep + os.environ["PATH"],
            "RUNNER_TEMP": str(tmp_path),
            "RUN_CREATED_AT": origin,
            "GITHUB_EVENT_NAME": event,
            "INTEGRATION_ASOF": "2026-11-27",
        },
        capture_output=True,
        check=False,
    )
    assert result.returncode == exit_code
    assert (tmp_path / "calls").read_text().splitlines() == [
        "run",
        "--offline",
        "--no-sync",
        "python",
        "-m",
        "baibai_jobs.integration.us_market_daily",
        "--run-created-at",
        origin,
        "--event",
        event,
    ]


@pytest.mark.parametrize(
    ("requested", "pinned", "expected"),
    [
        ("2026-12-24", "", "2026-12-25"),
        ("2026-12-25", "", "2026-12-25"),
        ("2026-12-26", "", "2026-12-26"),
        ("2026-12-24", "2026-12-24", None),
        ("2026-12-25", "2026-12-25", "2026-12-25"),
    ],
)
def test_pulled_generation_is_the_floor_not_the_lake_watermark(
    by_id, tmp_path, requested, pinned, expected
):
    scripts = tmp_path / "jobs/scripts"
    scripts.mkdir(parents=True)
    (tmp_path / "jobs/src").symlink_to(ROOT / "jobs/src", target_is_directory=True)
    pull = scripts / "r2_transfer.sh"
    pull.write_text(
        '#!/bin/sh\nprintf \'%s\\n\' \'{"model_as_of":"2026-12-25","data_as_of":"2025-01-01"}\'\n'
    )
    pull.chmod(0o755)
    output = tmp_path / "output"
    result = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", by_id["pull"]["run"]],
        env={
            **os.environ,
            "REQUESTED_ASOF": requested,
            "MANUAL_ASOF": pinned,
            "GITHUB_OUTPUT": str(output),
        },
        cwd=tmp_path,
        capture_output=True,
        check=False,
    )
    if expected is None:
        assert result.returncode != 0
        assert b"Explicit EDINET acceptance predates" in result.stderr
        assert not output.exists()
    else:
        assert result.returncode == 0, result.stderr
        assert output.read_text() == f"asof={expected}\n"


def test_v43_cutover_is_explicit_one_lease_and_ordinary_owner_unmodified(workflow, steps, by_id):
    daily = workflow["jobs"]["daily"]
    mode = "github.event_name == 'workflow_dispatch' && inputs.scope == 'edinet-v43-cutover'"
    assert daily["env"]["EDINET_V43_CUTOVER"] == "${{ " + mode + " }}"
    checkout = next(
        step for step in steps if step.get("with", {}).get("path") == ".cache/edinet-v42-cutover"
    )
    setup = next(
        step
        for step in steps
        if step.get("name") == "Prepare the exact old environment before accessing the stores"
    )
    assert checkout["if"] == setup["if"] == "${{ " + mode + " }}"
    assert checkout["with"]["ref"] == "${{ env.EDINET_V43_OLD_COMMIT }}"
    assert checkout["with"]["persist-credentials"] == "false"
    assert "git -C" in setup["run"]
    assert "EDINET_V43_OLD_COMMIT" in setup["run"]
    assert (
        steps.index(by_id["validate-input"])
        < steps.index(checkout)
        < steps.index(setup)
        < steps.index(by_id["lease-acquire"])
    )
    assert sum("publication.lease acquire" in step.get("run", "") for step in steps) == 1
    assert sum("publication.lease release" in step.get("run", "") for step in steps) == 1
    assert "machine_pull pull --mode daily" in by_id["pull"]["run"]
    assert "machine_pull hydrate-daily" in by_id["hydrate"]["run"]
    assert "require-incumbent" in by_id["pull"]["run"]
    assert "pull-indicators\nelse\n" in by_id["economic-l1"]["run"]
    assert "inputs.scope != 'edinet-v43-cutover'" in by_id["economic-check"]["if"]
    apply = by_id["source-integration"]["run"]
    assert (
        apply.index('python "$cutover" preflight')
        < apply.index('python "$cutover" transform')
        < apply.index('python "$cutover" apply')
    )
    assert 'python "$cutover" preflight "${args[@]}"' in apply
    assert 'python "$cutover" transform "${args[@]}"' in apply
    assert 'python "$cutover" apply "${args[@]}"' in apply
    assert '--lease-handle "$RUNNER_TEMP/publication-lease-handle.json"' in apply
    assert "--old-release" in apply
    assert "integration.sources apply --summary" in apply
    assert "continue-on-error" not in by_id["source-integration"]


@pytest.mark.parametrize(
    ("failure", "expected"),
    [
        (None, 0),
        ("unfilled-pin", 2),
        ("no-conditions", 2),
        ("old-revision", 2),
        ("wrong-date", 2),
        ("schedule", 2),
    ],
)
def test_v43_cutover_dispatch_must_have_exact_review_before_credentials(
    tmp_path, by_id, failure, expected
):
    import json

    date = "2026-10-25"
    revision = "edinet-metrics-v43-currency-capex-sign-operating-revenue-zip-isolation"
    data = {
        "as_of": date,
        "extractor_revision": revision
        if failure != "old-revision"
        else "edinet-metrics-v42-completed-treasury-disposal",
        "list_sha256": "a" * 64,
        "archive_sha256": "b" * 64,
        "samples": [
            {
                "ticker": "7203",
                "source_doc_id": "S100TEST",
                "source_document_revision": "c" * 64,
                "archive_sha256": "d" * 64,
                "metric_sha256": "e" * 64,
            }
        ],
    }
    output = tmp_path / "outputs"
    result = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", by_id["validate-input"]["run"]],
        env={
            **os.environ,
            "PYTHONPATH": str(ROOT / "jobs/src"),
            "GITHUB_OUTPUT": str(output),
            "GITHUB_EVENT_NAME": "schedule" if failure == "schedule" else "workflow_dispatch",
            "EDINET_V43_CUTOVER": "true",
            "EDINET_V43_OLD_COMMIT": "UNPINNED" if failure == "unfilled-pin" else "1" * 40,
            "EDINET_V43_OLD_RELEASE": "old-v60-fixture",
            "EDINET_V43_OLD_MANIFEST": "2" * 64,
            "EDINET_V43_OLD_ASOF": "2026-10-26" if failure == "wrong-date" else date,
            "EDINET_METRICS_ACCEPTANCE": "" if failure == "no-conditions" else json.dumps(data),
        },
        capture_output=True,
        check=False,
    )
    assert result.returncode == expected
    if expected == 0:
        assert output.read_text() == f"asof={date}\n"
    else:
        assert not output.exists()


@pytest.mark.parametrize(
    ("cutover", "stop", "expected"),
    [
        (True, "preflight", ["preflight"]),
        (True, "transform", ["preflight", "transform"]),
        (True, "apply", ["preflight", "transform", "apply"]),
        (True, "", ["preflight", "transform", "apply"]),
        (False, "", ["normal"]),
    ],
)
def test_v43_source_step_stops_before_later_stage(tmp_path, by_id, cutover, stop, expected):
    old = tmp_path / ".cache" / "edinet-v42-cutover"
    old.mkdir(parents=True)
    binary = tmp_path / "bin"
    binary.mkdir()
    uv = binary / "uv"
    uv.write_text(
        "#!/bin/bash\n"
        'if [[ "$*" == *integration.sources* ]]; then stage=normal; else '
        'for arg in "$@"; do case "$arg" in preflight|transform|apply) stage="$arg"; break;; esac; done; fi\n'
        'test -n "${stage:-}" || exit 97\n'
        'printf "%s|%s|%s\\n" "$stage" "$PWD" "$*" >> "$RUNNER_TEMP/calls"\n'
        'if [[ "$stage" == "$STOP" ]]; then exit 47; fi\n'
    )
    uv.chmod(0o755)
    result = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", by_id["source-integration"]["run"]],
        cwd=tmp_path,
        env={
            **os.environ,
            "PATH": str(binary) + os.pathsep + os.environ["PATH"],
            "GITHUB_WORKSPACE": str(tmp_path),
            "RUNNER_TEMP": str(tmp_path),
            "ASOF": "2026-10-25",
            "EDINET_METRICS_ACCEPTANCE": "{}",
            "EDINET_V43_CUTOVER": "true" if cutover else "false",
            "EDINET_V43_OLD_RELEASE": "old",
            "EDINET_V43_OLD_MANIFEST": "2" * 64,
            "STOP": stop,
        },
        capture_output=True,
        check=False,
    )
    assert result.returncode == (47 if stop else 0)
    calls = [line.split("|", 2) for line in (tmp_path / "calls").read_text().splitlines()]
    assert [stage for stage, _, _ in calls] == expected
    # Only the old preflight runs in the triple-checked old project. The three
    # stages share exact paths, incumbent and lease, never different writers.
    for stage, cwd, command in calls:
        assert cwd == str(old if stage == "preflight" else tmp_path)
        if cutover:
            assert f"--market {tmp_path}/stores/market/market.sqlite" in command
            assert f"--runs {tmp_path}/stores/screening/runs.sqlite" in command
            assert f"--mirror {tmp_path}/stores" in command
            assert f"--lease-handle {tmp_path}/publication-lease-handle.json" in command
            assert f"--proof {tmp_path}/edinet-v43-preflight.json" in command
    if cutover:
        assert (tmp_path / "edinet-metrics-acceptance.json").read_text() == "{}"
    else:
        assert not (tmp_path / "edinet-metrics-acceptance.json").exists()
