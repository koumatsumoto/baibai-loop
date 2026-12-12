from __future__ import annotations

import json
from dataclasses import replace

import pytest
from tests.helpers.external_assessment_stages import FakeObjectStore, plan, seed_stage

import baibai_jobs.acquisition.external_assessments.daily as daily
import baibai_jobs.acquisition.external_assessments.staging as staging
from baibai_jobs.acquisition.external_assessments.cohorts import new_result


def test_history_cli_exposes_read_commands_without_opening_a_store(monkeypatch, capsys):
    monkeypatch.setattr(
        daily, "Boto3R2Store", lambda **kwargs: pytest.fail("argument handling opened R2")
    )
    with pytest.raises(SystemExit) as help_result:
        daily.main(["--help"])
    assert help_result.value.code == 0
    assert "{status,terminal}" in capsys.readouterr().out
    with pytest.raises(SystemExit) as error:
        daily.main(["audit", "--run-id", "external-assessment-daily-2026-10-11"])
    assert error.value.code == 2


@pytest.mark.parametrize("with_stage", [False, True])
def test_history_status_reads_only_the_requested_plan(monkeypatch, capsys, with_stage):
    p = (
        plan(sources=("monex", "rakuten"))
        if with_stage
        else replace(plan(), run_id="external-assessment-daily-monex-2026-10-11")
    )
    store = FakeObjectStore()
    monkeypatch.setattr(daily, "Boto3R2Store", lambda **kwargs: store)
    monkeypatch.setattr(daily, "initialize", lambda *args, **kwargs: pytest.fail("refreeze"))

    def status():
        before = dict(store.objects)
        store.puts.clear()
        store.events.clear()
        assert daily.main(["status", "--run-id", p.run_id]) == 0
        assert {key for _, key in store.events} == {staging.prefix(p.run_id) + "/plan.json"}
        assert store.objects == before
        assert store.puts == []
        return json.loads(capsys.readouterr().out)

    assert status() == {"plan_exists": False}
    staging.save_new_plan(store, p)
    if with_stage:
        seed_stage(store, p, new_result(p, 0))
    assert status() == {"plan_exists": True}
