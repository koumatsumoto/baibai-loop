"""Private annual collection stays separate from the non-retaining Alpaca probes and daily."""

import json
import os
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[3]
WORKFLOW = ROOT / ".github/workflows/us-iex-acceptance.yml"


@pytest.fixture(scope="module")
def workflow():
    return yaml.load(WORKFLOW.read_text(), Loader=yaml.BaseLoader)


@pytest.fixture(scope="module")
def history(workflow):
    return workflow["jobs"]["save-sip-history"]


def test_annual_collection_is_explicit_and_cannot_start_daily(workflow, history):
    assert set(workflow["on"]) == {"workflow_dispatch"}
    assert set(workflow["permissions"].items()) == {("contents", "read")}
    assert "env" not in workflow
    inputs = workflow["on"]["workflow_dispatch"]["inputs"]
    assert inputs["expected_date"]["required"] == "false"
    assert "default" not in inputs["expected_date"]
    assert inputs["feed"]["options"] == [
        "iex",
        "sip",
        "assets",
        "sip-history",
        "sip-history-full",
        "sip-close-proof",
    ]
    assert inputs["history_year"]["type"] == "string"
    assert "default" not in inputs["history_year"]
    assert "format('Alpaca SIP annual history {0}', inputs.history_year)" in workflow["run-name"]

    assert history["if"] == (
        "${{ github.event_name == 'workflow_dispatch' && github.repository == "
        "'koumatsumoto/baibai-loop' && github.ref == 'refs/heads/main' "
        "&& inputs.feed == 'sip-history' }}"
    )
    assert history["concurrency"] == {
        "group": "alpaca-sip-history-${{ inputs.history_year }}",
        "cancel-in-progress": "false",
    }
    assert int(history["timeout-minutes"]) == 12
    assert "needs" not in history

    for job_name, feed in (
        ("check-iex-session", "iex"),
        ("check-sip-session", "sip"),
        ("check-assets", "assets"),
    ):
        existing = workflow["jobs"][job_name]
        assert f"inputs.feed == '{feed}'" in existing["if"]
        assert "R2_" not in str(existing)
        assert "HISTORY_THROUGH" not in str(existing)
        if feed != "assets":
            assert existing["steps"][-1]["env"]["EXPECTED_NY_DATE"] == "${{ inputs.expected_date }}"


def test_default_dispatch_only_reads_alpaca_asset_counts(workflow):
    inputs = workflow["on"]["workflow_dispatch"]["inputs"]
    assert {name: value["default"] for name, value in inputs.items() if "default" in value} == {
        "feed": "assets"
    }
    jobs = workflow["jobs"]
    expected_feeds = {
        "check-iex-session": "iex",
        "check-sip-session": "sip",
        "check-assets": "assets",
        "save-sip-history": "sip-history",
        "save-sip-history-full": "sip-history-full",
        "save-sip-close-proof": "sip-close-proof",
    }
    assert set(jobs) == set(expected_feeds)
    for job, feed in expected_feeds.items():
        assert jobs[job]["if"] == (
            "${{ github.event_name == 'workflow_dispatch' && github.repository == "
            "'koumatsumoto/baibai-loop' && github.ref == 'refs/heads/main' "
            f"&& inputs.feed == '{feed}' }}}}"
        )

    assets = jobs["check-assets"]
    assert "needs" not in assets
    assert "R2_" not in str(assets)
    assert "upload-artifact" not in str(assets)
    check = assets["steps"][-1]
    assert set(check["env"]) == {"APCA_API_KEY_ID", "APCA_API_SECRET_KEY"}
    assert "receive_paper_us_assets(" in check["run"]
    assert '"asset_count": len(rows)' in check["run"]


@pytest.mark.parametrize(
    ("expected_date", "expected_code"), [("", 0), ("2026-12-02", 2), ("bad", 2)]
)
def test_assets_rejects_a_date_before_applying_credentials(workflow, expected_date, expected_code):
    steps = workflow["jobs"]["check-assets"]["steps"]
    preflight = steps[0]
    assert preflight["env"] == {"EXPECTED_NY_DATE": "${{ inputs.expected_date }}"}
    assert "if" not in preflight
    assert all("${{ secrets." not in str(step) for step in steps[:-1])
    assert "APCA_API_KEY_ID" in steps[-1]["env"]
    result = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", preflight["run"]],
        env={"EXPECTED_NY_DATE": expected_date},
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == expected_code
    assert result.stderr == ""
    if expected_code:
        assert "Set feed=iex or feed=sip when passing expected_date" in result.stdout
        assert expected_date not in result.stdout
    else:
        assert result.stdout == ""


def test_full_history_is_explicit_and_serial_across_years(workflow):
    job = workflow["jobs"]["save-sip-history-full"]
    assert job["if"] == (
        "${{ github.event_name == 'workflow_dispatch' && github.repository == "
        "'koumatsumoto/baibai-loop' && github.ref == 'refs/heads/main' "
        "&& inputs.feed == 'sip-history-full' }}"
    )
    title = " ".join(workflow["run-name"].split())
    partial = (
        "inputs.feed == 'sip-history-full' && inputs.history_through != '' "
        "&& format('Alpaca SIP full YTD history {0} through {1}', inputs.history_year, "
        "inputs.history_through)"
    )
    annual = (
        "inputs.feed == 'sip-history-full' "
        "&& format('Alpaca SIP full annual history {0}', inputs.history_year)"
    )
    assert title.index(partial) < title.index(annual)
    through = workflow["on"]["workflow_dispatch"]["inputs"]["history_through"]
    assert through["type"] == "string"
    assert through["required"] == "false"
    assert "default" not in through
    maximum = workflow["on"]["workflow_dispatch"]["inputs"]["history_max_shards"]
    assert maximum["type"] == "string"
    assert maximum["required"] == "false"
    assert "default" not in maximum
    assert job["runs-on"] == "ubuntu-24.04"
    assert int(job["timeout-minutes"]) == 150
    assert job["concurrency"] == {
        "group": "alpaca-full-sip-history",
        "cancel-in-progress": "false",
    }
    assert "needs" not in job
    assert "strategy" not in job


@pytest.fixture(scope="module", params=["save-sip-history", "save-sip-history-full"])
def history_mode(request, workflow):
    return request.param, workflow["jobs"][request.param]


def test_only_final_step_has_credentials_and_never_uploads(history_mode):
    mode, history = history_mode
    initial, checkout, python, uv, sync, use = history["steps"]
    inputs = {"HISTORY_YEAR": "${{ inputs.history_year }}"}
    if mode == "save-sip-history-full":
        inputs["HISTORY_THROUGH"] = "${{ inputs.history_through }}"
    assert initial["env"] == inputs
    assert checkout["with"] == {"persist-credentials": "false", "fetch-depth": "1"}
    assert python["with"] == {"python-version-file": ".python-version"}
    assert uv["with"] == {"enable-cache": "false"}
    assert sync["run"] == "uv sync --locked --no-dev"
    assert "env" not in history
    assert "${{ secrets." not in str(history["steps"][:-1])
    assert "upload-artifact" not in str(history)
    assert "GITHUB_STEP_SUMMARY" not in str(history)
    if mode == "save-sip-history-full":
        inputs["HISTORY_MAX_SHARDS"] = "${{ inputs.history_max_shards }}"
    assert use["env"] == {
        **inputs,
        "APCA_API_KEY_ID": "${{ secrets.APCA_API_KEY_ID }}",
        "APCA_API_SECRET_KEY": "${{ secrets.APCA_API_SECRET_KEY }}",
        "R2_ACCOUNT_ID": "${{ vars.R2_ACCOUNT_ID }}",
        "R2_ACCESS_KEY_ID": "${{ secrets.R2_ACCESS_KEY_ID }}",
        "R2_SECRET_ACCESS_KEY": "${{ secrets.R2_SECRET_ACCESS_KEY }}",
        "R2_STOP_ON_REJECTION": "1",
    }
    assert "${{" not in use["run"]


@pytest.mark.parametrize(
    ("year", "expected_status"),
    [("2025", 0), ("", 2), ("25", 2), ("２０２５", 2), ("2025$(printf unsafe)", 2)],
)
def test_preflight_rejects_invalid_year_before_any_authentication(
    history_mode, year, expected_status
):
    _, history = history_mode
    result = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", history["steps"][0]["run"]],
        env={"HISTORY_YEAR": year, "HISTORY_THROUGH": ""},
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == expected_status
    assert not result.stderr
    assert "unsafe" not in result.stdout


@pytest.mark.parametrize(
    ("through", "expected_status"),
    [
        ("", 0),
        ("2025-11-28", 0),
        ("2025-1-28", 2),
        ("2024-11-29", 2),
        ("2025-11-28$(printf unsafe)", 2),
    ],
)
def test_full_history_rejects_malformed_through_before_credentials(
    workflow, through, expected_status
):
    initial = workflow["jobs"]["save-sip-history-full"]["steps"][0]
    result = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", initial["run"]],
        env={"HISTORY_YEAR": "2025", "HISTORY_THROUGH": through},
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == expected_status
    assert not result.stderr
    assert "unsafe" not in result.stdout


def _run_archive_step(history, tmp_path, child, through="", max_shards=""):
    executable = tmp_path / "uv"
    executable.write_text("#!/bin/sh\n" + child)
    executable.chmod(0o700)
    args_file = tmp_path / "args"
    result = subprocess.run(
        ["bash", "-e", "-c", history["steps"][-1]["run"]],
        cwd=ROOT,
        env={
            "PATH": str(tmp_path) + os.pathsep + os.environ["PATH"],
            "ARGS_FILE": str(args_file),
            "HISTORY_YEAR": "2025",
            "HISTORY_THROUGH": through,
            "HISTORY_MAX_SHARDS": max_shards,
        },
        check=False,
        capture_output=True,
        text=True,
    )
    return result, args_file


def test_full_history_dispatch_passes_the_optional_shard_ceiling_and_safe_stop(workflow, tmp_path):
    history = workflow["jobs"]["save-sip-history-full"]
    assert history["steps"][-1]["env"]["HISTORY_MAX_SHARDS"] == "${{ inputs.history_max_shards }}"
    result, args = _run_archive_step(
        history,
        tmp_path,
        'printf "%s\n" "$@" > "$ARGS_FILE"\n'
        """printf '%s\n' '{"status":"budget_exhausted","reason":"shard_limit_exceeded","shards_planned":1326}'\n"""
        "exit 1\n",
        max_shards="1200",
    )
    assert args.read_text().splitlines()[-2:] == ["--max-shards", "1200"]
    assert result.returncode == 1
    assert json.loads(result.stdout) == {
        "status": "budget_exhausted",
        "reason": "shard_limit_exceeded",
        "shards_planned": 1326,
    }
    assert not result.stderr


@pytest.mark.parametrize("cli_exit", [0, 1])
@pytest.mark.parametrize("through", ["", "2025-11-28"])
def test_public_archive_report_preserves_safe_progress_not_private_proof(
    history_mode, tmp_path, cli_exit, through
):
    mode, history = history_mode
    full = mode == "save-sip-history-full"
    public = {"status": "saved", "year": 2025}
    if full:
        public.update(
            pages_verified=2,
            eligible_symbols=42,
            source_requests=3,
            unverified=17 if cli_exit else 0,
            through=through or None,
        )
    else:
        public["pages"] = 2
    if cli_exit:
        if full:
            public.update(
                status="budget_exhausted",
                checkpoint_error_type="R2Error",
                checkpoint_storage_stage="checkpoint_create",
                checkpoint_http_status=403,
            )
        else:
            public.update(status="capture_incomplete", reason="http_status", http_status=429)
    private = {
        **public,
        "checkpoint_storage_stage": public.get("checkpoint_storage_stage", "shard_readback"),
        "checkpoint_http_status": public.get("checkpoint_http_status", "synthetic private status"),
        "storage_stage": "synthetic private storage stage",
        "storage_failure_kind": "private exception text",
        "checkpoint_failure_kind": {"private": "error fields"},
        "sha256": "synthetic-private-archive-digest",
        "roster_sha256": "synthetic-private-roster-digest",
        "manifest_bytes": 1040,
        "bytes": 3000,
        "key": "synthetic/private/archive",
        "receipt": {"source": "synthetic-private-receipt"},
        "error_type": "SyntheticPrivateError",
        "exception": "synthetic private exception text",
        "missing": {"private": "must-not-escape-with-a-known-key"},
        "first_session": "synthetic private timestamp",
    }
    if full:
        private["first_session"] = public["first_session"] = "2025-01-02"
    elif not cli_exit:
        private["coverage"] = {
            "PRIVATE_TICKER_A": {"count": 12, "first": "2025-01-02"},
            "PRIVATE_TICKER_B": {"count": 10, "last": "2025-11-28"},
        }
        public.update(symbols_observed=2, observations=22)
    run, args_file = _run_archive_step(
        history,
        tmp_path,
        'printf "%s\\n" "$@" > "$ARGS_FILE"\n'
        f"printf '%s\\n' '{json.dumps(private)}'\n"
        'printf "%s\\n" "synthetic exception diagnostics" >&2\n'
        f"exit {cli_exit}\n",
        through,
    )
    assert run.returncode == cli_exit
    assert json.loads(run.stdout) == public
    assert not run.stderr
    assert args_file.read_text().splitlines() == [
        "run",
        "--offline",
        "--no-sync",
        "python",
        "-m",
        (
            "baibai_jobs.integration.us_history_full"
            if mode == "save-sip-history-full"
            else "baibai_jobs.integration.us_history_sample"
        ),
        "--year=2025",
        *(["--through", through] if mode == "save-sip-history-full" and through else []),
    ]


@pytest.mark.parametrize(
    ("child", "exit_code"),
    [
        ('printf "%s\\n" "synthetic private error" >&2; exit 2', 2),
        ('printf "%s\\n" "synthetic invalid JSON"; exit 0', 1),
        ("""printf '%s\\n' '{"status":"synthetic unsafe status"}'; exit 0""", 1),
        ("""printf '%s\\n' '{"status":"saved"}' "extra private line"; exit 2""", 2),
        ('printf "%70000s" "synthetic overflow"; exit 2', 2),
        ('kill -TERM "$$"', 143),
    ],
)
def test_public_archive_step_never_echoes_unexpected_output(
    history_mode, tmp_path, child, exit_code
):
    _, history = history_mode
    run, _ = _run_archive_step(history, tmp_path, child)
    assert run.returncode == exit_code
    assert json.loads(run.stdout) == {"status": "failed"}
    assert "synthetic" not in run.stderr


@pytest.mark.parametrize("kind", ["transport_uncertain", "unclassified"])
@pytest.mark.parametrize("tail", [False, True], ids=["primary", "checkpoint"])
def test_full_history_public_step_identifies_a_statusless_storage_stop(
    workflow, tmp_path, kind, tail
):
    public = {"shards_verified": 200}
    if tail:
        public.update(
            status="capture_incomplete",
            reason="http_status",
            http_status=503,
            checkpoint_error_type="R2Error",
            checkpoint_storage_stage="checkpoint_readback",
            checkpoint_failure_kind=kind,
        )
    else:
        public.update(
            status="failed",
            error_type="R2Error",
            storage_stage="checkpoint_readback",
            storage_failure_kind=kind,
        )
    report = {
        **public,
        "exception": "private error",
        "storage_failure_kind" if tail else "checkpoint_failure_kind": "private exception type",
    }
    child = f"printf '%s\\n' '{json.dumps(report)}'; exit 1"
    reply, _ = _run_archive_step(workflow["jobs"]["save-sip-history-full"], tmp_path, child)
    assert reply.returncode == 1
    assert not reply.stderr
    assert json.loads(reply.stdout) == public


def test_research_capture_is_explicit_main_only_and_accepts_only_a_private_digest(workflow):
    inputs = workflow["on"]["workflow_dispatch"]["inputs"]
    assert inputs["research_request"] == {
        "description": "Private Research request SHA-256 (sip-close-proof only)",
        "required": "false",
        "type": "string",
    }
    job = workflow["jobs"]["save-sip-close-proof"]
    assert job["if"] == (
        "${{ github.event_name == 'workflow_dispatch' && github.repository == "
        "'koumatsumoto/baibai-loop' && github.ref == 'refs/heads/main' "
        "&& inputs.feed == 'sip-close-proof' }}"
    )
    assert job["timeout-minutes"] == "5"
    assert "needs" not in job
    assert "env" not in job
    assert "${{ secrets." not in str(job["steps"][:-1])
    assert "upload-artifact" not in str(job)
    assert "GITHUB_STEP_SUMMARY" not in str(job)
    assert "research_request" not in str(job)
    assert "research_request" not in workflow["run-name"]
    step = job["steps"][-1]
    assert step["env"]["R2_STOP_ON_REJECTION"] == "1"
    assert "${{" not in step["run"]


@pytest.mark.parametrize(
    ("code", "status"),
    [
        (0, "saved"),
        (2, "input_not_verified"),
        (3, "awaiting_settled_session"),
        (4, "provider_forbidden http_status=403"),
        (5, "provider_receipt_not_verified"),
        (6, "private_storage_or_deadline_failed"),
        (7, "no_daily_bar_observed"),
        (8, "provider_rate_limited http_status=429"),
        (9, "zero_volume_daily_bar_observed"),
        (17, "failed"),
    ],
)
def test_research_run_logs_only_fixed_status_even_when_the_child_prints(
    workflow, tmp_path, code, status
):
    mock = tmp_path / "uv"
    mock.write_text(
        "#!/bin/sh\nprintf 'private candidate or price\\n'\n"
        f"printf 'private receipt or credentials\\n' >&2\nexit {code}\n"
    )
    mock.chmod(0o700)
    step = workflow["jobs"]["save-sip-close-proof"]["steps"][-1]
    out = subprocess.run(
        ["bash", "-e", "-c", step["run"]],
        cwd=ROOT,
        env={"PATH": str(tmp_path) + os.pathsep + os.environ["PATH"]},
        check=False,
        capture_output=True,
        text=True,
    )
    assert out.returncode == code
    assert out.stdout == f"status={status}\n"
    assert not out.stderr
