from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
import yaml
from tests.helpers.workflow_schedule import declared_schedule

from baibai_jobs.schedule import (
    MARKET_SCHEDULE_SCOPES,
    MARKET_SCOPE_TIMES,
    market_source_run_slot,
)

ROOT = Path(__file__).resolve().parents[3]
WORKFLOW = ROOT / ".github/workflows/cloud-market-sources.yml"
INPUT_SOURCES = [
    "jquants-market",
    "jquants-financial",
    "jpx-earnings",
    "jpx-regulations",
    "edinet-list",
]
EARLY_SOURCES = [source for source in INPUT_SOURCES if source != "jquants-financial"]


def _workflow():
    return yaml.load(WORKFLOW.read_text(), Loader=yaml.BaseLoader)


def _planned_sources(output):
    sources = [entry["source"] for entry in json.loads(output["sources"])]
    if output["edinet_all"] == "true":
        jobs = _workflow()["jobs"]
        sources.append(jobs["edinet-list"]["with"]["source"])
        sources.extend(jobs["edinet-archives"]["strategy"]["matrix"]["source"])
    return sources


def _run_plan(
    tmp_path,
    *,
    created_at,
    schedule="",
    asof="",
    source="all",
    attempt="1",
    started_at="2026-10-29T16:00:00Z",
):
    steps = {step["id"]: step for step in _workflow()["jobs"]["plan"]["steps"] if "id" in step}
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_gh = fake_bin / "gh"
    fake_gh.write_text(
        "#!/usr/bin/env python3\n"
        "import os, sys\n"
        "from pathlib import Path\n"
        "Path(os.environ['GH_CALL']).write_text(' '.join(sys.argv[1:]))\n"
        "fields = {'created_at': os.environ['ORIGINAL_CREATED_AT'], "
        "'run_started_at': os.environ['ACTUAL_STARTED_AT']}\n"
        "print(fields[sys.argv[-1].removeprefix('.')])\n"
    )
    fake_gh.chmod(0o755)
    env = {
        **os.environ,
        "PATH": str(fake_bin) + os.pathsep + os.environ["PATH"],
        "ORIGINAL_CREATED_AT": created_at,
        "ACTUAL_STARTED_AT": started_at,
        "GH_CALL": str(tmp_path / "gh-call"),
        "GITHUB_REPOSITORY": "owner/repo",
        "GITHUB_RUN_ID": "123",
        "GITHUB_RUN_ATTEMPT": attempt,
        "GITHUB_OUTPUT": str(tmp_path / "clock-output"),
    }
    assert steps["clock"]["if"] == "${{ inputs.asof == '' }}"
    clock = {}
    if not asof:
        subprocess.run(
            ["bash", "-euo", "pipefail", "-c", steps["clock"]["run"]],
            cwd=ROOT,
            env=env,
            check=True,
            capture_output=True,
            text=True,
        )
        clock_output = Path(env["GITHUB_OUTPUT"]).read_text()
        clock = dict(line.split("=", 1) for line in clock_output.splitlines())
    env.update(
        {
            "PYTHONPATH": str(ROOT / steps["plan"]["env"]["PYTHONPATH"]),
            "SOURCE": source,
            "ASOF": asof,
            "SCHEDULE": schedule,
            "RUN_CREATED_AT": clock.get("created_at", ""),
            "GITHUB_OUTPUT": str(tmp_path / "plan-output"),
            "GITHUB_STEP_SUMMARY": str(tmp_path / "step-summary"),
        }
    )
    result = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", steps["plan"]["run"]],
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )
    output_path = Path(env["GITHUB_OUTPUT"])
    output = (
        dict(line.split("=", 1) for line in output_path.read_text().splitlines())
        if output_path.exists()
        else {}
    )
    if asof:
        assert not (tmp_path / "gh-call").exists()
    else:
        assert (tmp_path / "gh-call").read_text() == (
            "api repos/owner/repo/actions/runs/123 --jq .created_at"
        )
    return result, output


def test_workflow_crons_match_supported_market_source_slots():
    crons = {slot["cron"] for slot in declared_schedule(WORKFLOW.read_text())}
    assert crons == set(MARKET_SCHEDULE_SCOPES)


@pytest.mark.parametrize(
    ("schedule", "created_at", "expected_day", "expected_sources"),
    [
        ("43 8 * * *", "2026-10-26T15:29:01Z", "2026-10-26", ["edinet-metrics"]),
        (
            "13 9 * * *",
            "2026-10-26T16:08:24Z",
            "2026-10-26",
            ["jquants-financial", "edinet-facts"],
        ),
        ("13 9 * * *", "2026-10-26T00:05:00Z", "2026-10-25", ["edinet-facts"]),
        ("43 7 * * *", "2026-10-24T00:05:00Z", "2026-10-23", EARLY_SOURCES),
        ("43 7 * * *", "2026-10-26T00:05:00Z", "2026-10-25", ["jquants-market", "edinet-list"]),
    ],
)
def test_delayed_schedule_preserves_slot_date_and_weekday(
    tmp_path, schedule, created_at, expected_day, expected_sources
):
    result, output = _run_plan(tmp_path, created_at=created_at, schedule=schedule)
    assert result.returncode == 0, result.stderr
    assert output["asof"] == expected_day
    assert _planned_sources(output) == expected_sources
    assert output["edinet_all"] == "false"


@pytest.mark.parametrize("day", ["2026-11-02", "2026-11-03", "2026-11-07", "2026-11-08"])
def test_financial_moves_to_existing_evening_slot_without_extra_acquisition(tmp_path, day):
    target = date.fromisoformat(day)
    planned = {}
    for index, (schedule, scope) in enumerate(MARKET_SCHEDULE_SCOPES.items()):
        directory = tmp_path / str(index)
        directory.mkdir()
        result, output = _run_plan(
            directory,
            created_at=datetime.combine(target, MARKET_SCOPE_TIMES[scope]).isoformat(),
            schedule=schedule,
        )
        assert result.returncode == 0, result.stderr
        planned[schedule] = _planned_sources(output)
    # Preserve the weekday rule, including weekday exchange holidays, not a new calendar gate.
    expected = INPUT_SOURCES if target.weekday() < 5 else ["jquants-market", "edinet-list"]
    assert sorted(source for sources in planned.values() for source in sources) == sorted(
        [*expected, "edinet-metrics", "edinet-facts"]
    )
    assert "jquants-financial" not in planned["43 7 * * *"]
    assert ("jquants-financial" in planned["13 9 * * *"]) == (target.weekday() < 5)


@pytest.mark.parametrize("day", ["2026-11-07", "2026-11-08"])
def test_weekend_market_receipts_are_acquired_before_daily_publication(tmp_path, day):
    result, output = _run_plan(tmp_path, created_at=f"{day}T07:43:00Z", schedule="43 7 * * *")
    assert result.returncode == 0, result.stderr
    assert output["asof"] == day
    assert _planned_sources(output) == ["jquants-market", "edinet-list"]
    assert output["edinet_all"] == "false"


@pytest.mark.parametrize("attempt", ["1", "2"])
@pytest.mark.parametrize("schedule", MARKET_SCHEDULE_SCOPES)
def test_original_clock_survives_queue_wait_and_rerun(tmp_path, attempt, schedule):
    result, output = _run_plan(
        tmp_path,
        created_at="2026-10-26T15:29:01Z",
        started_at="2026-10-29T16:00:00Z",
        schedule=schedule,
        attempt=attempt,
    )
    assert result.returncode == 0, result.stderr
    assert output["asof"] == "2026-10-26"
    if schedule == "13 9 * * *":
        assert _planned_sources(output) == ["jquants-financial", "edinet-facts"]


@pytest.mark.parametrize("schedule", MARKET_SCHEDULE_SCOPES)
@pytest.mark.parametrize("offset", [-1, 0, 1])
def test_each_cron_boundary_uses_latest_own_slot(schedule, offset):
    fire = datetime.combine(
        date(2026, 10, 26), MARKET_SCOPE_TIMES[MARKET_SCHEDULE_SCOPES[schedule]]
    )
    expected = date(2026, 10, 25) if offset < 0 else date(2026, 10, 26)
    scope, target = market_source_run_slot(fire + timedelta(seconds=offset), schedule=schedule)
    assert (scope, target) == (MARKET_SCHEDULE_SCOPES[schedule], expected)


@pytest.mark.parametrize("schedule", MARKET_SCHEDULE_SCOPES)
@pytest.mark.parametrize(
    ("created_at", "expected"),
    [
        ("2026-10-26T14:59:59Z", date(2026, 10, 26)),
        ("2026-10-26T15:00:00Z", date(2026, 10, 26)),
        ("2026-12-31T23:59:59Z", date(2026, 12, 31)),
        ("2027-01-01T00:00:00Z", date(2026, 12, 31)),
    ],
)
def test_jst_and_utc_date_boundaries_keep_slot_date(schedule, created_at, expected):
    created = datetime.fromisoformat(created_at)
    assert market_source_run_slot(created, schedule=schedule) == (
        MARKET_SCHEDULE_SCOPES[schedule],
        expected,
    )


@pytest.mark.parametrize(
    ("created_at", "asof", "source", "expected_day", "expected_sources"),
    [
        ("2026-10-26T14:59:59Z", "", "jpx-earnings", "2026-10-26", ["jpx-earnings"]),
        (
            "2026-11-12T08:00:00Z",
            "2026-11-12",
            "jquants-financial",
            "2026-11-12",
            ["jquants-financial"],
        ),
        (
            "2026-10-26T15:00:00Z",
            "",
            "all",
            "2026-10-27",
            [*INPUT_SOURCES, "edinet-metrics", "edinet-facts"],
        ),
        (
            "2026-10-26T15:29:01Z",
            "2026-10-25",
            "edinet-facts",
            "2026-10-25",
            ["edinet-facts"],
        ),
    ],
)
def test_manual_explicit_and_empty_asof_remain_distinct(
    tmp_path, created_at, asof, source, expected_day, expected_sources
):
    result, output = _run_plan(tmp_path, created_at=created_at, asof=asof, source=source)
    assert result.returncode == 0, result.stderr
    assert output["asof"] == expected_day
    assert _planned_sources(output) == expected_sources
    assert output["edinet_all"] == str(source == "all").lower()


@pytest.mark.parametrize(
    ("asof", "schedule", "accepted"),
    [
        ("2026-11-02", "", True),
        ("", "", False),
        ("20261102", "", False),
        ("2026-11-02", "43 7 * * *", False),
    ],
)
def test_missing_price_dispatch_requires_one_explicit_day(tmp_path, asof, schedule, accepted):
    result, output = _run_plan(
        tmp_path,
        created_at="2026-11-02T08:00:00Z",
        source="jquants-price",
        asof=asof,
        schedule=schedule,
    )
    assert (result.returncode == 0) == accepted
    if accepted:
        assert output["asof"] == asof
        assert _planned_sources(output) == ["jquants-price"]
        assert output["edinet_all"] == "false"
    else:
        assert not output
    assert "jquants-price" in _workflow()["on"]["workflow_dispatch"]["inputs"]["source"]["options"]
    source_workflow = yaml.load(
        (ROOT / ".github/workflows/cloud-market-source.yml").read_text(),
        Loader=yaml.BaseLoader,
    )
    acquire = source_workflow["jobs"]["acquire"]
    assert (
        '["jquants-market","jquants-financial","jquants-price"]' in acquire["concurrency"]["group"]
    )
    assert "source-acquire-" in acquire["concurrency"]["group"]
    step = next(s for s in acquire["steps"] if s.get("id") == "acquire")
    assert "startsWith(inputs.source, 'jquants-')" in step["env"]["JQUANTS_API_KEY"]


@pytest.mark.parametrize("attempt", ["1", "2"])
def test_manual_all_waits_for_list_only_at_the_archive_boundary(tmp_path, attempt):
    result, output = _run_plan(
        tmp_path,
        created_at="2026-10-29T12:00:00Z",
        started_at="2026-10-30T16:00:00Z",
        attempt=attempt,
    )
    assert result.returncode == 0, result.stderr
    assert output["asof"] == "2026-10-29"
    assert json.loads(output["sources"]) == [{"source": source} for source in INPUT_SOURCES[:-1]]
    jobs = _workflow()["jobs"]
    assert jobs["plan"]["outputs"]["edinet_all"] == "${{ steps.plan.outputs.edinet_all }}"
    assert jobs["source"]["needs"] == "plan"
    assert jobs["edinet-list"]["needs"] == "plan"
    archives = jobs["edinet-archives"]
    assert archives["needs"] == ["plan", "edinet-list"]
    assert archives["strategy"]["fail-fast"] == "false"
    assert archives["strategy"]["matrix"]["source"] == ["edinet-metrics", "edinet-facts"]
    for name in ("edinet-list", "edinet-archives"):
        job = jobs[name]
        # Keep GitHub's default success gate: failed list acquisition must not
        # launch archives against old inputs and present them as today's work.
        assert job["if"] == "${{ needs.plan.outputs.edinet_all == 'true' }}"
        assert job["uses"] == jobs["source"]["uses"]
        assert job["with"]["asof"] == "${{ needs.plan.outputs.asof }}"


def test_dispatch_offers_all_acquisition_sources_and_explicit_price_paths(tmp_path):
    selector = _workflow()["on"]["workflow_dispatch"]["inputs"]["source"]
    result, output = _run_plan(tmp_path, created_at="2026-10-29T12:00:00Z")
    assert result.returncode == 0, result.stderr
    assert selector["type"] == "choice"
    assert selector["default"] == "all"
    assert selector["options"] == [
        "all",
        *_planned_sources(output),
        "jquants-price",
        "jquants-price-probe",
    ]


@pytest.mark.parametrize("source", [*INPUT_SOURCES, "edinet-metrics", "edinet-facts"])
def test_manual_single_source_remains_independent(tmp_path, source):
    result, output = _run_plan(
        tmp_path, created_at="2026-10-29T12:00:00Z", asof="2026-10-28", source=source
    )
    assert result.returncode == 0, result.stderr
    assert output["asof"] == "2026-10-28"
    assert output["edinet_all"] == "false"
    assert json.loads(output["sources"]) == [{"source": source}]


def test_manual_plan_rejects_an_unsupported_source_before_emitting_outputs(tmp_path):
    result, output = _run_plan(tmp_path, created_at="2026-10-29T12:00:00Z", source="tradingview")
    assert result.returncode != 0
    assert "unknown source acquisition group" in result.stderr
    assert not output


@pytest.mark.parametrize("asof", ["", "2026-10-26"])
def test_unknown_cron_is_rejected_even_with_explicit_asof(tmp_path, asof):
    result, output = _run_plan(
        tmp_path, created_at="2026-10-26T15:29:01Z", schedule="0 8 * * *", asof=asof
    )
    assert result.returncode != 0
    assert "unknown market source schedule" in result.stderr
    assert output == {}


@pytest.mark.parametrize("asof", ["20261126", "2026-W48-4", "2026-02-30"])
def test_market_plan_rejects_invalid_explicit_dates_before_emitting_source_outputs(tmp_path, asof):
    result, output = _run_plan(
        tmp_path, created_at="2026-11-27T00:30:00Z", asof=asof, source="jquants-financial"
    )
    assert result.returncode != 0
    assert not output
    assert "asof must use YYYY-MM-DD" in result.stderr
    assert asof not in result.stderr


def test_native_sources_do_not_load_or_resume_scoped_inputs():
    workflow = yaml.load(
        (ROOT / ".github/workflows/cloud-market-source.yml").read_text(), Loader=yaml.BaseLoader
    )
    for source in ("MASTER", "CALENDAR", "PRICE", "FINANCIAL"):
        assert f"BAIBAI_{source}_NATIVE" not in str(workflow)
    steps = {step.get("name"): step for step in workflow["jobs"]["acquire"]["steps"]}
    for name in (
        "Load only the assigned source input",
        "Read own confirmed originals and required EDINET list receipts",
    ):
        assert name not in steps


@pytest.mark.parametrize(
    "source", [*INPUT_SOURCES, "edinet-metrics", "edinet-facts", "jquants-price"]
)
def test_acquire_shell_uses_native_sources_without_scoped_inputs(tmp_path, source):
    from baibai_jobs.integration.source_handoff import build_parser

    workflow = yaml.load(
        (ROOT / ".github/workflows/cloud-market-source.yml").read_text(), Loader=yaml.BaseLoader
    )
    step = next(
        step for step in workflow["jobs"]["acquire"]["steps"] if step.get("id") == "acquire"
    )
    binary = tmp_path / "bin"
    binary.mkdir()
    uv = binary / "uv"
    uv.write_text('#!/usr/bin/env bash\nprintf \'%s\\0\' "$@" > "$CAPTURE_ARGS"\n')
    uv.chmod(0o755)
    captured = tmp_path / "argv"
    runner = tmp_path / "runner with spaces"
    result = subprocess.run(
        ["bash", "-e", "-o", "pipefail", "-c", step["run"]],
        env={
            **os.environ,
            "PATH": f"{binary}:{os.environ['PATH']}",
            "SOURCE": source,
            "ASOF": "2026-11-06",
            "RUNNER_TEMP": str(runner),
            "CAPTURE_ARGS": str(captured),
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    arguments = captured.read_bytes().decode().split("\0")[:-1]
    assert arguments[:4] == ["run", "python", "-m", "baibai_jobs.integration.source_handoff"]
    parsed = build_parser().parse_args(arguments[4:])
    assert parsed.command == "acquire"
    assert parsed.source == source
    assert parsed.asof == date(2026, 11, 6)
    assert parsed.directory == runner / "source-handoff"
    assert "--input-directory" not in arguments


def _probe_steps():
    return {
        step["id"]: step
        for step in _workflow()["jobs"]["jquants-price-probe"]["steps"]
        if "id" in step
    }


def _probe_step(name, env):
    return subprocess.run(
        ["bash", "-euo", "pipefail", "-c", _probe_steps()[name]["run"]],
        env={"PATH": os.environ["PATH"], **env},
        check=False,
        capture_output=True,
        text=True,
    )


def test_price_probe_only_dispatches_the_reader_not_other_market_jobs():
    workflow = _workflow()
    assert workflow["permissions"] == {"contents": "read"}
    jobs = workflow["jobs"]
    probe = jobs["jquants-price-probe"]
    assert "github.event_name == 'workflow_dispatch'" in probe["if"]
    assert "github.ref == 'refs/heads/main'" in probe["if"]
    assert "inputs.source == 'jquants-price-probe'" in probe["if"]
    assert "inputs.source != 'jquants-price-probe'" in jobs["plan"]["if"]
    assert "inputs.source != 'jquants-price-probe'" in jobs["notify-plan-failure"]["if"]
    for name in ("source", "edinet-list", "edinet-archives"):
        assert "plan" in jobs[name]["needs"]
    readback = _probe_steps()["readback"]["env"]
    assert {key for key, value in readback.items() if "secrets." in value} == {
        "R2_ACCESS_KEY_ID",
        "R2_SECRET_ACCESS_KEY",
    }
    for step in probe["steps"]:
        if step.get("id") != "readback":
            assert not any(key.startswith("R2_") for key in step.get("env", {}))
            assert not any("secrets." in value for value in step.get("env", {}).values())


@pytest.mark.parametrize(
    ("target", "start"),
    [
        ("2024-03-01", "2024-02-24"),
        ("", None),
        ("20240301", None),
        ("9999-12-31", None),
        ("0001-01-01", None),
    ],
)
def test_price_probe_requires_a_real_explicit_date_and_reads_only_seven_days(
    tmp_path, target, start
):
    target_path = tmp_path / "window"
    result = _probe_step(
        "window",
        {"TARGET_DATE": target, "RUNNER_TEMP": str(tmp_path), "GITHUB_OUTPUT": str(target_path)},
    )
    if start is None:
        assert result.returncode == 1
        assert not target_path.exists()
        return
    assert result.returncode == 0, result.stderr
    out = dict(line.split("=", 1) for line in target_path.read_text().splitlines())
    assert (out["start"], out["asof"]) == (start, target)
    work = Path(out["work"])
    assert work.parent == tmp_path
    assert work.stat().st_mode & 0o777 == 0o700


@pytest.mark.parametrize("bad_read", [False, True])
def test_price_probe_runs_only_cold_read_command_and_keeps_failure_output_private(
    tmp_path, bad_read
):
    uv = tmp_path / "uv"
    uv.write_text(
        "#!/usr/bin/env bash\n"
        'printf "%s\\0" "$@" > "$COMMAND"\n'
        "printf private-input; printf private-error >&2\n"
        'exit "$READER_STATUS"\n'
    )
    uv.chmod(0o755)
    command = tmp_path / "command"
    result = _probe_step(
        "readback",
        {
            "PATH": f"{tmp_path}:{os.environ['PATH']}",
            "PROBE_WORK": str(tmp_path),
            "ASOF": "2024-03-01",
            "START": "2024-02-24",
            "COMMAND": str(command),
            "READER_STATUS": str(int(bad_read) * 2),
        },
    )
    assert result.returncode == int(bad_read)
    assert command.read_bytes().decode().split("\0")[:-1] == [
        "run",
        "--offline",
        "--no-sync",
        "baibai-jobs",
        "rebuild-price-native",
        "--work-directory",
        str(tmp_path / "work"),
        "--start",
        "2024-02-24",
        "--end",
        "2024-03-01",
        "--output",
        str(tmp_path / "output"),
    ]
    assert "private-" not in result.stdout + result.stderr
    assert "private-input" in (tmp_path / "readback.log").read_text()


def _ready_probe_case(changed_at, *, receipt_time="未確認"):
    scope = {"adopted": "private-id", "confirmed_at": "2024-03-01T18:00:00+09:00"}
    if changed_at is not None:
        scope["changed_at"] = changed_at
    return (100.0, None, 0.0), "ok", scope, "private-id", 0, "ok", True, receipt_time


@pytest.mark.parametrize(
    (
        "closes",
        "projection",
        "scope",
        "request_id",
        "incomplete",
        "display_status",
        "healthy",
        "receipt_time",
    ),
    [
        _ready_probe_case("2024-03-01T16:45:00+09:00", receipt_time="2024-03-01T07:45:00+00:00"),
        _ready_probe_case(None),
        _ready_probe_case("private-malformed-clock"),
        _ready_probe_case("2024-03-01T07:45:00"),
        _ready_probe_case("9999-12-31T23:59:59Z"),
        ((100.0,), "ok", {"adopted": "private-id"}, "private-other-id", 0, "ok", False, None),
        ((100.0,), "ok", {"adopted": "private-id"}, None, 0, "ok", False, None),
        ((100.0,), "ok", {}, None, 0, "ok", False, None),
        ((None,), "ok", {"adopted": "private-id"}, "private-id", 0, "ok", True, "未確認"),
        ((), "ok", {"adopted": "private-id"}, "private-id", 0, "投影行なし", False, None),
        ((), "unavailable", {}, None, 0, "unavailable", False, None),
        ((100.0,), "partial", {"adopted": "private-id"}, "private-id", 0, "partial", False, None),
        (
            (100.0,),
            "private-status",
            {"adopted": "private-id"},
            "private-id",
            0,
            "unknown",
            False,
            None,
        ),
        (
            (100.0,),
            "ok",
            {"adopted": "private-id", "held": "private-hold"},
            "private-id",
            0,
            "ok",
            False,
            None,
        ),
        (
            (100.0,),
            "ok",
            {"adopted": "private-id", "failure": "private-failure"},
            "private-id",
            1,
            "ok",
            False,
            None,
        ),
    ],
)
def test_price_probe_summary_requires_consistent_current_adoption(
    tmp_path,
    closes,
    projection,
    scope,
    request_id,
    incomplete,
    display_status,
    healthy,
    receipt_time,
):
    target = "2024-03-01"
    prior = "2024-02-29"
    uv = tmp_path / "uv"
    uv.write_text('#!/usr/bin/env bash\nshift 4\nexec "$TEST_PYTHON" "$@"\n')
    uv.chmod(0o755)
    output = tmp_path / "output"
    output.mkdir()
    (output / "input.json").write_text(
        json.dumps(
            {
                "acquisition": {
                    prior: {"adopted": "private-prior", "changed_at": "2024-02-29T08:00:00Z"},
                    target: scope,
                }
            }
        )
    )
    pq.write_table(
        pa.table(
            {
                "traded_at": [prior, *([target] * len(closes))],
                "ticker": ["private-ticker"] * (1 + len(closes)),
                "close": [101.0, *closes],
            }
        ),
        output / "daily_bars.parquet",
    )
    pq.write_table(
        pa.table(
            {
                "day": [date.fromisoformat(day) for day in (prior, target)],
                "projection_status": ["ok", projection],
                "incomplete_requests": [0, incomplete],
                "request_id": ["private-prior", request_id],
            }
        ),
        output / "price_receipt_status.parquet",
    )
    summary = tmp_path / "summary"
    before = datetime.now(UTC)
    result = _probe_step(
        "summary",
        {
            "PATH": f"{tmp_path}:{os.environ['PATH']}",
            "TEST_PYTHON": sys.executable,
            "PROBE_WORK": str(tmp_path),
            "ASOF": target,
            "GITHUB_STEP_SUMMARY": str(summary),
        },
    )
    assert result.returncode == int(not healthy), (tmp_path / "summary.log").read_text()
    report = summary.read_text()
    assert f"| {prior} | 1 | 1 | ok | True | False | False | 0 |" in report
    quoted = sum(close is not None and close > 0 for close in closes)
    assert f"| {target} | {len(closes)} | {quoted} | {display_status} | " in report
    assert "選抜対象の終値数ではありません" in report
    assert "公開判定ではない" in report
    assert result.stdout.startswith(report)
    assert ("::error::" in result.stdout[len(report) :]) is not healthy
    assert "private-" not in report + result.stdout + result.stderr
    assert "2024-02-29T08:00:00" not in report
    assert "2024-03-01T09:00:00" not in report  # Reconfirmation is not a new arrival.
    receipt_prefix = "- 対象日の現採用内容の受領完了（UTC）: "
    verification_prefix = "- 対象日の読戻し確認（UTC）: "
    if receipt_time is None:
        assert receipt_prefix not in report
        assert verification_prefix not in report
    else:
        assert f"{receipt_prefix}{receipt_time}\n" in report
        receipt_checks = [
            line.removeprefix(verification_prefix)
            for line in report.splitlines()
            if line.startswith(verification_prefix)
        ]
        assert len(receipt_checks) == 1
        verified_at = datetime.fromisoformat(receipt_checks[0])
        assert verified_at.utcoffset() == timedelta(0)
        assert before <= verified_at <= datetime.now(UTC)
