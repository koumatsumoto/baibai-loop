"""Each source acquires and freezes a handoff; only common integration publishes."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest
import yaml
from tests.helpers.external_assessment_html import (
    kabumap_html,
)
from tests.helpers.external_assessment_http import HostRateClock as Clock
from tests.helpers.external_assessment_http import HostRateSession as Session
from tests.helpers.external_assessment_publication import (
    independent_plans as independent_plans,
)
from tests.helpers.external_assessment_publication import integrate_ready_plans
from tests.helpers.external_assessment_publication import publication as publication
from tests.helpers.external_assessment_stages import (
    FakeObjectStore,
    completed_pair,
    plan,
    wire_success,
)

import baibai_jobs.acquisition.external_assessments.daily as daily
import baibai_jobs.acquisition.external_assessments.sources as sources
import baibai_jobs.acquisition.external_assessments.staging as staging
from baibai_jobs.acquisition.external_assessments.cohorts import new_result, plan_bytes
from baibai_jobs.acquisition.external_assessments.identity import PARTIAL_TERMINAL_FORMAT


def test_source_ids_are_disjoint_and_current_cycle_is_selected(monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 10, 12, 10, 13, tzinfo=UTC).astimezone(tz)

    monkeypatch.setattr(sources, "datetime", Clock)
    selected, day = sources.selection(
        source="all", batch_id=None, created_at=datetime(2026, 10, 11, 10, 13, tzinfo=UTC)
    )
    assert day.isoformat() == "2026-10-12"
    assert len({item["run_id"] for item in selected}) == 2
    assert all(
        item["run_id"] == f"external-assessment-daily-{item['source']}-2026-10-12"
        for item in selected
    )
    one, _ = sources.selection(source="monex", batch_id="manual", created_at=None)
    other, _ = sources.selection(source="kabumap", batch_id="manual", created_at=None)
    assert one[0]["run_id"] != other[0]["run_id"]
    assert sources.read_selection(json.dumps(one)) == one
    scheduled = selected[0]["run_id"]
    resumed, _ = sources.selection(source="monex", batch_id=scheduled, created_at=None)
    assert resumed == selected[:1]
    for wrong_source in ("all", "kabumap"):
        with pytest.raises(ValueError, match="one exact source"):
            sources.selection(source=wrong_source, batch_id=scheduled, created_at=None)
    with pytest.raises(ValueError, match="namespaced"):
        sources.read_selection('[{"source":"kabumap","run_id":"monex-manual"}]')


def test_manual_scheduled_resume_requires_existing_exact_plan(monkeypatch, tmp_path):
    recorded = []
    monkeypatch.setattr(sources, "Boto3R2Store", lambda **kwargs: object())

    def initialize(*args, **kwargs):
        recorded.append(kwargs)
        raise ValueError("synthetic missing saved plan")

    monkeypatch.setattr(daily, "initialize", initialize)
    assert (
        sources.main(
            [
                "acquire",
                "--source",
                "kabumap",
                "--run-id",
                "external-assessment-daily-kabumap-2026-10-22",
            ]
        )
        == 1
    )
    assert recorded[0]["require_existing"] is True
    assert recorded[0]["source"] == "kabumap"


def test_old_multi_source_plan_is_never_rebound():
    old = plan(sources=("monex", "rakuten"))
    with pytest.raises(ValueError, match="old multi-source"):
        sources.require_source(old, "monex")


@pytest.mark.parametrize("elapsed", [10, 1101])
def test_one_source_shares_session_limiter_and_remaining_budget_across_cohorts(
    monkeypatch, elapsed
):
    p = plan(tickers=("6758", "7203"), cohort_size=1)
    store = FakeObjectStore()
    saved = {}
    timer = [0.0]
    calls = []
    monkeypatch.setattr(sources.time, "monotonic", lambda: timer[0])
    monkeypatch.setattr(sources, "read_stages", lambda *_: saved)

    def acquire(_store, own, index, **kwargs):
        calls.append(kwargs)
        journal = completed_pair(
            own, new_result(own, index), own.cohorts[index].tickers[0], "observed"
        )
        saved[index] = (staging.CohortStage(journal), "synthetic")
        timer[0] += elapsed
        return {"provider_requests": 1, "cohort_complete": True, "stop_reason": None}

    monkeypatch.setattr(daily, "acquire_cohort", acquire)
    report = sources.acquire_source(store, p, source="monex", budget=2000)
    assert calls[0]["soft_budget_seconds"] == 2000
    if elapsed == 10:
        assert len(calls) == 2
        assert calls[1]["soft_budget_seconds"] == 1990
        assert calls[0]["session"] is calls[1]["session"]
        assert calls[0]["rate_limiter"] is calls[1]["rate_limiter"]
        assert report["status"] == "acquired"
    else:
        assert len(calls) == 1
        assert report["status"] == "incomplete"
        assert report["stop_reason"] == "soft_budget"
        assert report["state_counts"]["unattempted"] == 1


def test_partial_close_between_cohorts_is_not_reported_as_failed_acquisition(monkeypatch):
    p = replace(plan(tickers=("6758", "7203"), cohort_size=1), run_id="monex-partial")
    store = FakeObjectStore()
    calls = wire_success(monkeypatch, store, p)

    def read_terminal(store, plan):
        if staging.stage_key(plan, 0) in store.objects:
            terminal = {
                "format": PARTIAL_TERMINAL_FORMAT,
                "plan_sha256": plan.plan_sha256,
                "release_id": "sealed",
                "release_manifest_sha256": "a" * 64,
                "expected_pairs": 2,
                "observations": 1,
                "readback": "verified",
                "state_counts": {"success": 1, "normal_null": 0, "failure": 0, "unattempted": 1},
                "receipt_date_coverage": {"2026-10-11": {"monex": 1}},
            }
            store.seed(
                staging.prefix(plan.run_id) + "/published.json", json.dumps(terminal).encode()
            )
        return staging.read_terminal(store, plan)

    monkeypatch.setattr(daily, "read_terminal", read_terminal)
    report = sources.acquire_source(store, p, source="monex")
    assert report["status"] == "already_partially_published"
    assert report["readback"] == "previously_verified"
    assert report["state_counts"]["unattempted"] == 1
    assert report["source"] == "monex"
    assert report["provider_requests"] == 1
    assert "http_requests" not in report
    assert calls == ["6758"]
    assert ("GET", staging.stage_key(p, 0)) not in store.events


@pytest.mark.parametrize("status", [401, 403])
def test_one_source_refusal_stops_its_unattempted_pairs_while_other_source_acquires(
    monkeypatch, status
):
    timer = Clock()
    monkeypatch.setattr(sources.time, "monotonic", timer.monotonic)
    monkeypatch.setattr(sources.time, "sleep", timer.sleep)
    denied = Session(timer, [(status, "synthetic denial", {})])
    available = Session(
        timer, [(200, kabumap_html("7203"), {"Content-Type": "text/html; charset=utf-8"})]
    )
    clients = iter((denied, available))
    monkeypatch.setattr(sources.requests, "Session", lambda: next(clients))
    store = FakeObjectStore()
    failed = sources.acquire_source(
        store,
        replace(plan(tickers=("7203", "9432")), run_id="monex-blocked-acquire"),
        source="monex",
    )
    successful = sources.acquire_source(
        store, replace(plan(sources=("kabumap",)), run_id="kabumap-ready-acquire"), source="kabumap"
    )
    assert failed["status"] == "blocked"
    assert failed["failure_examples"][0]["ticker"] == "7203"
    assert successful["failure_examples"] == []
    assert failed["state_counts"]["failure"] == 1
    assert failed["state_counts"]["unattempted"] == 1
    assert len(denied.calls) == 1
    assert successful["status"] == "acquired"
    assert successful["state_counts"]["success"] == 1
    assert len(available.calls) == 1


@pytest.mark.parametrize("http_status", [200, 404, 503])
def test_completed_failed_attempts_are_not_success_but_keep_handoff(
    monkeypatch, tmp_path, capsys, http_status
):
    timer = Clock()
    monkeypatch.setattr(sources.time, "monotonic", timer.monotonic)
    monkeypatch.setattr(sources.time, "sleep", timer.sleep)
    client = Session(
        timer,
        [
            (http_status, "<html>private-response-body</html>", {}),
            (200, kabumap_html("7203", missing=True), {"Content-Type": "text/html; charset=utf-8"}),
        ],
    )
    monkeypatch.setattr(sources.requests, "Session", lambda: client)
    store = FakeObjectStore()
    p = replace(
        plan(sources=("kabumap",), tickers=("6758", "7203")),
        run_id="kabumap-fixture-acquisition-failure",
    )
    monkeypatch.setattr(sources, "Boto3R2Store", lambda **kwargs: store)
    monkeypatch.setattr(daily, "initialize", lambda *args, **kwargs: p)
    args = [
        "acquire",
        "--source",
        "kabumap",
        "--run-id",
        p.run_id,
    ]
    for requests_made in (2, 0):
        store.events.clear()
        assert sources.main(args) == 1
        if not requests_made:
            assert store.events.count(("GET", staging.stage_key(p, 0))) == 1
        captured = capsys.readouterr()
        assert captured.err == ""
        assert "private-response-body" not in captured.out
        report = json.loads(captured.out)
        assert report["status"] == "acquired_with_failures"
        assert report["attempted_completeness"] is True
        assert report["success_completeness"] is False
        assert report["state_counts"] == {
            "failure": 1,
            "normal_null": 1,
            "success": 0,
            "unattempted": 0,
        }
        (failure_reason,) = set(report["reason_counts"]) - {"all_values_missing"}
        assert report["failure_examples"] == [
            {"cohort_index": 0, "ticker": "6758", "reason": failure_reason}
        ]
        assert report["reason_counts"]["all_values_missing"] == 1
        assert report["provider_requests"] == requests_made
        assert report["failed_http_status_counts"] == (
            {} if http_status == 200 else {str(http_status): 1}
        )
        assert len(client.calls) == 2
    assert len(staging.read_stages(store, p)) == 1


def test_many_failures_keep_full_count_but_only_five_retrievable_examples(monkeypatch):
    timer = Clock()
    monkeypatch.setattr(sources.time, "monotonic", timer.monotonic)
    monkeypatch.setattr(sources.time, "sleep", timer.sleep)
    tickers = tuple(str(code) for code in range(7200, 7206))
    client = Session(timer, [(200, "<html>wrong ticker</html>", {})] * len(tickers))
    monkeypatch.setattr(sources.requests, "Session", lambda: client)
    report = sources.acquire_source(
        FakeObjectStore(),
        plan(sources=("kabumap",), tickers=tickers, cohort_size=2),
        source="kabumap",
    )
    assert report["status"] == "acquired_with_failures"
    assert report["state_counts"]["failure"] == 6
    assert [(row["cohort_index"], row["ticker"]) for row in report["failure_examples"]] == [
        (0, "7200"),
        (0, "7201"),
        (1, "7202"),
        (1, "7203"),
        (2, "7204"),
    ]


@pytest.mark.parametrize(
    ("status", "exit_code"), [("acquired", 0), ("acquired_with_failures", 1), ("blocked", 1)]
)
def test_source_cli_keeps_failed_acquisition_visible(monkeypatch, tmp_path, status, exit_code):
    monkeypatch.setattr(sources, "Boto3R2Store", lambda **kwargs: object())
    monkeypatch.setattr(daily, "initialize", lambda *args, **kwargs: plan())
    monkeypatch.setattr(sources, "acquire_source", lambda *args, **kwargs: {"status": status})
    assert (
        sources.main(
            [
                "acquire",
                "--source",
                "monex",
                "--run-id",
                "monex-test",
            ]
        )
        == exit_code
    )


@pytest.mark.parametrize(
    ("status", "acknowledged", "exit_code", "output"),
    [
        ("acquired", True, 0, "handoff_acknowledged=true\n"),
        ("acquired", False, 0, ""),
        ("acquired_with_failures", True, 1, ""),
    ],
)
def test_acquire_outputs_handoff_proof_only_on_success(
    monkeypatch, tmp_path, status, acknowledged, exit_code, output
):
    p = replace(plan(), run_id="monex-test")
    monkeypatch.setattr(sources, "Boto3R2Store", lambda **kwargs: object())
    monkeypatch.setattr(daily, "initialize", lambda *args, **kwargs: p)
    monkeypatch.setattr(
        sources,
        "acquire_source",
        lambda *args, **kwargs: {
            "status": status,
            "handoff_acknowledged": acknowledged,
        },
    )
    outputs = tmp_path / "outputs"
    outputs.touch()
    monkeypatch.setenv("GITHUB_OUTPUT", str(outputs))
    assert sources.main(["acquire", "--source", "monex", "--run-id", p.run_id]) == exit_code
    assert outputs.read_text() == output


def test_ready_outputs_only_one_selected_source_receipt(independent_plans, monkeypatch, tmp_path):
    store, selected, *_ = independent_plans
    monkeypatch.setattr(sources, "Boto3R2Store", lambda **_: store)
    outputs = tmp_path / "outputs"
    monkeypatch.setenv("GITHUB_OUTPUT", str(outputs))
    assert sources.main(["ready", "--selection-json", json.dumps(selected[1:])]) == 0
    ready, receipt = outputs.read_text().splitlines()
    assert ready == "ready=true"
    assert json.loads(receipt.removeprefix("receipt=")) == {
        "source": "kabumap",
        "status": "ready_for_integration",
        "state_counts": {"success": 2, "normal_null": 0, "failure": 0, "unattempted": 0},
    }
    assert sources.main(["ready", "--selection-json", json.dumps(selected)]) == 0
    assert outputs.read_text().splitlines() == [ready, receipt, "ready=true"]


@pytest.mark.parametrize("partial", [False, True])
@pytest.mark.parametrize("old_binding", [False, True])
def test_sealed_source_inspection_and_acquire_read_no_stage_http_lease_or_db(
    independent_plans, monkeypatch, tmp_path, partial, old_binding
):
    store, selected, handle, database, mirror, directory = independent_plans
    selected = selected[:1]
    one = (store, selected, handle, database, mirror, directory)
    p = staging.read_plan(store, selected[0]["run_id"])
    if old_binding:
        checkpoint, _ = staging.read_stage(store, p, 0)
        p = replace(p, collector_binding="previous-collector")
        rebound = replace(checkpoint, result=replace(checkpoint.result, plan_sha256=p.plan_sha256))
        store.store_object(staging.prefix(p.run_id) + "/plan.json", plan_bytes(p))
        store.store_object(staging.stage_key(p, 0), staging.stage_bytes(p, rebound))
    integrate_ready_plans(one, [p], "sealed-source", confirmed_partial=partial)
    terminal_key = staging.prefix(p.run_id) + "/published.json"
    sealed_bytes = store.values[terminal_key].body
    store.put_keys.clear()
    store.get_keys.clear()
    store.head_keys.clear()

    def forbid(*args, **kwargs):
        pytest.fail("sealed source cannot touch stage/HTTP/lease/DB/current release")

    for name in ("read_stages", "prepare_saved_stages"):
        monkeypatch.setattr(sources, name, forbid)
    for name in (
        "acquire_cohort",
        "require_binding",
        "external_assessment_collect_pair",
    ):
        monkeypatch.setattr(daily, name, forbid)
    monkeypatch.setattr(sources.requests, "Session", forbid)
    monkeypatch.setattr(sources, "Boto3R2Store", lambda **kwargs: store)
    expected = "already_partially_published" if partial else "already_published"
    ready, reports = sources.inspect_ready(store, selected)
    assert ready == []
    assert reports["monex"]["status"] == expected
    assert reports["monex"]["readback"] == "previously_verified"
    assert (
        sources.main(
            [
                "acquire",
                "--source",
                "monex",
                "--run-id",
                p.run_id,
            ]
        )
        == 0
    )
    outputs = tmp_path / "outputs"
    result_path = tmp_path / "source-results.json"
    monkeypatch.setenv("GITHUB_OUTPUT", str(outputs))
    assert (
        sources.main(
            [
                "inspect",
                "--selection-json",
                json.dumps(selected),
                "--report-output",
                str(result_path),
            ]
        )
        == 0
    )
    assert outputs.read_text() == "ready=false\n"
    assert sources.main(["ready", "--selection-json", json.dumps(selected)]) == 0
    assert json.loads(outputs.read_text().splitlines()[-1].removeprefix("receipt=")) == {
        "source": "monex",
        "status": expected,
    }
    assert json.loads(result_path.read_text())["sources"][0]["status"] == expected
    assert store.values[terminal_key].body == sealed_bytes
    assert store.put_keys == []
    assert set(store.get_keys) <= {staging.prefix(p.run_id) + "/plan.json", terminal_key}
    assert not (tmp_path / "unused-cache").exists()


def test_workflow_stages_each_source_without_waiting_for_its_siblings():
    path = Path(__file__).resolve().parents[4] / ".github/workflows/cloud-external-assessment.yml"
    parent = yaml.load(path.read_text(), Loader=yaml.BaseLoader)
    assert parent["on"]["workflow_dispatch"]["inputs"]["operation"]["options"] == [
        "collect",
        "stage_confirmed_partial",
    ]
    assert "publish" not in parent["jobs"]
    source = parent["jobs"]["source"]
    assert source["needs"] == "plan"
    assert source["strategy"]["fail-fast"] == "false"
    assert (
        source["strategy"]["matrix"]["include"] == "${{ fromJSON(needs.plan.outputs.source_runs) }}"
    )
    assert source["uses"] == "./.github/workflows/cloud-external-assessment-source.yml"
    assert source["with"]["run_id"] == "${{ matrix.run_id }}"
    child = yaml.load(
        path.with_name("cloud-external-assessment-source.yml").read_text(), Loader=yaml.BaseLoader
    )
    assert child["concurrency"]["group"] == "external-assessment-acquire-${{ inputs.source }}"
    acquire = child["jobs"]["acquire"]
    assert acquire["concurrency"]["group"] == "source-host-external-${{ inputs.source }}"
    assert "inputs.operation == 'collect'" in acquire["if"]
    assert "cloud-publish" not in str(acquire)
    assert "publish" not in child["jobs"]
    cycle = next(step for step in acquire["steps"] if step.get("id") == "cycle")
    assert "sources resolve" in cycle["run"]
    assert "R2_ACCESS_KEY_ID" not in str(cycle)
    assert acquire["outputs"]["run_id"] == "${{ steps.cycle.outputs.run_id }}"
    assert acquire["outputs"]["observation_date"] == "${{ steps.cycle.outputs.observation_date }}"
    notify = child["jobs"]["notify"]
    assert notify["needs"] == ["acquire", "handoff"]
    assert " ".join(notify["if"].split()) == (
        "${{ always() && github.ref == 'refs/heads/main' && "
        "(contains(needs.*.result, 'failure') || contains(needs.*.result, 'cancelled')) }}"
    )
    notification = notify["steps"][-1]
    assert "needs.acquire.outputs.observation_date" in notification["env"]["ASOF"]
    handoff = child["jobs"]["handoff"]
    assert handoff["needs"] == "acquire"
    assert handoff["outputs"]["receipt"] == "${{ steps.ready.outputs.receipt }}"
    assert notification["env"]["EXTERNAL_RECEIPT"] == "${{ needs.handoff.outputs.receipt }}"
    assert notification["env"]["STAGE_RESULT"] == "${{ needs.handoff.result }}"
    condition = " ".join(handoff["if"].split())
    assert "always()" in condition
    assert "!cancelled()" in condition
    assert "manual_cycle_started == 'true'" in condition
    assert (
        "!(inputs.operation == 'collect' && needs.acquire.result == 'success' && "
        "needs.acquire.outputs.handoff_acknowledged == 'true')"
    ) in condition
    assert (
        child["jobs"]["acquire"]["outputs"]["handoff_acknowledged"]
        == "${{ steps.acquire.outputs.handoff_acknowledged }}"
    )
    ready = next(step for step in handoff["steps"] if step.get("id") == "ready")
    assert "acquisition.external_assessments.sources ready" in ready["run"]
    assert '--selection-json "$SOURCE_RUNS"' in ready["run"]
    assert "needs.acquire.outputs.run_id || inputs.run_id" in ready["env"]["SOURCE_RUNS"]
    assert "--master-asof" not in str(child)
    assert "master_asof" not in str(parent)
    assert "--confirmed-partial" in ready["run"]
    for forbidden in (
        "cloud-publish",
        "publication_lease",
        "pull-market",
        "hydrate-market",
        "publish-lake",
    ):
        assert forbidden not in str(child)


def test_source_cli_exposes_acquisition_handoff_commands_without_opening_a_store(
    monkeypatch, capsys
):
    def forbidden(**kwargs):
        pytest.fail("argument handling constructed a remote store")

    monkeypatch.setattr(sources, "Boto3R2Store", forbidden)
    with pytest.raises(SystemExit) as help_result:
        sources.main(["--help"])
    assert help_result.value.code == 0
    assert "{prepare,resolve,acquire,inspect,ready}" in capsys.readouterr().out
    with pytest.raises(SystemExit) as error:
        sources.main(["unknown-command"])
    assert error.value.code == 2


def test_ready_inspection_is_scoped_and_partial_confirmation_is_single_source(independent_plans):
    store, selected, _, database, _, _ = independent_plans
    before = database.read_bytes()
    ready, reports = sources.inspect_ready(store, selected[:1])
    assert len(ready) == 1
    assert ready[0].plan.sources == ("monex",)
    assert set(reports) == {"monex"}
    assert database.read_bytes() == before
    with pytest.raises(ValueError, match="one exact source"):
        sources.inspect_ready(store, selected, confirmed_partial=True)
