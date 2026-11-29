"""Private annual collection stays separate from the non-retaining Alpaca probes and daily."""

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
    assert inputs["feed"]["default"] == "iex"
    assert inputs["feed"]["options"] == ["iex", "sip", "assets", "sip-history", "sip-history-full"]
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


@pytest.mark.parametrize("cli_exit", [0, 2])
@pytest.mark.parametrize("through", ["", "2025-11-28"])
def test_aggregate_stdout_and_exit_are_preserved_but_diagnostics_are_not(
    history_mode, tmp_path, cli_exit, through
):
    mode, history = history_mode
    executable = tmp_path / "uv"
    executable.write_text(
        "#!/bin/sh\n"
        'printf "%s\\n" "$@" > "$ARGS_FILE"\n'
        'printf "%s\\n" \'{"year":2025,"rows":42}\'\n'
        'printf "%s\\n" "private provider body" >&2\n'
        f"exit {cli_exit}\n"
    )
    executable.chmod(0o700)
    args_file = tmp_path / "args"
    result = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", history["steps"][-1]["run"]],
        env={
            "PATH": str(tmp_path) + os.pathsep + os.environ["PATH"],
            "ARGS_FILE": str(args_file),
            "HISTORY_YEAR": "2025",
            "HISTORY_THROUGH": through,
        },
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == cli_exit
    assert result.stdout == '{"year":2025,"rows":42}\n'
    assert not result.stderr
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
