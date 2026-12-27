"""A true legacy compact Machine is carried once, without consuming pending sources."""

from __future__ import annotations

import json
import sqlite3
from collections import Counter
from contextlib import closing, nullcontext
from dataclasses import replace
from datetime import timedelta
from hashlib import sha256

import pytest
from tests.helpers.edinet_native import empty_edinet_input
from tests.helpers.financial_native import fixed_empty_financial_input, seed_empty_financial
from tests.helpers.lake_release import market_store
from tests.helpers.legacy_receipt_fixture import legacy_market_schema as _legacy_schema
from tests.helpers.legacy_receipt_fixture import seed_legacy_responses
from tests.helpers.master_calendar_native import pinned_jp_listing, seed_calendar
from tests.helpers.model_generation import publish_machine_generation, saved_selection_wire
from tests.helpers.native_margin_sources import seed_short_reports
from tests.helpers.price_native import seed_prices
from tests.helpers.r2_store import MemoryR2Store
from tests.jobs.integration.test_us_financial_publication import _financial_input
from tests.jobs.publication.test_receipt_set_monex_generation import (
    _AT,
    _DAY,
    _EVALUATED,
    _generation,
    _market_inputs,
    _page,
)
from tests.jobs.publication.test_receipt_set_owner import _objects, _plan_for_receipts, _Source

from baibai_engine.cli.investment_judgment import main as judgment
from baibai_engine.cli.opportunity import main as opportunity
from baibai_engine.data_collection.receipts.native_sources.store import initialize_database
from baibai_engine.data_collection.receipts.public_pages.receipt_set import (
    ReceiptHeader,
    insert_receipt_header,
)
from baibai_engine.data_collection.receipts.public_pages.receipts import snapshot_response_row
from baibai_engine.data_collection.receipts.public_pages.snapshot_contracts import (
    EQUITY_WEB_RECEIPT_HEADERS as HEADER,
)
from baibai_engine.data_collection.receipts.public_pages.snapshot_contracts import (
    EQUITY_WEB_SOURCE_RESPONSES as RAW,
)
from baibai_engine.machine_analysis.generation.contracts import InputSnapshot, ModelGenerationStream
from baibai_engine.machine_analysis.generation.query import read_generation
from baibai_engine.machine_analysis.generation.store import ModelGenerationStore
from baibai_engine.machine_analysis.models.company_growth.models import InputRelease
from baibai_engine.machine_analysis.observations.external_assessments.normalization.decode import (
    decode_attempt,
)
from baibai_engine.machine_analysis.screening.discovery_contract import discovery_publication_id
from baibai_engine.machine_analysis.screening.policies.discovery import evaluate_discovery_rows
from baibai_engine.machine_analysis.screening.selection_query import read_publication
from baibai_engine.machine_analysis.screening.selection_store import ScreeningSelectionStore
from baibai_engine.storage.objects.r2 import LakeCASConflict, LakePublishError, R2Error
from baibai_engine.storage.snapshots import identity as checkout_identity
from baibai_engine.storage.snapshots import writer
from baibai_engine.storage.snapshots.duck import lake_session
from baibai_engine.storage.snapshots.keys import current_release_pointer_key
from baibai_engine.storage.snapshots.objects import (
    LakeObjectCache,
    LakeObjectError,
    LocalMirrorSource,
)
from baibai_engine.storage.snapshots.reader import LakeReadError, resolve_release
from baibai_engine.storage.snapshots.release import create_release
from baibai_engine.storage.snapshots.sources import sha256_file
from baibai_engine.storage.sqlite.source_cache import schema
from baibai_engine.storage.sqlite.source_cache.lake_origin import (
    LakeStoreOrigin,
    write_lake_store_origin,
)
from baibai_jobs.integration import models as model_job
from baibai_jobs.integration import sources
from baibai_jobs.integration.external_assessment_ready import available_ready
from baibai_jobs.integration.external_assessments import verify_and_seal
from baibai_jobs.integration.models import _project_company_models
from baibai_jobs.integration.us_split_current import SPLIT_CURRENT_KEY
from baibai_jobs.integration.us_technical_publication import seed_us_publication
from baibai_jobs.publication import machine_pull, snapshot_release, snapshot_write_cli
from baibai_jobs.publication import policy as snapshot_policy
from baibai_jobs.publication import receipt_storage_cutover as cutover
from baibai_jobs.publication import snapshot_publication as publisher
from baibai_jobs.publication.datasets import (
    LAKE_DATASETS,
)
from baibai_jobs.publication.lease import LeaseError, _save_handle, acquire, verify_held
from baibai_jobs.publication.lease import release as release_lease
from baibai_jobs.publication.machine_current import (
    MachineCommit,
    MachineSwitchUnconfirmed,
    finish_machine_retirement,
    publish_staged_machine,
    read_machine_current,
)
from baibai_jobs.publication.receipt_set import ReceiptSetHandoff
from baibai_jobs.publication.snapshot_write_cli import prepare_market_transfer


def _subset(policy, names):
    return policy.model_copy(
        update={"datasets": tuple(item for item in policy.datasets if item.dataset in names)}
    )


def _make_legacy_pair(tmp_path, monkeypatch, request):
    # The old and target declarations are real product descriptors, narrowed
    # only to the finite synthetic datasets created by this fixture.
    market = market_store(
        tmp_path / "old-full.sqlite",
        daily_bars=(("7203", "2026-10-30", 100.0, 1.0), ("7203", _DAY.isoformat(), 101.0, 1.0)),
    )
    monex = _page("7203")
    older = _page("9432", _AT - timedelta(days=3))
    seed_legacy_responses(market, (monex, older))
    _market_inputs(market, ("7203",), (decode_attempt((monex,)),))
    with closing(schema.open_connection(market)) as connection:
        actual_names = {
            name
            for name, dataset in LAKE_DATASETS.items()
            if connection.execute(
                "SELECT 1 FROM sqlite_schema WHERE type='table' AND name=?",
                (dataset.sqlite_table,),
            ).fetchone()
            and connection.execute(f'SELECT 1 FROM "{dataset.sqlite_table}" LIMIT 1').fetchone()
        }
        assert {RAW.name, "jquants.daily_bars", "jquants.short_sale_reports"} <= actual_names
    names = actual_names
    old_policy = _subset(snapshot_policy.RECEIPT_STORAGE_LEGACY_POLICY, names)
    # This deliberately sparse example is not a claim of full calendar history.
    old_policy = old_policy.model_copy(
        update={
            "datasets": tuple(
                item.model_copy(update={"require_complete_coverage": False})
                if item.dataset == "jquants.market_calendar"
                else item
                for item in old_policy.datasets
            ),
        }
    )
    monkeypatch.setattr(snapshot_policy, "PRODUCTION_RELEASE_POLICY", old_policy)
    mirror = tmp_path / "old-mirror"
    with writer.sealed_sqlite_snapshot(sqlite_path=market, mirror_root=mirror) as snapshot:
        reports = {
            name: writer.export_dataset_snapshot(
                dataset=replace(LAKE_DATASETS[name], object_date_grain=None)
                if name == RAW.name
                else LAKE_DATASETS[name],
                mirror_root=mirror,
                source_snapshot=snapshot,
                build_id=f"legacy-{name.replace('.', '-')}",
                producer_git_commit="a" * 40,
            )
            for name in sorted(names)
        }
    manifest_path, release = create_release(
        catalog=LAKE_DATASETS,
        policy=old_policy,
        dataset_manifest_paths=[report.manifest_path for report in reports.values()],
        mirror_root=mirror,
        release_id="legacy-storage",
    )
    fixed = resolve_release(
        LocalMirrorSource(mirror), release.release_id, manifest_sha256=sha256_file(manifest_path)
    )
    origin = LakeStoreOrigin(fixed.release_id, fixed.manifest_sha256)
    with closing(schema.open_connection(market)) as connection, connection:
        write_lake_store_origin(connection, origin)
        coverage = connection.execute(
            "SELECT * FROM source_coverage ORDER BY source,coverage_key"
        ).fetchall()
    # Actual prior native model and discovery owner, with usable persisted Monex
    # witness. This is not a prepared model payload conjured for the migration.
    # D1 be254331 proved actual legacy-model parity before removal of that
    # operational reader. Here seed the old model from its verified actual
    # selected original, not from an invented replacement result.
    from baibai_engine.machine_analysis.generation import inputs as model_inputs
    from baibai_engine.machine_analysis.observations.external_assessments.monex_receipt import (
        project_monex_eps,
    )

    def old_selected_eps(_connection, *, latest, cutoff, **_kwargs):
        return {
            monex.requested_ticker: project_monex_eps(
                monex,
                ticker=monex.requested_ticker,
                cutoff=cutoff,
                expected_prices=latest[monex.requested_ticker],
            )
        }

    runs = tmp_path / "old-runs.sqlite"
    with (
        writer.sealed_sqlite_snapshot(sqlite_path=market, mirror_root=mirror) as snapshot,
        monkeypatch.context() as old_reader,
    ):
        old_reader.setattr(model_inputs, "read_generation_monex_eps", old_selected_eps)
        generated = _generation(
            {
                "financial": fixed_empty_financial_input(tmp_path / "financial", _DAY),
                "master": pinned_jp_listing(
                    as_of=_DAY, tickers=("7203",), received_at=_AT - timedelta(hours=1)
                ),
                "subjects": ("7203",),
            },
            snapshot,
            reader=None,
            generation_id=f"models-{fixed.release_id}",
            release=InputRelease(
                release_id=fixed.release_id, manifest_sha256=fixed.manifest_sha256
            ),
        )
        metadata = generated.metadata.model_copy(update={"producer_recipe_sha256": "d" * 64})
        generated = ModelGenerationStream(metadata, generated.subjects, generated.models)
        rows = {}
        saved = ModelGenerationStore(runs).publish_stream(
            ModelGenerationStream(
                metadata, generated.subjects, _project_company_models(generated, rows)
            )
        )
        assert saved.model_count
        selection = evaluate_discovery_rows(metadata, tickers=generated.subjects, rows=rows)
        selection_id = discovery_publication_id(metadata.generation_id)
        ScreeningSelectionStore(runs).publish(selection_id, selection)
    old_models = read_generation(metadata.generation_id, path=runs)
    assert old_models.result("external_assessment", "7203").payload["monex_fiscal_eps"]
    us_runs = tmp_path / "old-us-runs.sqlite"
    us = _financial_input()
    assert (
        seed_us_publication(
            us_runs,
            previous=None,
            ready=us,
            source_key=SPLIT_CURRENT_KEY,
            cutoff=us.financial.sec.cutoff,
        )
        == "published"
    )
    assert ScreeningSelectionStore(runs).retain_latest_us(us_runs)
    old_us = read_publication(path=runs, market="US")
    old_jp = read_publication(path=runs, selection_id=selection_id)
    old_selection_wire = saved_selection_wire(runs, selection_id)
    compact = tmp_path / "old-compact.sqlite"
    transfer = prepare_market_transfer(market, compact, release=fixed, mirror=mirror, bucket=None)
    assert transfer.removed_rows[RAW.name] == 2
    if getattr(request, "param", None) == "nonempty-ordinary":
        with closing(schema.open_connection(compact)) as connection, connection:
            connection.execute("INSERT INTO jquants_market_calendar VALUES ('2025-01-01','1')")
    store = MemoryR2Store()
    lease, _ = acquire(store, "daily")
    base = snapshot_release.read_pointer_snapshot(store)
    staged = snapshot_release.stage_release(
        mirror_root=mirror, release_manifest_path=manifest_path, store=store, base=base
    )
    committed, retired = publish_staged_machine(
        store,
        lake=staged,
        market=compact,
        runs=runs,
        while_held=lambda: verify_held(store, lease),
        base=finish_machine_retirement(store, base, while_held=lambda: verify_held(store, lease)),
    )
    assert retired
    old_current = committed.current
    # Regular source acquisition already has a pending ready packet at cutover.
    pending = (_page("7203", _AT + timedelta(hours=1)),)
    ref = _plan_for_receipts(
        store, run_id="pending-after-migration", source="monex", originals=(pending,)
    )
    assert available_ready(store)[0] == [ref]
    return {
        "store": store,
        "source": _Source(store),
        "lease": lease,
        "old_current": old_current,
        "old": fixed,
        "origin": origin,
        "coverage": coverage,
        "old_models": old_models,
        "old_jp": old_jp,
        "old_us": old_us,
        "runs": runs,
        "old_selection_wire": old_selection_wire,
        "old_member_bytes": {
            old_current.pointer.machine.member(role).key: store.values[
                old_current.pointer.machine.member(role).key
            ].body
            for role in ("market", "runs")
        },
        "ref": ref,
        "pending": pending,
        "old_policy": old_policy,
        "old_full_market": market,
    }


@pytest.fixture
def legacy_pair(tmp_path, monkeypatch, request):
    # Reconstruct one *historically published* predecessor using the exact v58
    # fixture declaration. No current production reader can select this mode.
    with monkeypatch.context() as old:
        _legacy_schema(old)
        value = _make_legacy_pair(tmp_path, old, request)
    schema.transfer_schema_shape.cache_clear()
    return value


@pytest.fixture
def target_configuration(legacy_pair, monkeypatch):
    # Real active native policy; only the finite fixture dataset inventory is
    # narrowed (as for other synthetic production fixtures).
    old = legacy_pair["old_policy"]
    target_policy = old.model_copy(
        update={
            "native_receipt_owner": True,
            "datasets": (
                *old.datasets,
                next(
                    item
                    for item in snapshot_policy.RECEIPT_STORAGE_POLICY.datasets
                    if item.dataset == HEADER.name
                ),
            ),
        }
    )
    monkeypatch.setattr(machine_pull, "RECEIPT_STORAGE_LEGACY_POLICY", old)
    monkeypatch.setattr(cutover, "RECEIPT_STORAGE_POLICY", target_policy)
    monkeypatch.setattr(snapshot_policy, "PRODUCTION_RELEASE_POLICY", target_policy)
    return legacy_pair


def _cutover(f, tmp_path, **overrides):
    return cutover.cutover_receipt_storage(
        store=f["store"],
        source=f["source"],
        directory=tmp_path / "cutover",
        expected=overrides.pop("expected", f["origin"]),
        lease=f["lease"],
        producer_git_commit="d" * 40,
        **overrides,
    )


@pytest.mark.parametrize("lost_response", [False, True])
def test_exact_legacy_machine_carry_native_pair_and_pending_untouched(
    target_configuration,
    tmp_path,
    capsys,
    monkeypatch,
    lost_response,
):
    f = target_configuration
    store, fixed, old = f["store"], f["old"], f["old_current"]
    old_raw = fixed.dataset_manifest(RAW.name)
    raw_keys = set(_objects(old_raw))
    raw_before = {key: store.values[key].body for key in raw_keys}
    hold = {
        key: value.body
        for key, value in store.values.items()
        if key.startswith("external-assessment/")
    }
    store.get_keys.clear()
    store.put_keys.clear()
    store.delete_keys.clear()
    # Ordinary new reader rejects the old compact schema.
    with (
        pytest.raises(LakeReadError, match="requires the native public-page original owner"),
        machine_pull.pull_current_machine(store, f["source"], directory=tmp_path),
    ):
        pass
    store.get_keys.clear()
    if lost_response:
        put_file = store.put_file

        def lost_after_switch(key, path, **options):
            result = put_file(key, path, **options)
            if key == current_release_pointer_key():
                raise R2Error("fixture CAS committed, response lost")
            return result

        monkeypatch.setattr(store, "put_file", lost_after_switch)
    if lost_response:
        committed, retired = _cutover(f, tmp_path)
    else:
        # The explicit temporary operator entry calls the same owner and does
        # one strict normal-pair readback before reporting success.
        monkeypatch.setattr(model_job, "Boto3R2Store", lambda **kwargs: store)
        monkeypatch.setattr(
            model_job, "open_lake_source", lambda **kwargs: nullcontext(f["source"])
        )
        monkeypatch.setattr(checkout_identity, "verified_git_commit", lambda: "d" * 40)
        notice, handle = tmp_path / "cutover-notice.json", tmp_path / "cutover-handle.json"
        _save_handle(handle, f["lease"])
        argv = [
            "--receipt-storage-cutover-from",
            f["origin"].release_id,
            f["origin"].release_manifest_sha256,
            "--lease-handle",
            str(handle),
            "--notice-output",
            str(notice),
            "--mirror",
            str(tmp_path / "operator-cutover"),
        ]
        with pytest.raises(SystemExit) as rejected:
            model_job.main([*argv, "--asof", _DAY.isoformat()])
        assert rejected.value.code == 2
        assert read_machine_current(store) == old
        assert model_job.main(argv) == 0
        operator = json.loads(notice.read_bytes())
        assert operator["operation"] == "receipt_storage_cutover"
        assert operator["status"] == "verified"
        committed = MachineCommit(read_machine_current(store))
        retired = operator["retired_previous_members"]
        assert operator["release_manifest_sha256"] == committed.current.pointer.manifest_sha256
        capsys.readouterr()
    assert retired
    assert committed.current.payload != old.payload
    assert read_machine_current(store) == committed.current
    assert Counter(key for key in store.get_keys if key in raw_keys) == Counter(
        dict.fromkeys(raw_keys, 1)
    )
    assert not raw_keys & (set(store.put_keys) | set(store.delete_keys))
    assert {key: store.values[key].body for key in raw_keys} == raw_before
    assert store.put_keys.count(current_release_pointer_key()) == 1
    assert {
        key: value.body
        for key, value in store.values.items()
        if key.startswith("external-assessment/")
    } == hold
    assert available_ready(store)[0] == [f["ref"]]
    with machine_pull.pull_current_machine(store, f["source"], directory=tmp_path) as pulled:
        newer = pulled.release
        current_raw = newer.dataset_manifest(RAW.name)
        assert _objects(current_raw) == _objects(old_raw)
        assert current_raw.receipt_object_set_source() is not None
        assert current_raw.totals == old_raw.totals
        assert current_raw.data_as_of == old_raw.data_as_of
        assert current_raw.coverage_start == old_raw.coverage_start
        assert current_raw.coverage_status == old_raw.coverage_status
        assert newer.manifest.data_as_of == fixed.manifest.data_as_of
        for name in fixed.dataset_manifests.keys() - {RAW.name}:
            assert newer.dataset_manifest_sha256[name] == fixed.dataset_manifest_sha256[name]
            assert newer.dataset_manifest(name) == fixed.dataset_manifest(name)
        header_keys = set(_objects(newer.dataset_manifest(HEADER.name)))
        assert header_keys <= set(store.put_keys) & set(store.get_keys)
        assert newer.dataset_manifest(HEADER.name).totals.rows == old_raw.totals.rows
        with closing(schema.open_connection(pulled.market)) as connection:
            assert connection.execute("PRAGMA user_version").fetchone() == (59,)
            assert (
                connection.execute(
                    "SELECT * FROM source_coverage ORDER BY source,coverage_key"
                ).fetchall()
                == f["coverage"]
            )
            assert connection.execute(
                "SELECT count(*) FROM equity_web_receipt_headers"
            ).fetchone() == (0,)
            assert not connection.execute(
                "SELECT 1 FROM sqlite_schema WHERE name='equity_web_source_responses'"
            ).fetchone()
        prior = f["old_jp"]
        next_selection = read_publication(path=pulled.runs)
        assert next_selection.selection == replace(
            prior.selection, generation_id=next_selection.generation.generation_id
        )
        assert next_selection.published_at > prior.published_at
        assert read_publication(path=pulled.runs, known_at=prior.published_at) is None
        assert (
            read_publication(path=pulled.runs, known_at=next_selection.published_at)
            == next_selection
        )
        assert read_publication(path=f["runs"], selection_id=prior.selection_id) == prior
        assert read_publication(path=pulled.runs, selection_id=prior.selection_id) is None
        next_generation = read_generation(next_selection.generation.generation_id, path=pulled.runs)
        predecessor = next_generation.storage_predecessor
        assert predecessor is not None
        assert predecessor.generation_id == prior.generation.generation_id
        assert predecessor.selection_id == prior.selection_id
        assert predecessor.published_at == prior.published_at
        assert predecessor.market_release_id == fixed.release_id
        assert predecessor.market_manifest_sha256 == fixed.manifest_sha256
        assert predecessor.runs_member_key == old.pointer.machine.runs.key
        assert predecessor.runs_member_size == old.pointer.machine.runs.size
        assert predecessor.runs_sha256 == sha256_file(f["runs"])
        assert predecessor.selection_payload_sha256 == sha256(f["old_selection_wire"]).hexdigest()
        assert next_generation.models == f["old_models"].models
        assert next_generation.subject_plan == f["old_models"].subject_plan
        assert next_generation.as_of == prior.generation.as_of
        assert next_generation.evaluation_time == prior.generation.evaluation_time == _EVALUATED
        assert next_generation.producer_recipe_sha256 == prior.generation.producer_recipe_sha256
        assert next_generation.inputs == {
            **prior.generation.inputs,
            "market": InputSnapshot(
                kind="lake_release", reference=newer.release_id, sha256=newer.manifest_sha256
            ),
        }
        assert read_publication(path=pulled.runs, market="US") == f["old_us"]
        # US stored rows themselves, not only a model-derived number, are exact.
        with (
            closing(sqlite3.connect(pulled.runs)) as after,
            closing(sqlite3.connect(f["runs"])) as before,
        ):
            for table in ("model_generation", "generated_model", "screening_selection"):
                sql = f"SELECT * FROM {table} WHERE generation_id=?"
                gid = f["old_us"].generation.generation_id
                assert (
                    after.execute(sql, (gid,)).fetchall() == before.execute(sql, (gid,)).fetchall()
                )
        assert (
            opportunity(
                [
                    "evidence",
                    "--market",
                    "JP",
                    "--generation-id",
                    next_generation.generation_id,
                    "--subject",
                    "7203",
                    "--model",
                    "external_assessment",
                    "--runs-path",
                    str(pulled.runs),
                ]
            )
            == 0
        )
        evidence = json.loads(capsys.readouterr().out)
        assert evidence["observation"] == f["old_models"].result(
            "external_assessment", "7203"
        ).model_dump(mode="json")
        assert evidence["storage_predecessor"] == predecessor.model_dump(mode="json")
        args = [
            "selection-context",
            "--request",
            "fixed carried selection",
            "--scope",
            "discover_new",
            "--screening-selection-id",
            next_selection.selection_id,
            "--generation-id",
            next_generation.generation_id,
            "--research-asof",
            next_generation.as_of.isoformat(),
            "--runs-path",
            str(pulled.runs),
            "--db",
            str(tmp_path / "absent-app.sqlite"),
        ]
        assert judgment([*args, "--known-at", prior.published_at.isoformat()]) == 3
        capsys.readouterr()
        assert judgment([*args, "--known-at", next_selection.published_at.isoformat()]) == 0
        summary = json.loads(capsys.readouterr().out)
        assert summary["generation_id"] == next_generation.generation_id
        assert summary["evaluated_at"] == prior.generation.evaluation_time.isoformat()
        assert summary["published_at"] == next_selection.published_at.isoformat()
        assert (
            judgment(
                [
                    *args,
                    "--known-at",
                    next_selection.published_at.isoformat(),
                    "--compare-ticker",
                    "7203",
                ]
            )
            == 0
        )
        detail = json.loads(capsys.readouterr().out)
        assert detail["model_inputs"]["analysis_source"][
            "storage_predecessor"
        ] == predecessor.model_dump(mode="json")
        assert (
            detail["model_inputs"]["analysis_source"]["generation_id"]
            == next_generation.generation_id
        )
        assert (
            opportunity(
                [
                    "evidence",
                    "--market",
                    "JP",
                    "--generation-id",
                    prior.generation.generation_id,
                    "--subject",
                    "7203",
                    "--model",
                    "external_assessment",
                    "--runs-path",
                    str(pulled.runs),
                ]
            )
            != 0
        )
        capsys.readouterr()
        # The new cold working store is actual target SQLite, not empty legacy
        # raw with an unrelated header appended.
        with lake_session() as session:
            from baibai_jobs.publication.snapshot_write_cli import hydrate_release

            store.get_keys.clear()
            proof = hydrate_release(
                session,
                LakeObjectCache(root=tmp_path / "hydrated", source=f["source"]),
                store=pulled.market,
                release=newer,
                bucket=None,
                mode="daily",
            )
        assert proof.rows[HEADER.name] == 2
        assert RAW.name not in proof.rows
        assert not raw_keys & set(store.get_keys)


def test_ordinary_native_daily_after_one_time_cutover_adopts_only_pending_sources(
    target_configuration,
    tmp_path,
    monkeypatch,
):
    f = target_configuration
    store = f["store"]
    committed, retired = _cutover(f, tmp_path)
    assert retired
    late = _page("9432", _AT - timedelta(days=5))
    late_ref = _plan_for_receipts(
        store,
        run_id="after-cutover-older-month",
        source="monex",
        originals=((late,),),
    )
    refs, failures = available_ready(store)
    assert not failures
    assert sorted(map(str, refs)) == sorted(map(str, (f["ref"], late_ref)))
    mirror = tmp_path / "normal-native-mirror"
    mirror.mkdir()
    with machine_pull.pull_current_machine(store, f["source"], directory=tmp_path) as pulled:
        assert pulled.current == committed.current
        prior_raw = _objects(pulled.release.dataset_manifest(RAW.name))
        old_bytes = {key: store.values[key].body for key in prior_raw}
        market, runs = pulled.market, pulled.runs
        store.get_keys.clear()
        store.put_keys.clear()
        store.delete_keys.clear()
        with lake_session() as session:
            proof = snapshot_write_cli.hydrate_release(
                session,
                LakeObjectCache(root=mirror, source=f["source"]),
                store=market,
                release=pulled.release,
                bucket=None,
                mode="daily",
            )
        assert proof.rows[HEADER.name] == 2
        assert RAW.name not in proof.rows
        seed_prices(store, market, tmp_path / "daily-prices", as_of=_DAY)
        seed_calendar(store, market, tmp_path / "daily-calendar", as_of=_DAY)
        seed_short_reports(store, market, tmp_path / "daily-shorts")
        seed_empty_financial(store, tmp_path / "daily-financial", _DAY)
        edinet = empty_edinet_input(store, tmp_path)
        directory = tmp_path / "normal-apply"
        directory.mkdir()
        (directory / "plan.json").write_text(
            json.dumps(
                {
                    "handoffs": [],
                    "edinet_input": edinet.model_dump(mode="json"),
                    "external": refs,
                }
            )
        )
        monkeypatch.setattr(sources, "verified_git_commit", lambda: "e" * 40)
        monkeypatch.setattr(publisher, "lake_verified_git_commit", lambda: "e" * 40)
        monkeypatch.setattr(model_job, "producer_recipe_sha256", lambda: "e" * 64)
        sources.apply(
            store, directory, market=market, asof=_DAY, mirror=mirror, receipt_source=f["source"]
        )
        # Actual separate apply report is the ordinary native handoff.
        report = json.loads((directory / "applied.json").read_bytes())
        handoff = ReceiptSetHandoff.model_validate(report["receipt_set"])
        assert handoff.header_rows == 4
        assert len(report["external"]["plans"]) == 2
        assert not report["external"]["failed"]
        assert not prior_raw.keys() & set(store.get_keys)
        lease_path = tmp_path / "lease.json"
        _save_handle(lease_path, f["lease"])
        economic = tmp_path / "economic.sqlite"
        initialize_database(economic).close()
        result = model_job.integrate_models(
            store=store,
            market=market,
            economic=economic,
            runs=runs,
            mirror=mirror,
            as_of=_DAY,
            lease_handle=lease_path,
            growth_start=None,
            edinet_input=InputSnapshot.model_validate(report["edinet_input"]),
            current_master=pinned_jp_listing(as_of=_DAY, tickers=("7203",)),
            base=pulled.current,
            receipt_set_handoff=handoff,
            receipt_source=f["source"],
        )
        assert result["models_ready"]
        assert not prior_raw.keys() & (
            set(store.get_keys) | set(store.put_keys) | set(store.delete_keys)
        )
        assert available_ready(store)[0] == refs
        verify_and_seal(
            store,
            report["external"],
            handle=f["lease"],
            directory=tmp_path / "native-seal",
            receipt_set=handoff,
        )
        assert available_ready(store) == ([], [])
        assert not prior_raw.keys() & (
            set(store.get_keys) | set(store.put_keys) | set(store.delete_keys)
        )
        assert {key: store.values[key].body for key in prior_raw} == old_bytes
    with machine_pull.pull_current_machine(store, f["source"], directory=tmp_path) as next_pair:
        new_raw = _objects(next_pair.release.dataset_manifest(RAW.name))
        assert len(new_raw) == len(prior_raw) + 2
        assert all(new_raw[key] == obj for key, obj in prior_raw.items())
        assert next_pair.release.dataset_manifest(HEADER.name).totals.rows == 4
        generation = read_generation(result["generation_id"], path=next_pair.runs)
        assert generation.storage_predecessor is None
        assert generation.producer_recipe_sha256 == "e" * 64
        external = generation.result("external_assessment", "7203").payload["monex_fiscal_eps"]
        assert external["receipt_id"] == f["pending"][0].receipt_id
        assert external["reference_eps"]["current_fy"]["eps_jpy_per_share"] == -3.5
        assert read_publication(path=next_pair.runs, market="US") == f["old_us"]


def test_genuine_empty_native_pair_accepts_first_original_without_legacy_owner(
    tmp_path, monkeypatch
):
    # An independently created native Market has genuinely never received a
    # public-page original. There is no synthetic empty raw manifest or old
    # source table, and no prior membership is discarded.
    market = market_store(
        tmp_path / "empty-full.sqlite",
        daily_bars=(("7203", "2026-10-30", 100.0, 1.0), ("7203", _DAY.isoformat(), 101.0, 1.0)),
    )
    with closing(schema.open_connection(market)) as connection, connection:
        connection.executemany(
            "INSERT INTO jquants_market_calendar VALUES (?, '1')",
            [("2026-10-30",), (_DAY.isoformat(),)],
        )
    ordinary = {"jquants.daily_bars", "jquants.market_calendar", "jquants.short_sale_reports"}
    policy = _subset(
        snapshot_policy.RECEIPT_STORAGE_POLICY,
        ordinary | {RAW.name, HEADER.name, "external_assessment.model_valuation_observations"},
    )
    policy = policy.model_copy(
        update={
            "datasets": tuple(
                item.model_copy(update={"require_complete_coverage": False})
                if item.dataset == "jquants.market_calendar"
                else item
                for item in policy.datasets
            )
        }
    )
    monkeypatch.setattr(snapshot_policy, "PRODUCTION_RELEASE_POLICY", policy)
    mirror = tmp_path / "empty-prior-mirror"
    with writer.sealed_sqlite_snapshot(sqlite_path=market, mirror_root=mirror) as snapshot:
        paths = [
            writer.export_dataset_snapshot(
                dataset=LAKE_DATASETS[name],
                mirror_root=mirror,
                source_snapshot=snapshot,
                build_id=f"empty-{name.replace('.', '-')}",
                producer_git_commit="a" * 40,
            ).manifest_path
            for name in sorted(ordinary)
        ]
    path, release = create_release(
        catalog=LAKE_DATASETS,
        policy=policy,
        dataset_manifest_paths=paths,
        mirror_root=mirror,
        release_id="never-received",
    )
    fixed = resolve_release(
        LocalMirrorSource(mirror), release.release_id, manifest_sha256=sha256_file(path)
    )
    with closing(schema.open_connection(market)) as connection, connection:
        write_lake_store_origin(
            connection, LakeStoreOrigin(fixed.release_id, fixed.manifest_sha256)
        )
    compact, runs = tmp_path / "empty-compact.sqlite", tmp_path / "empty-runs.sqlite"
    prepare_market_transfer(market, compact, release=fixed, mirror=mirror, bucket=None)
    publish_machine_generation(
        runs, release_id=fixed.release_id, release_sha256=fixed.manifest_sha256, as_of=_DAY
    )
    store = MemoryR2Store()
    lease, _ = acquire(store, "daily")
    base = snapshot_release.read_pointer_snapshot(store)
    staged = snapshot_release.stage_release(
        mirror_root=mirror, release_manifest_path=path, store=store, base=base
    )
    prior, retired = publish_staged_machine(
        store,
        lake=staged,
        market=compact,
        runs=runs,
        base=finish_machine_retirement(store, base, while_held=lambda: verify_held(store, lease)),
        while_held=lambda: verify_held(store, lease),
    )
    assert retired
    source = _Source(store)
    first = _page("7203")
    ref = _plan_for_receipts(store, run_id="first-original", source="monex", originals=((first,),))
    working = tmp_path / "first-native"
    with machine_pull.pull_current_machine(store, source, directory=tmp_path) as pulled:
        assert pulled.current == prior.current
        assert not {RAW.name, HEADER.name} & pulled.release.dataset_manifests.keys()
        with lake_session() as session:
            report = snapshot_write_cli.hydrate_release(
                session,
                LakeObjectCache(root=working, source=source),
                store=pulled.market,
                release=pulled.release,
                bucket=None,
                mode="daily",
            )
        assert report.retained_rows is None
        assert sources._apply_external(
            store, [], market=pulled.market, mirror=working, receipt_source=source
        ) == (None, None)
        # An unbound header in an empty graph is not a legitimate bootstrap.
        with closing(schema.open_connection(pulled.market)) as conn, conn:
            insert_receipt_header(
                conn,
                ReceiptHeader.from_response_row(
                    snapshot_response_row(first), first, "not-a-fixed-object"
                ),
            )
        with pytest.raises(LakePublishError, match="unbound headers"):
            sources._apply_external(
                store, [ref], market=pulled.market, mirror=working, receipt_source=source
            )
        with closing(schema.open_connection(pulled.market)) as conn, conn:
            conn.execute("DELETE FROM equity_web_receipt_headers")
        seed_prices(store, pulled.market, tmp_path / "first-prices", as_of=_DAY)
        seed_calendar(store, pulled.market, tmp_path / "first-calendar", as_of=_DAY)
        seed_short_reports(store, pulled.market, tmp_path / "first-shorts")
        seed_empty_financial(store, tmp_path / "first-financial", _DAY)
        edinet = empty_edinet_input(store, tmp_path)
        directory = tmp_path / "first-apply"
        directory.mkdir()
        (directory / "plan.json").write_text(
            json.dumps(
                {"handoffs": [], "edinet_input": edinet.model_dump(mode="json"), "external": [ref]}
            )
        )
        monkeypatch.setattr(sources, "verified_git_commit", lambda: "e" * 40)
        monkeypatch.setattr(publisher, "lake_verified_git_commit", lambda: "e" * 40)
        monkeypatch.setattr(model_job, "producer_recipe_sha256", lambda: "e" * 64)
        applied = sources.apply(
            store, directory, market=pulled.market, asof=_DAY, mirror=working, receipt_source=source
        )
        handoff = ReceiptSetHandoff.model_validate(applied["receipt_set"])
        assert handoff.header_rows == 1
        assert handoff.prior_release_id == fixed.release_id
        lease_path = tmp_path / "first-lease.json"
        _save_handle(lease_path, lease)
        economic = tmp_path / "first-economic.sqlite"
        initialize_database(economic).close()
        result = model_job.integrate_models(
            store=store,
            market=pulled.market,
            economic=economic,
            runs=pulled.runs,
            mirror=working,
            as_of=_DAY,
            lease_handle=lease_path,
            growth_start=None,
            edinet_input=InputSnapshot.model_validate(applied["edinet_input"]),
            current_master=pinned_jp_listing(as_of=_DAY, tickers=("7203",)),
            base=pulled.current,
            receipt_set_handoff=handoff,
            receipt_source=source,
        )
        verify_and_seal(
            store,
            applied["external"],
            handle=lease,
            directory=tmp_path / "first-seal",
            receipt_set=handoff,
        )
        assert available_ready(store) == ([], [])
    with machine_pull.pull_current_machine(store, source, directory=tmp_path) as next_pair:
        raw = next_pair.release.dataset_manifest(RAW.name)
        headers = next_pair.release.dataset_manifest(HEADER.name)
        assert raw.totals.rows == headers.totals.rows == 1
        assert raw.receipt_object_set_source() is not None
        assert raw.coverage_start == raw.data_as_of == first.received_at_utc.date()
        assert raw.coverage_status == "partial"
        model = read_generation(result["generation_id"], path=next_pair.runs).result(
            "external_assessment", "7203"
        )
        assert model.payload["monex_fiscal_eps"]["receipt_id"] == first.receipt_id


@pytest.mark.parametrize(
    "fault",
    [
        "wrong-origin",
        "missing-original",
        "corrupt-original",
        "lost-lease",
        "pointer-conflict",
        "unconfirmed-CAS",
    ],
)
def test_one_time_cutover_failure_preserves_old_machine_and_pending(
    target_configuration, tmp_path, fault, monkeypatch
):
    f = target_configuration
    store, old = f["store"], f["old_current"]
    put_before = {
        key: value.body
        for key, value in store.values.items()
        if key.startswith("external-assessment/")
    }
    store.put_keys.clear()
    store.delete_keys.clear()
    kwargs = {}
    raw_key = next(iter(_objects(f["old"].dataset_manifest(RAW.name))))
    if fault == "wrong-origin":
        kwargs["expected"] = LakeStoreOrigin("wrong", f["origin"].release_manifest_sha256)
    elif fault == "missing-original":
        store.values.pop(raw_key)
    elif fault == "corrupt-original":
        item = store.values[raw_key]
        store.values[raw_key] = replace(item, body=b"X" + item.body[1:])
    elif fault == "lost-lease":
        release_lease(store, f["lease"])
    elif fault == "pointer-conflict":
        store.conflict_pointer = True
    else:
        put_file = store.put_file

        def lose_before_switch(key, path, **options):
            if key == current_release_pointer_key():
                raise R2Error("fixture response lost before known commit")
            return put_file(key, path, **options)

        monkeypatch.setattr(store, "put_file", lose_before_switch)
    if fault in {"unconfirmed-CAS", "pointer-conflict"}:
        error = MachineSwitchUnconfirmed
    elif fault == "lost-lease":
        error = LeaseError
    elif fault == "wrong-origin":
        error = LakeCASConflict
    else:
        error = LakeObjectError
    with pytest.raises(error):
        _cutover(f, tmp_path, **kwargs)
    assert store.values[current_release_pointer_key()].body == old.payload
    assert all(store.values[key].body == body for key, body in f["old_member_bytes"].items())
    assert {
        key: value.body
        for key, value in store.values.items()
        if key.startswith("external-assessment/")
    } == put_before
    assert available_ready(store)[0] == [f["ref"]]
    assert not set(f["old_member_bytes"]) & set(store.delete_keys)


@pytest.mark.parametrize("legacy_pair", ["nonempty-ordinary"], indirect=True)
def test_cutover_cannot_discard_nonempty_compact_projection(target_configuration, tmp_path):
    f = target_configuration
    store = f["store"]
    store.put_keys.clear()
    store.delete_keys.clear()
    with pytest.raises(LakePublishError, match="nonempty Lake projection"):
        _cutover(f, tmp_path)
    assert read_machine_current(store) == f["old_current"]
    assert not store.put_keys
    assert not store.delete_keys
    assert available_ready(store)[0] == [f["ref"]]


def test_cutover_schema_cannot_discard_legacy_original(tmp_path, monkeypatch):
    _legacy_schema(monkeypatch)
    path = tmp_path / "dirty-compact.sqlite"
    schema.open_connection(path).close()
    seed_legacy_responses(path, (_page("7203"),))
    with closing(schema.open_connection(path)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        with pytest.raises(schema.SQLiteSchemaError, match="still contains original"):
            schema.migrate_empty_receipt_projection(connection)
        assert connection.execute(
            "SELECT count(*) FROM equity_web_source_responses"
        ).fetchone() == (1,)
        assert connection.execute("PRAGMA user_version").fetchone() == (58,)


@pytest.mark.parametrize("fault", ["missing", "wrong"])
def test_target_required_receipt_index(fault, tmp_path, monkeypatch):
    _legacy_schema(monkeypatch)
    db = tmp_path / "compact.sqlite"
    with closing(schema.open_connection(db)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        schema.migrate_empty_receipt_projection(connection)
        schema.validate_receipt_storage_schema(connection)
        connection.execute("DROP INDEX idx_equity_web_receipt_headers_received_on")
        if fault == "wrong":
            connection.execute(
                "CREATE INDEX idx_equity_web_receipt_headers_received_on ON equity_web_receipt_headers(received_at_utc)"
            )
        with pytest.raises(schema.SQLiteSchemaError, match="index shape mismatch"):
            schema.validate_receipt_storage_schema(connection)
