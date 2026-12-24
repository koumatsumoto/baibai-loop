from __future__ import annotations

import json
import os
import subprocess
from dataclasses import replace
from datetime import UTC, date, datetime
from pathlib import Path

import pytest
import yaml
from tests.helpers.external_assessment_html import monex_html
from tests.helpers.external_assessment_http import PairSession as Session
from tests.helpers.external_assessment_stages import (
    FakeObjectStore,
    completed_pair,
    plan,
    seed_stage,
    wire_success,
)
from tests.helpers.external_assessment_universe import build_current_listings
from tests.helpers.r2_store import CheckedMemoryR2Store
from tests.helpers.workflow_schedule import declared_schedule

import baibai_engine.data_collection.transport.public_pages as source_http
import baibai_jobs.acquisition.external_assessments.collection as collection
import baibai_jobs.acquisition.external_assessments.daily as daily
import baibai_jobs.acquisition.external_assessments.sources as sources
import baibai_jobs.acquisition.external_assessments.staging as staging
from baibai_jobs.acquisition.external_assessments.cohorts import new_result
from baibai_jobs.integration.listing_master_current import LISTING_MASTER_CURRENT_KEY
from baibai_jobs.schedule import (
    EXTERNAL_ASSESSMENT_SCHEDULED_FIRE_TIME,
    external_assessment_target_date,
)

CREATED = datetime(2026, 10, 11, 10, 13, tzinfo=UTC)
FRIDAY = date(2026, 10, 9)
WORKFLOW = Path(__file__).resolve().parents[4] / ".github/workflows/cloud-external-assessment.yml"


def outputs(path):
    return dict(line.split("=", 1) for line in path.read_text().splitlines())


def clock(monkeypatch, value):
    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return value.astimezone(tz)

    monkeypatch.setattr(daily, "datetime", FixedDatetime)
    monkeypatch.setattr(sources, "datetime", FixedDatetime)


@pytest.mark.parametrize(
    ("created", "now", "day"),
    [
        (CREATED, CREATED, date(2026, 10, 11)),
        (CREATED, datetime(2026, 10, 11, 15, 43, tzinfo=UTC), date(2026, 10, 11)),
        (CREATED, datetime(2026, 10, 11, 22, 13, tzinfo=UTC), date(2026, 10, 11)),
        (CREATED, datetime(2026, 10, 12, 10, 12, 59, tzinfo=UTC), date(2026, 10, 11)),
        (CREATED, datetime(2026, 10, 12, 10, 13, tzinfo=UTC), date(2026, 10, 12)),
        (CREATED, datetime(2026, 10, 12, 6, 29, tzinfo=UTC), date(2026, 10, 11)),
        (CREATED, datetime(2026, 10, 12, 6, 30, tzinfo=UTC), date(2026, 10, 11)),
        (
            datetime(2026, 10, 12, 0, tzinfo=UTC),
            datetime(2026, 10, 12, 10, 13, tzinfo=UTC),
            date(2026, 10, 12),
        ),
    ],
)
def test_current_daily_cycle_survives_midnight_and_advances_at_next_due(created, now, day):
    assert external_assessment_target_date(created, now) == day


@pytest.mark.parametrize(
    ("created", "now"),
    [
        (CREATED.replace(tzinfo=None), CREATED),
        (CREATED, CREATED.replace(tzinfo=None)),
        (CREATED, datetime(2026, 10, 10, 10, 13, tzinfo=UTC)),
    ],
)
def test_invalid_run_clocks_fail_closed(created, now):
    with pytest.raises(ValueError, match="clock"):
        external_assessment_target_date(created, now)


@pytest.mark.parametrize("delayed_days", [0, 1, 3])
def test_host_queue_resolves_one_cycle_before_credentials_and_handoff(
    tmp_path, monkeypatch, delayed_days
):
    now = datetime(2026, 10, 11 + delayed_days, 10, 13, tzinfo=UTC)
    clock(monkeypatch, now)
    monkeypatch.setattr(sources, "Boto3R2Store", lambda **kwargs: pytest.fail("resolve touched R2"))
    output = tmp_path / "output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    assert (
        sources.main(
            [
                "resolve",
                "--source",
                "monex",
                "--run-id",
                "external-assessment-daily-monex-2026-10-11",
                "--observation-date",
                "2026-10-11",
            ]
        )
        == 0
    )
    assert outputs(output) == {
        "run_id": f"external-assessment-daily-monex-{now.date().isoformat()}",
        "observation_date": now.date().isoformat(),
    }


def test_manual_exact_plan_is_not_rebound_and_invalid_cycle_is_rejected():
    run_id = "external-assessment-daily-monex-2026-10-11"
    now = datetime(2026, 10, 14, 10, 13, tzinfo=UTC)
    assert sources.resolve_queued_selection(
        source="monex", run_id=run_id, observation_date=None, now=now
    ) == (run_id, None)
    with pytest.raises(ValueError, match="differs"):
        sources.resolve_queued_selection(
            source="monex", run_id=run_id, observation_date=date(2026, 10, 12), now=now
        )
    with pytest.raises(ValueError, match="future"):
        sources.resolve_queued_selection(
            source="monex",
            run_id=run_id,
            observation_date=date(2026, 10, 11),
            now=datetime(2026, 10, 11, 10, 12, tzinfo=UTC),
        )


@pytest.mark.parametrize("listing_day", [date(2025, 12, 30), FRIDAY, date(2026, 10, 12)])
def test_scheduled_plan_uses_available_list_not_cycle_calendar_or_exact_listing(listing_day):
    store = build_current_listings(snapshot=listing_day)
    run_id = "external-assessment-daily-monex-2026-10-11"
    p = daily.initialize(store, run_id=run_id, source="monex")
    assert json.loads(p.universe_binding)["listing_session"] == listing_day.isoformat()
    assert store.get_keys == [staging.prefix(run_id) + "/plan.json", LISTING_MASTER_CURRENT_KEY]
    assert len(p.tickers) == 2502


def test_missing_prior_scheduled_plan_cannot_be_reconstructed_from_current_listing():
    store = CheckedMemoryR2Store()
    run_id = "external-assessment-daily-monex-2026-10-11"
    with pytest.raises(ValueError, match="requires an existing fixed plan"):
        daily.initialize(store, run_id=run_id, source="monex", require_existing=True)
    assert store.put_keys == []
    assert store.get_keys == [staging.prefix(run_id) + "/plan.json"]


def test_expired_exact_scheduled_plan_never_recollects_current_provider_pages(monkeypatch, capsys):
    clock(monkeypatch, datetime(2026, 10, 14, 20, tzinfo=UTC))
    p = replace(plan(), run_id="external-assessment-daily-monex-2026-10-11")
    store = FakeObjectStore()
    staging.save_new_plan(store, p)
    monkeypatch.setattr(sources, "Boto3R2Store", lambda **kwargs: store)
    monkeypatch.setattr(
        daily,
        "external_assessment_collect_pair",
        lambda *args, **kwargs: pytest.fail("expired cycle sent a new provider request"),
    )
    argv = ["acquire", "--source", "monex", "--run-id", p.run_id]
    assert sources.main(argv) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["stop_reason"] == "cycle_finished"
    assert report["provider_requests"] == 0
    assert staging.read_stages(store, p) == {}
    assert sources.main([*argv, "--observation-date", "2026-10-14"]) == 1


def test_delayed_source_prepare_retains_cycle_without_touching_store_or_provider(
    tmp_path, monkeypatch
):
    clock(monkeypatch, datetime(2026, 10, 12, 6, 29, tzinfo=UTC))
    monkeypatch.setattr(
        sources, "Boto3R2Store", lambda **kwargs: pytest.fail("planning touched R2")
    )
    output = tmp_path / "output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    assert (
        sources.main(["prepare", "--source", "monex", "--run-created-at", CREATED.isoformat()]) == 0
    )
    assert outputs(output)["observation_date"] == "2026-10-11"


def test_holiday_receipt_keeps_actual_day_and_same_plan_resume_never_repeats_http(monkeypatch):
    p = replace(
        plan(),
        run_id="external-assessment-daily-2026-10-11",
        universe_binding=json.dumps({"master_asof": FRIDAY.isoformat()}),
    )
    store = FakeObjectStore()
    staging.save_new_plan(store, p)
    client = Session([(200, monex_html())])
    monkeypatch.setattr(collection.requests, "Session", lambda: client)

    class ReceiptDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return CREATED.astimezone(tz)

    monkeypatch.setattr(source_http, "datetime", ReceiptDatetime)
    report = daily.acquire_cohort(store, p, 0)
    assert report["state_counts"]["success"] == 1
    saved = staging.read_stages(store, p)[0][0]
    receipt = saved.result.observations[0]
    assert receipt.fetched_at_utc == CREATED
    assert receipt.snapshot_date == CREATED.date()
    assert receipt.snapshot_date != FRIDAY
    before = store.objects[staging.stage_key(p, 0)][0]
    assert daily.acquire_cohort(store, p, 0)["stop_reason"] is None
    assert len(client.calls) == 1
    assert store.objects[staging.stage_key(p, 0)][0] == before


def test_source_runner_skips_completed_cohorts_and_complete_resume_has_no_http_or_put(monkeypatch):
    p = plan(tickers=("6758", "7203"), cohort_size=1)
    store = FakeObjectStore()
    seed_stage(store, p, completed_pair(p, new_result(p, 0), "6758", "observed"))
    calls = wire_success(monkeypatch, store, p)
    report = sources.acquire_source(store, p, source="monex")
    assert calls == ["7203"]
    assert report["status"] == "acquired"
    before = list(store.puts)
    repeated = sources.acquire_source(store, p, source="monex")
    assert repeated["provider_requests"] == 0
    assert calls == ["7203"]
    assert store.puts == before


@pytest.mark.parametrize(
    ("event", "manual_current"),
    [("schedule", False), ("workflow_dispatch", False), ("workflow_dispatch", True)],
)
def test_workflow_pins_original_clock_and_passes_inputs_through_env(
    tmp_path, event, manual_current
):
    raw = WORKFLOW.read_text()
    workflow = yaml.load(raw, Loader=yaml.BaseLoader)
    assert declared_schedule(raw) == [{"cron": "13 10,14,22 * * *"}]
    assert (
        EXTERNAL_ASSESSMENT_SCHEDULED_FIRE_TIME.hour,
        EXTERNAL_ASSESSMENT_SCHEDULED_FIRE_TIME.minute,
    ) == (10, 13)
    job = workflow["jobs"]["plan"]
    assert job["permissions"] == {"contents": "read", "actions": "read"}
    steps = {step.get("id"): step for step in job["steps"] if step.get("id")}
    assert steps["clock"]["run"] == "bash jobs/scripts/original-run-clock.sh"
    fake_uv = tmp_path / "uv"
    fake_uv.write_text('#!/bin/sh\nprintf \'%s\\n\' "$@" >> "$ARGUMENTS"\n')
    fake_uv.chmod(0o700)
    arguments = tmp_path / "arguments"
    env = {
        **os.environ,
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "ARGUMENTS": str(arguments),
        "GITHUB_EVENT_NAME": event,
        "SOURCE": "monex",
        "BATCH_ID": "2026-10-11" if manual_current else "manual-fixed",
        "RUN_CREATED_AT": CREATED.isoformat(),
        "OPERATION": "collect",
        "MANUAL_CURRENT_CYCLE": "true" if manual_current else "false",
    }
    subprocess.run(["bash", "-euo", "pipefail", "-c", steps["plan"]["run"]], env=env, check=True)
    args = arguments.read_text().splitlines()
    assert "acquisition.external_assessments.sources" in " ".join(args)
    assert "monex" in args
    if event == "schedule":
        assert "--run-created-at" in args
        assert CREATED.isoformat() in args
        assert "manual-fixed" not in args
    elif manual_current:
        assert "2026-10-11" in args
        assert "--manual-current-cycle" in args
        assert "--run-created-at" in args
        assert CREATED.isoformat() in args
    else:
        assert "manual-fixed" in args
        assert "--master-asof" not in args
        assert "--manual-current-cycle" not in args
        assert "--run-created-at" not in args


@pytest.mark.parametrize("mode", ["scheduled", "manual", "manual_current"])
def test_workflow_all_builds_independent_current_source_plans(tmp_path, monkeypatch, capsys, mode):
    parent = yaml.load(WORKFLOW.read_text(), Loader=yaml.BaseLoader)
    caller = parent["jobs"]["source"]
    assert caller["with"]["source"] == "${{ matrix.source }}"
    child = yaml.load(
        WORKFLOW.with_name(Path(caller["uses"]).name).read_text(), Loader=yaml.BaseLoader
    )
    job = child["jobs"]["acquire"]
    assert job["env"]["SOURCE"] == "${{ inputs.source }}"
    acquire = job["steps"][-1]["run"]
    fake_uv = tmp_path / "uv"
    fake_uv.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n')
    fake_uv.chmod(0o700)
    clock(monkeypatch, CREATED)
    args = ["prepare", "--source", "all"]
    if mode == "scheduled":
        args += ["--run-created-at", CREATED.isoformat()]
    elif mode == "manual_current":
        args += [
            "--run-created-at",
            CREATED.isoformat(),
            "--batch-id",
            "2026-10-11",
            "--manual-current-cycle",
        ]
    else:
        args += ["--batch-id", "manual"]
    assert sources.main(args) == 0
    matrix = json.loads(capsys.readouterr().out)
    store = build_current_listings(snapshot=FRIDAY)
    monkeypatch.setattr(sources, "Boto3R2Store", lambda **kwargs: store)
    assert "master_asof" not in matrix
    acquired = []

    def acquire_source(store, plan, *, source, collect_before):
        acquired.append((source, plan.run_id, plan.sources, plan.collector_binding))
        return {"status": "acquired"}

    monkeypatch.setattr(sources, "acquire_source", acquire_source)
    for row in json.loads(matrix["source_runs"]):
        env = {
            "PATH": f"{tmp_path}:{os.environ['PATH']}",
            "SOURCE": row["source"],
            "SOURCE_RUN_ID": row["run_id"],
            "OBSERVATION_DATE": matrix["observation_date"],
            "MANUAL_CURRENT_CYCLE": "true" if mode == "manual_current" else "false",
        }
        command = subprocess.run(
            ["bash", "-euo", "pipefail", "-c", acquire],
            env=env,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.splitlines()
        assert command[:4] == ["run", "python", "-m", sources.__name__]
        assert sources.main(command[4:]) == 0
    label = "external-assessment-daily-{}-2026-10-11" if mode != "manual" else "{}-manual"
    assert acquired == [
        (source, label.format(source), (source,), collection.collector_binding(source=source))
        for source in ("monex", "kabumap")
    ]
    assert set(store.values) == {LISTING_MASTER_CURRENT_KEY} | {
        staging.prefix(run_id) + "/plan.json" for _, run_id, *_ in acquired
    }


@pytest.mark.parametrize("source", ["monex", "kabumap", "all"])
def test_manual_current_cycle_uses_exact_scheduled_ids(source, monkeypatch):
    # The following morning still belongs to the same collectible cycle.
    now = datetime(2026, 10, 12, 0, 13, tzinfo=UTC)
    clock(monkeypatch, now)
    manual = sources.selection(
        source=source,
        batch_id="2026-10-11",
        created_at=CREATED,
        manual_current_cycle=True,
    )
    assert manual == sources.selection(source=source, batch_id=None, created_at=CREATED)
    for row in manual[0]:
        assert sources.resolve_queued_selection(
            source=row["source"],
            run_id=row["run_id"],
            observation_date=manual[1],
            now=now,
            manual_current_cycle=True,
        ) == (row["run_id"], manual[1])


@pytest.mark.parametrize(
    ("created", "now", "label"),
    [
        (CREATED.replace(minute=12), CREATED, "2026-10-11"),
        (CREATED, CREATED, "2026-10-10"),
        (CREATED, CREATED, "2026-10-12"),
        (CREATED, CREATED, "20261011"),
        (CREATED, datetime(2026, 10, 12, 10, 13, tzinfo=UTC), "2026-10-11"),
        (None, CREATED, "2026-10-11"),
    ],
)
def test_manual_current_cycle_rejects_bad_or_unmatured_dispatch(created, now, label, monkeypatch):
    clock(monkeypatch, now)
    with pytest.raises(ValueError, match="manual current cycle"):
        sources.selection(
            source="all",
            batch_id=label,
            created_at=created,
            manual_current_cycle=True,
        )


@pytest.mark.parametrize(
    ("source", "run_id", "observation_date", "now"),
    [
        ("monex", "external-assessment-daily-kabumap-2026-10-11", "2026-10-11", CREATED),
        ("monex", "external-assessment-daily-monex-2026-10-11", None, CREATED),
        ("monex", "external-assessment-daily-monex-2026-10-11", "2026-10-12", CREATED),
        (
            "monex",
            "external-assessment-daily-monex-2026-10-11",
            "2026-10-11",
            datetime(2026, 10, 12, 10, 13, tzinfo=UTC),
        ),
    ],
)
def test_manual_current_cycle_rejects_queue_and_acquire_before_store(
    source, run_id, observation_date, now, monkeypatch
):
    clock(monkeypatch, now)
    monkeypatch.setattr(
        sources, "Boto3R2Store", lambda **kwargs: pytest.fail("rejected request touched R2")
    )
    args = ["--source", source, "--run-id", run_id, "--manual-current-cycle"]
    if observation_date:
        args += ["--observation-date", observation_date]
    assert sources.main(["resolve", *args]) == 1
    assert sources.main(["acquire", *args]) == 1


def test_manual_current_cycle_can_initialize_and_reuse_natural_plan(monkeypatch):
    clock(monkeypatch, CREATED)
    store = build_current_listings()
    day = CREATED.date()
    run_id = f"external-assessment-daily-monex-{day.isoformat()}"
    p = daily.initialize(store, run_id=run_id, source="monex", manual_cycle=day)
    assert p.sources == ("monex",)
    assert p.collector_binding == collection.collector_binding(source="monex")
    before = list(store.put_keys)
    del store.values[LISTING_MASTER_CURRENT_KEY]
    assert daily.initialize(store, run_id=run_id, source="monex") == p
    assert daily.initialize(store, run_id=run_id, source="monex", manual_cycle=day) == p
    assert store.put_keys == before


def test_manual_current_cycle_rechecks_after_listing_before_plan_save(monkeypatch):
    clock(monkeypatch, CREATED)
    store = build_current_listings()
    load = daily.read_current_listing_market

    def late_listing(*args, **kwargs):
        result = load(*args, **kwargs)
        clock(monkeypatch, datetime(2026, 10, 12, 10, 13, tzinfo=UTC))
        return result

    monkeypatch.setattr(daily, "read_current_listing_market", late_listing)
    with pytest.raises(ValueError, match="manual current cycle"):
        daily.initialize(
            store,
            run_id="external-assessment-daily-monex-2026-10-11",
            source="monex",
            manual_cycle=CREATED.date(),
        )
    assert store.put_keys == []


@pytest.mark.parametrize(
    "case", ["winner", "wrong-source", "wrong-binding", "missing", "transport"]
)
def test_manual_current_cycle_cas_adopts_only_exact_valid_winner(case, monkeypatch):
    from baibai_engine.storage.objects.r2 import LakeCASConflict, LakePublishError

    clock(monkeypatch, CREATED)
    store = build_current_listings()
    run_id = "external-assessment-daily-monex-2026-10-11"
    winners = []

    def collide(owner, candidate):
        if case == "transport":
            raise LakePublishError("unrelated transport error")
        if case != "missing":
            winner = replace(candidate, tickers=("7203",), universe_binding="first fixed roster")
            if case == "wrong-source":
                winner = replace(winner, sources=("kabumap",))
            if case == "wrong-binding":
                winner = replace(winner, collector_binding="obsolete collector")
            staging.save_new_plan(owner, winner)
            winners.append(winner)
        raise LakeCASConflict("create-only denied")

    monkeypatch.setattr(daily, "save_new_plan", collide)
    args = {"run_id": run_id, "source": "monex", "manual_cycle": CREATED.date()}
    if case == "winner":
        assert daily.initialize(store, **args) == winners[0]
    else:
        error = ValueError if case.startswith("wrong") else LakePublishError
        with pytest.raises(error):
            daily.initialize(store, **args)
    assert store.put_keys == ([staging.prefix(run_id) + "/plan.json"] if winners else [])
    assert store.get_keys.count(staging.prefix(run_id) + "/plan.json") == (
        1 if case == "transport" else 2
    )
    if winners:
        assert staging.read_plan(store, run_id) == winners[0]


@pytest.mark.parametrize("result", ["initialized", "rejected", "expired"])
def test_manual_current_cycle_handoff_flag_only_after_exact_start(result, monkeypatch, tmp_path):
    clock(monkeypatch, CREATED)
    run_id = "external-assessment-daily-monex-2026-10-11"
    p = replace(plan(), run_id=run_id)
    output = tmp_path / "output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setattr(sources, "Boto3R2Store", lambda **kwargs: object())

    def initialize(*args, **kwargs):
        if result == "rejected":
            raise ValueError("could not freeze exact plan")
        if result == "expired":
            clock(monkeypatch, datetime(2026, 10, 12, 10, 13, tzinfo=UTC))
        return p

    monkeypatch.setattr(daily, "initialize", initialize)
    calls = []

    def acquire(*args, **kwargs):
        calls.append(kwargs["source"])
        return {"status": "incomplete"}

    monkeypatch.setattr(sources, "acquire_source", acquire)
    assert (
        sources.main(
            [
                "acquire",
                "--source",
                "monex",
                "--run-id",
                run_id,
                "--observation-date",
                "2026-10-11",
                "--manual-current-cycle",
            ]
        )
        == 1
    )
    assert (output.read_text() if output.exists() else "") == (
        "manual_cycle_started=true\n" if result == "initialized" else ""
    )
    assert calls == (["monex"] if result == "initialized" else [])


def test_manual_current_cycle_workflow_keeps_collect_and_guards_handoff():
    parent = yaml.load(WORKFLOW.read_text(), Loader=yaml.BaseLoader)
    child = yaml.load(
        WORKFLOW.with_name("cloud-external-assessment-source.yml").read_text(),
        Loader=yaml.BaseLoader,
    )
    inputs = parent["on"]["workflow_dispatch"]["inputs"]
    assert inputs["manual_current_cycle"]["type"] == "boolean"
    assert inputs["manual_current_cycle"]["default"] == "false"
    assert inputs["operation"]["options"] == ["collect", "stage_confirmed_partial"]
    assert parent["jobs"]["source"]["strategy"]["max-parallel"] == "2"
    assert parent["jobs"]["source"]["with"]["manual_current_cycle"] == (
        "${{ inputs.manual_current_cycle || false }}"
    )
    acquire = child["jobs"]["acquire"]
    assert acquire["outputs"]["manual_cycle_started"] == (
        "${{ steps.acquire.outputs.manual_cycle_started }}"
    )
    assert "needs.acquire.outputs.manual_cycle_started == 'true'" in child["jobs"]["handoff"]["if"]
    assert "inputs.manual_current_cycle" in child["jobs"]["handoff"]["if"]


def test_manual_current_cycle_then_natural_resume_does_not_repeat_provider(monkeypatch, capsys):
    clock(monkeypatch, CREATED)
    run_id = "external-assessment-daily-monex-2026-10-11"
    p = replace(plan(), run_id=run_id)
    store = FakeObjectStore()
    staging.save_new_plan(store, p)
    calls = wire_success(monkeypatch, store, p)
    monkeypatch.setattr(sources, "Boto3R2Store", lambda **kwargs: store)
    args = ["acquire", "--source", "monex", "--run-id", run_id, "--observation-date", "2026-10-11"]
    assert sources.main([*args, "--manual-current-cycle"]) == 0
    assert json.loads(capsys.readouterr().out)["provider_requests"] == 1
    puts = list(store.puts)
    assert sources.main(args) == 0
    assert json.loads(capsys.readouterr().out)["provider_requests"] == 0
    assert calls == ["7203"]
    assert store.puts == puts
