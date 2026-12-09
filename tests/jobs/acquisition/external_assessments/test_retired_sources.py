"""廃止した数値sourceは取得せず、保存済みplan/receiptの読取契約は残す。"""

import json
from dataclasses import replace
from pathlib import Path

import pytest
import yaml
from tests.helpers.external_assessment_publication import (
    RECEIVED,
    _stage,
    pair_responses,
    prepare_plan,
)
from tests.helpers.external_assessment_stages import FakeObjectStore, plan
from tests.helpers.r2_store import MemoryR2Store

from baibai_engine.machine_analysis.observations.external_assessments.normalization import (
    kabumap,
)
from baibai_engine.machine_analysis.observations.external_assessments.normalization.decode import (
    decode_attempt,
)
from baibai_jobs.acquisition.external_assessments import (
    cli,
    collection,
    daily,
    sources,
    staging,
)
from baibai_jobs.acquisition.external_assessments.cohorts import load_plan, plan_bytes
from baibai_jobs.integration import external_assessment_ready as ready

# Captured before retirement of Rakuten and Minkabu.
_MONEX_BINDING = "47eb0e52e995cae364a846f82de9b3e6f87cc49ecf2dcdf3f1e8a50bcecc7c5c"
_KABUMAP_V4_BINDING = "b931958e8f39f2afd7c16ec1c5f00ee903714f35da35324cd331a87f9d68d65d"

_KABUMAP_V5_BINDING = "bb0d841f1cb4eaf5b2a9a15b1944835e088aedf67fc59a42f695c4ec15a1f0ed"


@pytest.mark.parametrize("source", ["rakuten", "minkabu"])
def test_retired_source_cannot_start_http_or_initialize_a_store(monkeypatch, source):
    def forbidden(*args, **kwargs):
        pytest.fail("retired acquisition touched HTTP or the store")

    monkeypatch.setattr(collection.requests, "Session", forbidden)
    monkeypatch.setattr(daily, "read_plan", forbidden)
    monkeypatch.setattr(sources, "Boto3R2Store", forbidden)
    with pytest.raises(ValueError, match="supported source"):
        collection.collect(("7203",), sources=(source,))
    with pytest.raises(ValueError, match="supported source"):
        collection.collect_pair("7203", source=source)
    with pytest.raises(ValueError, match="unsupported"):
        collection.collector_binding(source=source)
    with pytest.raises(ValueError, match="unknown source"):
        sources.selection(source=source, batch_id="manual", created_at=None)
    with pytest.raises(ValueError, match="unsupported acquisition source"):
        daily.initialize(
            object(),
            run_id="retired",
            source=source,
        )
    for main, args in (
        (cli.main, ["collect", "--source", source]),
        (sources.main, ["prepare", "--source", source, "--batch-id", "manual"]),
    ):
        with pytest.raises(SystemExit) as error:
            main(args)
        assert error.value.code == 2


@pytest.mark.parametrize("source", ["rakuten", "minkabu"])
def test_retained_plan_is_readable_but_unattempted_pairs_cannot_resume(monkeypatch, source):
    saved = plan(sources=(source,))
    payload = plan_bytes(saved)
    assert plan_bytes(load_plan(payload)) == payload
    selection = [{"source": source, "run_id": f"{source}-historical"}]
    assert sources.read_selection(json.dumps(selection)) == selection
    store = FakeObjectStore()
    staging.save_new_plan(store, saved)
    before = store.objects.copy()
    monkeypatch.setattr(collection.requests, "Session", lambda: pytest.fail("retired HTTP"))
    with pytest.raises(ValueError, match="unsupported external assessment source"):
        daily.acquire_cohort(store, saved, 0)
    assert store.objects == before


@pytest.mark.parametrize("source", ["rakuten", "minkabu"])
def test_retired_handoff_is_inspectable_but_excluded_from_write_and_daily_integration(
    monkeypatch, source
):
    store = MemoryR2Store()
    old = replace(plan(sources=(source,)), run_id=f"{source}-historical")
    staging.save_new_plan(store, old)
    originals = pair_responses(source, "7203", received_at_utc=RECEIVED)
    _stage(
        store,
        old,
        0,
        [(source, "7203", "observed", originals[0].attempt_id, decode_attempt(originals), 200)],
        originals,
    )
    # 旧sourceが有効だった状態で保存済みの引渡しを作り、廃止後の経路を通す。
    with monkeypatch.context() as before_retirement:
        before_retirement.setattr(ready, "SOURCES", (*collection.SOURCES, source))
        ref = ready.save_ready(store, prepare_plan(store, old))

    before = store.values.copy()
    monkeypatch.setattr(sources, "Boto3R2Store", lambda **_: store)
    args = ["--selection-json", json.dumps([{"source": source, "run_id": old.run_id}])]
    assert sources.main(["inspect", *args]) == 0
    assert sources.main(["ready", *args]) == 1
    store.get_keys.clear()
    assert ready.available_ready(store) == ([], [])
    with pytest.raises(ValueError, match="only a current external assessment source"):
        ready.load_ready(store, ref)
    assert not any("/confirmed-stages/" in key for key in store.get_keys)
    assert store.values == before


def test_retiring_other_sources_preserves_monex_binding():
    assert collection.collector_binding(source="monex") == _MONEX_BINDING


def test_retiring_other_sources_preserves_historical_kabumap_v4_binding(monkeypatch):
    monkeypatch.setattr(kabumap, "PARSER_VERSION", "kabumap-quants-4")
    assert collection.collector_binding(source="kabumap") == _KABUMAP_V4_BINDING


def test_kabumap_v5_binding_does_not_resume_a_pending_v4_plan(monkeypatch):
    assert kabumap.PARSER_VERSION == "kabumap-quants-5"
    current = plan(sources=("kabumap",))
    assert current.collector_binding == _KABUMAP_V5_BINDING

    saved = replace(current, collector_binding=_KABUMAP_V4_BINDING)
    store = FakeObjectStore()
    staging.save_new_plan(store, saved)
    assert staging.read_plan(store, saved.run_id) == saved
    before = store.objects.copy()
    store.events.clear()
    monkeypatch.setattr(sources.requests, "Session", lambda: pytest.fail("v4 plan touched HTTP"))

    with pytest.raises(ValueError, match="collector binding changed"):
        sources.acquire_source(store, saved, source="kabumap")

    assert store.objects == before
    assert all(key != staging.stage_key(saved, 0) for _, key in store.events)


def test_workflow_offers_only_active_sources():
    root = Path(__file__).resolve().parents[4]
    workflow = yaml.load(
        (root / ".github/workflows/cloud-external-assessment.yml").read_text(),
        Loader=yaml.BaseLoader,
    )
    assert workflow["on"]["workflow_dispatch"]["inputs"]["source"]["options"] == [
        "all",
        "monex",
        "kabumap",
    ]
    selected, _ = sources.selection(source="all", batch_id="manual", created_at=None)
    assert [item["source"] for item in selected] == ["monex", "kabumap"]
