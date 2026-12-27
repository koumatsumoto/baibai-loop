import hashlib
import json
from contextlib import contextmanager
from datetime import UTC, date, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from pydantic import TypeAdapter
from tests.helpers.edinet_native import empty_edinet_input
from tests.helpers.financial_native import seed_empty_financial
from tests.helpers.lake_release import market_store
from tests.helpers.master_calendar_native import pinned_jp_listing
from tests.helpers.model_generation import empty_selection, generation, publish_generation
from tests.helpers.r2_store import MemoryR2Store

import baibai_jobs.integration.models as job
from baibai_engine.data_collection.receipts.native_sources.store import initialize_database
from baibai_engine.machine_analysis.generation.contracts import (
    GeneratedModel,
    GenerationMetadata,
    GenerationSubject,
    InputSnapshot,
    ModelGenerationStream,
)
from baibai_engine.machine_analysis.generation.edinet_inputs import read_edinet_input
from baibai_engine.machine_analysis.generation.query import read_generation
from baibai_engine.machine_analysis.models.company_financials.earnings import EarningsPrice
from baibai_engine.machine_analysis.screening.discovery_contract import discovery_publication_id
from baibai_engine.machine_analysis.screening.selection_query import read_publication
from baibai_engine.machine_analysis.screening.selection_store import ScreeningSelectionStore
from baibai_engine.storage.snapshots.keys import current_release_pointer_key, release_manifest_key
from baibai_engine.storage.snapshots.models import canonical_lake_model_bytes
from baibai_engine.storage.snapshots.release import (
    LakeReleasePointer,
    MachineMember,
    MachineMembers,
    machine_member_key,
)
from baibai_jobs.observability.discord import render_generation


@pytest.fixture
def integration(tmp_path, monkeypatch):
    events = []
    economic = tmp_path / "economic"
    initialize_database(economic).close()
    market = market_store(tmp_path / "market")
    prepared = SimpleNamespace(
        receipt_set=None,
        release=SimpleNamespace(release_id="new-release"),
        serving=SimpleNamespace(pointer=None),
        release_sha256="a" * 64,
        source_snapshot=SimpleNamespace(path=market, sealed_at=datetime(2026, 10, 25, tzinfo=UTC)),
        price_identity=None,
        margin_alerts_identity=None,
        short_sale_reports_identity=None,
        calendar_identity=InputSnapshot(
            kind="native_l1",
            reference="calendar-native-fixed",
            sha256=hashlib.sha256(b"{}").hexdigest(),
            descriptor={},
        ),
    )

    @contextmanager
    def prepare(**kwargs):
        events.append("prepare")
        prepared.edinet_input = read_edinet_input(kwargs["store"], kwargs["edinet_input"])
        yield prepared
        events.append("release-snapshot")

    retain = job.EconomicInputSession.retain
    rebuild = job.EconomicInputSession.rebuild

    def retain_input(*args, **kwargs):
        events.append("retain")
        return retain(*args, **kwargs)

    def rebuild_input(*args, **kwargs):
        events.append("rebuild")
        return rebuild(*args, **kwargs)

    def generate(**kwargs):
        events.append("generate")
        assert kwargs["growth_start"] == arguments["growth_start"]
        assert kwargs["market_snapshot"] is prepared.source_snapshot
        assert kwargs["edinet_input"] is prepared.edinet_input
        assert kwargs["evaluation_time"] >= prepared.source_snapshot.sealed_at
        assert kwargs["price_identity"] is prepared.price_identity
        assert kwargs["current_master"] is arguments["current_master"]
        assert kwargs["calendar_identity"] is prepared.calendar_identity
        assert kwargs["margin_alerts_identity"] is prepared.margin_alerts_identity
        assert kwargs["short_sale_reports_identity"] is prepared.short_sale_reports_identity
        assert kwargs["market_release"].release_id == "new-release"
        fixed = kwargs["economic_input"]
        assert fixed.identity.kind == "native_l1"
        assert fixed.as_of == kwargs["as_of"]
        assert fixed.evaluation_time == kwargs["evaluation_time"]
        assert set(fixed.context) == {"reading", "tradingview_market"}
        return ModelGenerationStream(
            metadata=GenerationMetadata(
                schema_version=2,
                generation_id=kwargs["generation_id"],
                as_of=kwargs["as_of"],
                evaluation_time=datetime(2026, 10, 25, tzinfo=UTC),
                producer_recipe_sha256=kwargs["producer_recipe_sha256"],
                inputs={
                    "market": InputSnapshot(
                        kind="lake_release", reference="new-release", sha256="a" * 64
                    ),
                    "economic": fixed.identity,
                    "calendar": kwargs["calendar_identity"],
                    **(
                        {"edinet": kwargs["edinet_input"].identity}
                        if kwargs["edinet_input"]
                        else {}
                    ),
                },
                subject_plan={
                    "1234": GenerationSubject(
                        scope="stock", model_ids=("company_financials", "market_context")
                    ),
                    "5678": GenerationSubject(scope="stock", model_ids=("company_financials",)),
                    "market:global": GenerationSubject(
                        scope="market", model_ids=("social_trends",)
                    ),
                },
            ),
            subjects=("1234", "5678"),
            models=iter(
                (
                    GeneratedModel(
                        model_id="company_financials",
                        subject="1234",
                        calculation_revision="v1",
                        payload={
                            "expected_price_date": "2026-10-23",
                            "earnings_price": TypeAdapter(EarningsPrice).dump_python(
                                EarningsPrice(
                                    as_of=date(2026, 10, 23),
                                    earnings_yield=0.1,
                                    price_date=date(2026, 10, 23),
                                    price_yen=100.0,
                                    shares_ex_treasury=100.0,
                                    market_cap_yen=10000.0,
                                    profit_ttm_yen=1000.0,
                                    statement_basis="consolidated",
                                    profit_components=(),
                                    unavailable_reason=None,
                                ),
                                mode="json",
                            ),
                            "financial": {"pbr": 0.5, "market_cap": 10000.0},
                        },
                    ),
                    GeneratedModel(
                        model_id="market_context",
                        subject="1234",
                        calculation_revision="v1",
                        payload={"master": {"name": "合成企業", "sector_33": "情報・通信業"}},
                    ),
                )
            ),
        )

    def stage(received, *, store, **_options):
        assert received is prepared
        events.append("stage")
        return "candidate", SimpleNamespace(as_dict=lambda: {"release_id": "new-release"})

    def publish(*, staged, prepared, release_prepared, runs, while_held, **_kwargs):
        assert staged == "candidate"
        assert prepared.source_snapshot.path == market
        assert events[-1] == "stage"
        release_prepared()
        assert events[-1] == "release-snapshot"
        assert read_publication(path=runs).selection_id == (
            "selection-models-new-release-opportunity-discovery-v6"
        )
        while_held()
        events.append("publish")
        return {"superseded_members_removed": True}

    monkeypatch.setattr(job, "_load_handle", lambda path: object())
    monkeypatch.setattr(job, "verify_held", lambda store, handle: events.append("lease"))
    monkeypatch.setattr(job, "prepare_market_lake", prepare)
    monkeypatch.setattr(job.EconomicInputSession, "retain", retain_input)
    monkeypatch.setattr(job.EconomicInputSession, "rebuild", rebuild_input)
    monkeypatch.setattr(job, "read_and_generate_models", generate)
    monkeypatch.setattr(job, "stage_prepared_market_lake", stage)
    monkeypatch.setattr(job, "_publish_machine", publish)
    store = MemoryR2Store()
    seed_empty_financial(store, tmp_path / "financial-native", date(2026, 10, 23))
    arguments = dict(
        store=store,
        edinet_input=empty_edinet_input(store, tmp_path),
        market=market,
        economic=economic,
        runs=tmp_path / "runs",
        mirror=tmp_path / "mirror",
        as_of=date(2026, 10, 23),
        current_master=pinned_jp_listing(as_of=date(2026, 10, 23)),
        lease_handle=tmp_path / "lease",
        growth_start=date(2023, 10, 23),
    )
    return arguments, events


@pytest.mark.parametrize("growth_start", [None, date(2023, 10, 23)])
def test_models_policy_and_lake_share_the_same_fixed_inputs_without_web(integration, growth_start):
    arguments, events = integration
    arguments["growth_start"] = growth_start
    result = job.integrate_models(**arguments)
    assert result["models_ready"] is True
    assert result["machine"]["local_runs_refreshed"] is True
    publication = read_publication(path=arguments["runs"])
    assert read_publication(path=arguments["runs"]).selection_id == result["selection_id"]
    assert result["screening_publications"] == {
        "JP": {
            "selection_id": publication.selection_id,
            "generation_id": publication.generation.generation_id,
            "model_as_of": publication.generation.as_of.isoformat(),
            "evaluation_time": publication.generation.evaluation_time.isoformat(),
            "published_at": publication.published_at.isoformat(),
        },
        "US": None,
    }
    assert publication.selection.result.policy.method == "opportunity-discovery-v6"
    assert result["selection_method"] == "opportunity-discovery-v6"
    assert (
        not {"screening_status", "market_updated", "delta_measured", "entered", "exited"}
        & result.keys()
    )
    assert "candidate_count" not in result
    assert result["screening_summary"]["planned_stocks"] == 2
    assert result["company_count"] == 2
    assert result["model_count"] == 2
    assert render_generation(result) == [
        "日本株のモデル生成: 2社 / 2件 / 探索母集団2社（財務と終値を確認できた企業のみ）",
        "日本株の価格観測: 適格0/2社",
        "米国株選抜（Runs）: この世代には未採用",
    ]
    assert result["screening_price_inputs"]["valid_count"] == 0
    assert result["screening_price_inputs"]["universe_count"] == 2
    assert result["growth_start"] == (None if growth_start is None else growth_start.isoformat())
    assert events == [
        "lease",
        "prepare",
        "retain",
        "rebuild",
        "generate",
        "stage",
        "release-snapshot",
        "lease",
        "publish",
    ]
    stored = read_generation(result["generation_id"], path=arguments["runs"])
    assert stored.inputs["market"].reference == result["lake"]["release_id"]
    assert stored.inputs["economic"].sha256 == result["economic_input_sha256"]
    assert stored.inputs["calendar"].reference == "calendar-native-fixed"


def test_generation_failure_does_not_publish_or_save_a_partial_run(integration, monkeypatch):
    arguments, events = integration

    def fail(**kwargs):
        raise ValueError("invalid model input")

    monkeypatch.setattr(job, "read_and_generate_models", fail)
    with pytest.raises(ValueError, match="invalid model input"):
        job.integrate_models(**arguments)
    assert "publish" not in events
    assert not arguments["runs"].exists()


def test_missing_current_jp_selection_cannot_publish_the_next_runs(integration, monkeypatch):
    arguments, events = integration
    monkeypatch.setattr(ScreeningSelectionStore, "publish", lambda *_: False)
    with pytest.raises(
        job.LakePublishError, match="Runs lacks the selection for the selected Lake"
    ):
        job.integrate_models(**arguments)
    assert "stage" not in events
    assert "publish" not in events
    assert not arguments["runs"].exists()


def test_failed_lake_stage_cannot_switch_the_machine_head(integration, monkeypatch):
    arguments, events = integration

    def fail(*args, **kwargs):
        raise ValueError("publication failed")

    monkeypatch.setattr(job, "stage_prepared_market_lake", fail)
    with pytest.raises(ValueError, match="publication failed"):
        job.integrate_models(**arguments)
    assert "publish" not in events


@pytest.mark.parametrize("start", [None, "2020-01-01"])
def test_cli_does_not_implicitly_truncate_growth_history(tmp_path, monkeypatch, start):
    received = []
    monkeypatch.setattr(job, "Boto3R2Store", lambda **kwargs: MemoryR2Store())
    monkeypatch.setattr(job, "read_machine_current", lambda store: object())

    def integrate(**kwargs):
        received.append(kwargs["growth_start"])
        return {"models_ready": True}

    monkeypatch.setattr(job, "integrate_models", integrate)
    pinned_jp_listing(as_of=date(2026, 10, 23), output=tmp_path / "listing.json")
    arguments = [
        "--asof",
        "2026-10-23",
        "--lease-handle",
        str(tmp_path / "lease"),
        "--current-listing-master",
        str(tmp_path / "listing.json"),
        "--notice-output",
        str(tmp_path / "notice.json"),
    ]
    if start is not None:
        arguments += ["--growth-start", start]
    assert job.main(arguments) == 0
    assert received == [None if start is None else date.fromisoformat(start)]


@pytest.mark.parametrize("ok", [False, True])
def test_daily_attempt_is_stamped_only_on_a_successful_model_notice(tmp_path, monkeypatch, ok):
    monkeypatch.setenv("GITHUB_REPOSITORY", "owner/repo")
    monkeypatch.setenv("GITHUB_REF", "refs/heads/main")
    monkeypatch.setenv(
        "GITHUB_WORKFLOW_REF",
        "owner/repo/.github/workflows/cloud-daily-batch-current.yml@refs/heads/main",
    )
    monkeypatch.setenv("GITHUB_RUN_ID", "12345")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "2")
    monkeypatch.setattr(job, "Boto3R2Store", lambda **_: MemoryR2Store())
    monkeypatch.setattr(job, "read_machine_current", lambda store: object())

    def integrated(**kwargs):
        if not ok:
            raise ValueError("synthetic model failure")
        return {
            "models_ready": True,
            "lake": {"release_id": "fixed", "release_manifest_sha256": "b" * 64},
        }

    monkeypatch.setattr(job, "integrate_models", integrated)
    notice = tmp_path / "notice.json"
    pinned_jp_listing(as_of=date(2026, 10, 23), output=tmp_path / "listing.json")
    status = job.main(
        [
            "--asof",
            "2026-11-19",
            "--lease-handle",
            str(tmp_path / "lease"),
            "--current-listing-master",
            str(tmp_path / "listing.json"),
            "--notice-output",
            str(notice),
            "--daily-origin",
        ]
    )
    saved = json.loads(notice.read_bytes())
    assert (status == 0) is ok
    assert saved["models_ready"] is ok
    assert saved.get("daily_run") == ("12345-2" if ok else None)


def test_lazy_generation_failure_stops_selection_and_publication(integration, monkeypatch):
    arguments, events = integration
    generate = job.read_and_generate_models

    def late_failure(**kwargs):
        original = generate(**kwargs)

        def rows():
            yield next(original.models)
            raise ValueError("late calculation failure")

        return ModelGenerationStream(original.metadata, original.subjects, rows())

    def forbidden(*args, **kwargs):
        raise AssertionError("must not continue after failed generation")

    monkeypatch.setattr(job, "read_and_generate_models", late_failure)
    monkeypatch.setattr(job, "evaluate_discovery_rows", forbidden)
    monkeypatch.setattr(job, "stage_prepared_market_lake", forbidden)
    with pytest.raises(ValueError, match="late calculation failure"):
        job.integrate_models(**arguments)
    assert "publish" not in events
    assert not arguments["runs"].exists()


def test_models_retain_applied_edinet_input_without_current_heads(
    integration, tmp_path, monkeypatch
):
    from tests.jobs.integration.test_edinet_metric_rebuild import AT, sources

    from baibai_engine.data_collection.providers.edinet.archive_native import HEAD_KEY as ARCHIVES
    from baibai_engine.data_collection.providers.edinet.list_native import HEAD_KEY as LISTS
    from baibai_engine.machine_analysis.generation.edinet_inputs import retain_edinet_input

    arguments, _ = integration
    store, _, _, lists, archives = sources(tmp_path / "edinet")
    saved = retain_edinet_input(store, lists, archives, selected_at=AT)
    seed_empty_financial(store, tmp_path / "edinet-financial-native", date(2026, 10, 23))
    del store.values[LISTS]
    del store.values[ARCHIVES]
    store.get_keys.clear()
    store.head_keys.clear()
    prepare = Mock(wraps=job.prepare_market_lake)
    monkeypatch.setattr(job, "prepare_market_lake", prepare)
    result = job.integrate_models(**{**arguments, "store": store, "edinet_input": saved})
    assert prepare.call_args.kwargs["edinet_input"] == saved
    generated = read_generation(result["generation_id"], path=arguments["runs"])
    assert generated.inputs["edinet"] == saved
    metadata_keys = [key for key in store.get_keys if key.startswith("fixed-inputs/edinet/v1/")]
    assert len(metadata_keys) == len(set(metadata_keys)) == 3
    assert set(metadata_keys).isdisjoint(store.head_keys)
    assert LISTS not in store.get_keys
    assert ARCHIVES not in store.get_keys
    assert not any(key.endswith((".zip", ".body.gz")) for key in store.get_keys)


def test_native_models_require_the_applied_pair_before_preparing_any_release(
    integration, monkeypatch
):
    arguments, events = integration
    monkeypatch.setenv("BAIBAI_EDINET_LIST_NATIVE", "false")
    with pytest.raises(ValueError, match="requires its fixed EDINET input"):
        job.integrate_models(**{**arguments, "edinet_input": None})
    assert "prepare" not in events
    assert "generate" not in events
    assert "publish" not in events


@pytest.mark.parametrize("same_date", [True, False])
def test_cli_passes_the_applied_edinet_input_only_for_its_date(tmp_path, monkeypatch, same_date):
    from tests.jobs.integration.test_edinet_metric_rebuild import AT, sources

    from baibai_engine.machine_analysis.generation.edinet_inputs import retain_edinet_input

    store, _, _, lists, archives = sources(tmp_path / "edinet")
    saved = retain_edinet_input(store, lists, archives, selected_at=AT)
    report = tmp_path / "applied.json"
    report.write_text(
        json.dumps({"asof": "2026-10-23", "edinet_input": saved.model_dump(mode="json")})
    )
    seen = []
    monkeypatch.setattr(job, "Boto3R2Store", lambda **_: store)
    monkeypatch.setattr(job, "read_machine_current", lambda store: object())
    monkeypatch.setattr(
        job,
        "integrate_models",
        lambda **kwargs: seen.append(kwargs["edinet_input"]) or {"models_ready": True},
    )
    pinned_jp_listing(as_of=date(2026, 10, 23), output=tmp_path / "listing.json")
    result = job.main(
        [
            "--asof",
            "2026-10-23" if same_date else "2026-10-24",
            "--lease-handle",
            str(tmp_path / "lease"),
            "--current-listing-master",
            str(tmp_path / "listing.json"),
            "--notice-output",
            str(tmp_path / "notice.json"),
            "--integration-report",
            str(report),
        ]
    )
    assert result == (0 if same_date else 1)
    assert seen == ([saved] if same_date else [])


@pytest.mark.parametrize("has_pointer", [False, True])
def test_comparison_evidence_uses_only_previous_serving_pointer(
    integration, monkeypatch, has_pointer
):
    arguments, _ = integration
    prepare = job.prepare_market_lake
    generate = Mock(wraps=job.read_and_generate_models)
    monkeypatch.setattr(job, "read_and_generate_models", generate)
    pointer = SimpleNamespace(release_id="canonical-serving", manifest_sha256="b" * 64)

    @contextmanager
    def with_serving(**kwargs):
        with prepare(**kwargs) as prepared:
            prepared.serving.pointer = pointer if has_pointer else None
            yield prepared

    monkeypatch.setattr(job, "prepare_market_lake", with_serving)
    job.integrate_models(**arguments)
    source = generate.call_args.kwargs["comparison_evidence"]
    if has_pointer:
        assert source.market == InputSnapshot(
            kind="lake_release", reference="canonical-serving", sha256="b" * 64
        )
        assert source.runs == arguments["runs"]
        assert source.market.reference != generate.call_args.kwargs["market_release"].release_id
    else:
        assert source is None


@pytest.mark.parametrize(
    "case",
    [
        "matching",
        "unverified",
        "wrong_id",
        "wrong_sha",
        "no_retained",
        "other_dataset",
        "no_pointer",
    ],
)
def test_monex_previous_evidence_requires_the_exact_verified_retained_raw_prefix(tmp_path, case):
    pointer = SimpleNamespace(release_id="canonical-serving", manifest_sha256="b" * 64)
    raw = Mock(return_value=SimpleNamespace(data_as_of=date(2026, 10, 23)))
    retained = SimpleNamespace(
        release_id="other" if case == "wrong_id" else pointer.release_id,
        manifest_sha256="c" * 64 if case == "wrong_sha" else pointer.manifest_sha256,
        dataset_manifest=raw,
    )
    prepared = SimpleNamespace(
        serving=SimpleNamespace(pointer=None if case == "no_pointer" else pointer),
        retained_base=None if case == "no_retained" else retained,
        retained_datasets=frozenset(
            {"other_dataset" if case == "other_dataset" else "equity_web.source_responses"}
        ),
    )
    evidence = job._saved_comparison_evidence(
        prepared, tmp_path / "runs.sqlite", verified_pair=case != "unverified"
    )
    if case == "no_pointer":
        assert evidence is None
    else:
        assert evidence.market.reference == pointer.release_id
        assert evidence.market.sha256 == pointer.manifest_sha256
        assert evidence.retained_equity_through == (
            date(2026, 10, 23) if case == "matching" else None
        )
    assert raw.call_count == int(case == "matching")


@pytest.mark.parametrize("advance", ["same-date", "stage-failure", "switch-failure"])
def test_next_runs_keeps_only_new_publication_after_success(integration, monkeypatch, advance):
    arguments, _ = integration
    store = arguments["store"]
    path = arguments["runs"]
    policies = ScreeningSelectionStore(path)
    for identity in ("prior", "same-date-retry"):
        item = generation().model_copy(update={"generation_id": identity})
        publish_generation(item, path=path)
        policies.publish(discovery_publication_id(identity), empty_selection(identity))
    # Same-as-of corrections/retries still produce a distinct current publication.
    members = MachineMembers(
        market=MachineMember(key=machine_member_key("a" * 32, "market"), etag="m", size=1),
        runs=MachineMember(key=machine_member_key("a" * 32, "runs"), etag="r", size=1),
    )
    old_pointer = LakeReleasePointer(
        pointer_version=2,
        release_id="prior",
        manifest_key=release_manifest_key(release_id="prior"),
        manifest_sha256="b" * 64,
        machine=members,
    )
    pointer_key = current_release_pointer_key()
    store.store_object(pointer_key, canonical_lake_model_bytes(old_pointer))
    previous = job.read_pointer_snapshot(store)
    before = path.read_bytes()
    stage, publish = job.stage_prepared_market_lake, job._publish_machine

    def stage_next(*args, **kwargs):
        assert path.read_bytes() == before
        if advance == "stage-failure":
            raise ValueError("synthetic failure before switch")
        return stage(*args, **kwargs)

    def publish_next(**kwargs):
        assert path.read_bytes() == before
        candidate = kwargs["runs"]
        assert candidate != path
        assert read_generation("prior", path=candidate) is None
        assert read_generation("same-date-retry", path=candidate) is None
        assert read_publication(path=candidate).generation.as_of == arguments["as_of"]
        if advance == "switch-failure":
            raise ValueError("synthetic failure before switch")
        return publish(**kwargs)

    monkeypatch.setattr(job, "stage_prepared_market_lake", stage_next)
    monkeypatch.setattr(job, "_publish_machine", publish_next)
    if advance.endswith("failure"):
        with pytest.raises(ValueError, match="failure before switch"):
            job.integrate_models(**arguments)
        current = job.read_pointer_snapshot(store)
        assert current == previous
        assert current.payload == previous.payload
        assert path.read_bytes() == before
        return

    result = job.integrate_models(**arguments)
    assert result["models_ready"] is True
    assert read_generation(result["generation_id"], path=path).as_of == arguments["as_of"]
    assert read_publication(path=path, selection_id=result["selection_id"], market="JP") is not None
    assert read_publication(path=path, selection_id="selection-prior", market="JP") is None
    assert (
        read_publication(path=path, selection_id="selection-same-date-retry", market="JP") is None
    )


@pytest.mark.parametrize("suffix", ["-wal", "-journal", "-shm"])
def test_runs_target_with_sidecar_leaves_previous_working_files_untouched(integration, suffix):
    arguments, events = integration
    runs = arguments["runs"]
    publish_generation(generation(), path=runs)
    previous = runs.read_bytes()
    sidecar = runs.with_name(runs.name + suffix)
    sidecar.write_bytes(b"another SQLite user's sidecar")
    with pytest.raises(ValueError, match="close local SQLite users"):
        job.integrate_models(**arguments)
    assert events == ["lease"]
    assert runs.read_bytes() == previous
    assert sidecar.read_bytes() == b"another SQLite user's sidecar"


def test_local_refresh_failure_after_publish_keeps_the_previous_file_and_report(
    integration, monkeypatch, capsys
):
    arguments, events = integration
    runs = arguments["runs"]
    publish_generation(generation(), path=runs)
    previous = runs.read_bytes()
    replace_file = Path.replace

    def fail_local_replace(source, target):
        if target == runs:
            assert events[-1] == "publish"
            raise PermissionError("synthetic rename failure")
        return replace_file(source, target)

    monkeypatch.setattr(Path, "replace", fail_local_replace)
    result = job.integrate_models(**arguments)
    assert result["models_ready"] is True
    assert result["machine"]["local_runs_refreshed"] is False
    assert result["machine"]["superseded_members_removed"] is True
    assert "machine published; local Runs refresh failed" in capsys.readouterr().err
    assert runs.read_bytes() == previous


def test_cli_cannot_bootstrap_from_a_missing_or_Lake_only_head(tmp_path, monkeypatch):
    store = MemoryR2Store()
    monkeypatch.setattr(job, "Boto3R2Store", lambda **_: store)
    integrate = Mock(side_effect=AssertionError("normal CLI must never bootstrap"))
    monkeypatch.setattr(job, "integrate_models", integrate)
    notice = tmp_path / "notice.json"
    pinned_jp_listing(as_of=date(2026, 10, 23), output=tmp_path / "listing.json")
    assert (
        job.main(
            [
                "--asof",
                "2026-10-23",
                "--lease-handle",
                str(tmp_path / "lease"),
                "--current-listing-master",
                str(tmp_path / "listing.json"),
                "--notice-output",
                str(notice),
            ]
        )
        == 1
    )
    assert json.loads(notice.read_bytes())["models_ready"] is False
    integrate.assert_not_called()
    assert not store.put_keys


def test_effective_date_admits_the_us_close_that_the_delayed_date_loses(tmp_path):
    from baibai_jobs.integration.workflow_inputs import daily_effective_date

    late = date(2026, 12, 24)
    effective = date.fromisoformat(
        daily_effective_date(late.isoformat(), "", '{"model_as_of":"2026-12-25"}')
    )
    assert not job._industry_applies_to_jp(tmp_path / "unused", us_session=late, as_of=late)
    assert job._industry_applies_to_jp(tmp_path / "unused", us_session=late, as_of=effective)
