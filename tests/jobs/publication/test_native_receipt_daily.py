"""Ordinary native Machine source adoption and fixed receipt contracts."""

from __future__ import annotations

import json
from contextlib import closing
from datetime import timedelta

import pytest
from tests.helpers.edinet_native import empty_edinet_input
from tests.helpers.financial_native import fixed_empty_financial_input, seed_empty_financial
from tests.helpers.lake_release import market_store
from tests.helpers.master_calendar_native import pinned_jp_listing, seed_calendar
from tests.helpers.model_generation import publish_machine_generation
from tests.helpers.native_margin_sources import seed_short_reports
from tests.helpers.native_receipt_fixture import seed_native_receipts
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

from baibai_engine.cli.opportunity import main as opportunity
from baibai_engine.data_collection.receipts.native_sources.store import initialize_database
from baibai_engine.data_collection.receipts.public_pages.receipt_set import (
    ReceiptHeader,
    insert_receipt_header,
    open_fixed_receipt_reader,
)
from baibai_engine.data_collection.receipts.public_pages.receipts import snapshot_response_row
from baibai_engine.data_collection.receipts.public_pages.snapshot_contracts import (
    EQUITY_WEB_RECEIPT_HEADERS as HEADER,
)
from baibai_engine.data_collection.receipts.public_pages.snapshot_contracts import (
    EQUITY_WEB_SOURCE_RESPONSES as RAW,
)
from baibai_engine.machine_analysis.generation.contracts import (
    InputSnapshot,
    ModelGenerationStream,
    StoragePredecessor,
)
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
from baibai_engine.storage.objects.r2 import LakePublishError
from baibai_engine.storage.snapshots import writer
from baibai_engine.storage.snapshots.duck import lake_session
from baibai_engine.storage.snapshots.objects import (
    LakeObjectCache,
    LocalMirrorSource,
)
from baibai_engine.storage.snapshots.reader import resolve_release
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
from baibai_jobs.publication import machine_pull, snapshot_release
from baibai_jobs.publication import market_store as transfer_owner
from baibai_jobs.publication import policy as snapshot_policy
from baibai_jobs.publication import snapshot_publication as publisher
from baibai_jobs.publication.datasets import (
    LAKE_DATASETS,
)
from baibai_jobs.publication.lease import _save_handle, acquire, verify_held
from baibai_jobs.publication.machine_current import (
    finish_machine_retirement,
    publish_staged_machine,
)
from baibai_jobs.publication.market_store import prepare_market_transfer
from baibai_jobs.publication.receipt_set import ReceiptSetHandoff


def _subset(policy, names):
    return policy.model_copy(
        update={"datasets": tuple(item for item in policy.datasets if item.dataset in names)}
    )


@pytest.fixture
def native_pair(tmp_path, monkeypatch):
    # Use an actual native prior pair and actual ordinary model generation.
    market = market_store(
        tmp_path / "old-full.sqlite",
        daily_bars=(("7203", "2026-10-30", 100.0, 1.0), ("7203", _DAY.isoformat(), 101.0, 1.0)),
    )
    monex = _page("7203")
    older = _page("9432", _AT - timedelta(days=3))
    _market_inputs(market, ("7203",), (decode_attempt((monex,)),))
    mirror, fixed = seed_native_receipts(market, (monex, older), created_at=_EVALUATED)
    manifest_path = mirror / fixed.manifest_key
    policy = _subset(snapshot_policy.PRODUCTION_RELEASE_POLICY, fixed.dataset_manifests)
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
    runs = tmp_path / "prior-runs.sqlite"
    with (
        writer.sealed_sqlite_snapshot(sqlite_path=market, mirror_root=mirror) as snapshot,
        writer._open_immutable(snapshot.path) as connection,
    ):
        connection.execute("BEGIN")
        with open_fixed_receipt_reader(connection, mirror=mirror, bucket=None) as reader:
            generated = _generation(
                {
                    "financial": fixed_empty_financial_input(tmp_path / "financial", _DAY),
                    "master": pinned_jp_listing(
                        as_of=_DAY, tickers=("7203",), received_at=_AT - timedelta(hours=1)
                    ),
                    "subjects": ("7203",),
                },
                snapshot,
                reader=reader,
                generation_id=f"models-{fixed.release_id}",
                release=InputRelease(
                    release_id=fixed.release_id, manifest_sha256=fixed.manifest_sha256
                ),
            )
        # A synthetic saved carry marker exercises the permanent read contract;
        # no migration writer is recreated. The actual model is from native originals.
        predecessor = StoragePredecessor(
            market_release_id="historical-fixture",
            market_manifest_sha256="1" * 64,
            runs_member_key="machine/payloads/" + "a" * 32 + "/runs.sqlite",
            runs_member_size=4096,
            runs_sha256="2" * 64,
            generation_id="models-historical-fixture",
            selection_id="selection-models-historical-fixture-opportunity-discovery-v6",
            selection_payload_sha256="3" * 64,
            published_at=_EVALUATED + timedelta(seconds=1),
        )
        metadata = generated.metadata.model_copy(
            update={
                "producer_recipe_sha256": "d" * 64,
                "storage_predecessor": predecessor,
            }
        )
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
    compact = tmp_path / "old-compact.sqlite"
    transfer = prepare_market_transfer(market, compact, release=fixed, mirror=mirror, bucket=None)
    assert transfer.removed_rows[HEADER.name] == 2
    assert RAW.name not in transfer.removed_rows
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
    # Regular source acquisition already has a pending ready packet.
    pending = (_page("7203", _AT + timedelta(hours=1)),)
    ref = _plan_for_receipts(store, run_id="pending-native", source="monex", originals=(pending,))
    assert available_ready(store)[0] == [ref]
    return {
        "store": store,
        "source": _Source(store),
        "lease": lease,
        "old_current": old_current,
        "old_us": old_us,
        "ref": ref,
        "pending": pending,
        "runs": runs,
        "predecessor": predecessor,
    }


def test_saved_storage_predecessor_remains_readable_without_migration_writer(native_pair, capsys):
    runs = native_pair["runs"]
    predecessor = native_pair["predecessor"]
    current = read_publication(path=runs)
    assert current.generation.storage_predecessor == predecessor
    assert read_publication(path=runs, known_at=predecessor.published_at) is None
    assert read_publication(path=runs, known_at=current.published_at) == current
    assert (
        opportunity(
            [
                "evidence",
                "--market",
                "JP",
                "--generation-id",
                current.generation.generation_id,
                "--subject",
                "7203",
                "--model",
                "external_assessment",
                "--runs-path",
                str(runs),
            ]
        )
        == 0
    )
    wire = json.loads(capsys.readouterr().out)
    assert wire["storage_predecessor"] == predecessor.model_dump(mode="json")


def test_ordinary_native_daily_adopts_only_pending_sources(
    native_pair,
    tmp_path,
    monkeypatch,
):
    f = native_pair
    store = f["store"]
    late = _page("9432", _AT - timedelta(days=5))
    late_ref = _plan_for_receipts(
        store,
        run_id="native-older-month",
        source="monex",
        originals=((late,),),
    )
    refs, failures = available_ready(store)
    assert not failures
    assert sorted(map(str, refs)) == sorted(map(str, (f["ref"], late_ref)))
    mirror = tmp_path / "normal-native-mirror"
    mirror.mkdir()
    with machine_pull.pull_current_machine(store, f["source"], directory=tmp_path) as pulled:
        assert pulled.current == f["old_current"]
        prior_raw = _objects(pulled.release.dataset_manifest(RAW.name))
        old_bytes = {key: store.values[key].body for key in prior_raw}
        market, runs = pulled.market, pulled.runs
        store.get_keys.clear()
        store.put_keys.clear()
        store.delete_keys.clear()
        with lake_session() as session:
            proof = transfer_owner.hydrate_release(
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
        snapshot_policy.PRODUCTION_RELEASE_POLICY,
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
            report = transfer_owner.hydrate_release(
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


@pytest.mark.parametrize("fault", ["missing", "wrong"])
def test_target_required_receipt_index(fault, tmp_path, monkeypatch):
    db = tmp_path / "compact.sqlite"
    with closing(schema.open_connection(db)) as connection, connection:
        schema.validate_current_schema(connection)
        connection.execute("DROP INDEX idx_equity_web_receipt_headers_received_on")
        if fault == "wrong":
            connection.execute(
                "CREATE INDEX idx_equity_web_receipt_headers_received_on ON equity_web_receipt_headers(received_at_utc)"
            )
        with pytest.raises(schema.SQLiteSchemaError, match="index shape mismatch"):
            schema.validate_current_schema(connection)
