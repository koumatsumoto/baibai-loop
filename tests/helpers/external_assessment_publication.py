"""Public HTML attempts with canonical IDs for fixed-release publication tests."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

import baibai_jobs.acquisition.external_assessments.staging as staging
import baibai_jobs.integration.external_assessments as external_assessment
import baibai_jobs.integration.sources as sources
import baibai_jobs.publication.snapshot_publication as publisher
from baibai_engine.data_collection.receipts.public_pages.models import (
    EquityWebSourceResponse,
    Source,
)
from baibai_engine.data_collection.receipts.public_pages.receipt_set import (
    FixedReceiptReader,
    require_fixed_header_proof,
)
from baibai_engine.data_collection.receipts.public_pages.snapshot_contracts import (
    EQUITY_WEB_RECEIPT_HEADERS,
)
from baibai_engine.machine_analysis.observations.external_assessments.models import (
    AnalystRatingObservation as ExternalAssessmentAnalystRatingObservation,
)
from baibai_engine.machine_analysis.observations.external_assessments.models import (
    ModelValuationObservation as ExternalAssessmentModelValuationObservation,
)
from baibai_engine.machine_analysis.observations.external_assessments.normalization import (
    kabumap,
    minkabu,
    monex,
    rakuten,
)
from baibai_engine.machine_analysis.observations.external_assessments.normalization.decode import (
    decode_attempt as external_assessment_decode_attempt,
)
from baibai_engine.machine_analysis.observations.external_assessments.store import (
    save_observations as external_assessment_save_observations,
)
from baibai_engine.storage.objects.json import put_private
from baibai_engine.storage.objects.r2 import (
    ObjectStore,
)
from baibai_engine.storage.snapshots.duck import lake_session
from baibai_engine.storage.snapshots.objects import (
    LakeObjectCache,
    LakeObjectError,
    LocalMirrorSource,
)
from baibai_engine.storage.snapshots.reader import resolve_release
from baibai_engine.storage.snapshots.retained_rows import RetainedRowsProof, proof_path, take_proof
from baibai_jobs.acquisition.external_assessments.cohorts import (
    RunPlan,
    make_plan,
    new_result,
    record_outcome,
)
from baibai_jobs.acquisition.external_assessments.collection import (
    CollectionOutcome as ExternalAssessmentCollectionOutcome,
)
from baibai_jobs.acquisition.external_assessments.collection import (
    collector_binding as external_assessment_collector_binding,
)
from baibai_jobs.acquisition.external_assessments.raw import RawBundle
from baibai_jobs.acquisition.external_assessments.staging import CohortStage, stage_bytes, stage_key
from baibai_jobs.integration.external_assessment_ready import (
    PreparedPlan,
    prepare_saved_stages,
    save_ready,
)
from baibai_jobs.publication.lease import acquire, verify_held
from baibai_jobs.publication.machine_current import (
    finish_machine_retirement,
    publish_staged_machine,
)
from baibai_jobs.publication.machine_pull import pull_current_machine
from baibai_jobs.publication.receipt_set import ReceiptSetHandoff, receipt_intake
from baibai_jobs.publication.snapshot_release import read_pointer_snapshot
from baibai_jobs.publication.snapshot_write_cli import hydrate_release, prepare_market_transfer
from tests.helpers.external_assessment_html import (
    kabumap_html,
    minkabu_html,
    monex_html,
    official_html,
    rakuten_html,
)
from tests.helpers.external_assessment_responses import response
from tests.helpers.lake_policy import narrow_release_policy
from tests.helpers.lake_release import market_store
from tests.helpers.master_calendar_native import configure_master_calendar_publication
from tests.helpers.model_generation import publish_machine_generation
from tests.helpers.price_native import configure_price_publication
from tests.helpers.r2_store import MemoryR2Store


def pair_responses(
    source: Source,
    ticker: str,
    *,
    received_at_utc: datetime,
    value: str | None = None,
    malformed: bool = False,
) -> tuple[EquityWebSourceResponse, ...]:
    if source == "monex":
        body = (
            "<html>invalid public page</html>"
            if malformed
            else monex_html(ticker, value=value or "1,234円")
        )
        return (
            response(
                source,
                ticker,
                body.encode(),
                url=monex.public_url(ticker),
                received_at_utc=received_at_utc,
            ),
        )
    if source == "minkabu":
        body = "<html>invalid public page</html>" if malformed else minkabu_html(ticker)
        return (
            response(
                source,
                ticker,
                body.encode(),
                url=minkabu.public_url(ticker),
                received_at_utc=received_at_utc,
            ),
        )
    if source == "kabumap":
        body = "<html>invalid public page</html>" if malformed else kabumap_html(ticker)
        return (
            response(
                source,
                ticker,
                body.encode("shift_jis"),
                url=kabumap.public_url(ticker),
                received_at_utc=received_at_utc,
                encoding="shift_jis",
            ),
        )
    outer = official_html(ticker)
    page = response(
        source,
        ticker,
        outer.encode(),
        url=rakuten.public_url(ticker),
        received_at_utc=received_at_utc,
    )
    iframe = response(
        source,
        ticker,
        (
            "<html>unconfirmed rating page</html>"
            if malformed
            else rakuten_html(ticker, value=value or "3.25")
        ).encode(),
        attempt_id=page.attempt_id,
        role="iframe",
        parent_receipt_id=page.receipt_id,
        url=rakuten.iframe_url(outer, ticker=ticker, source_url=page.requested_url),
        received_at_utc=received_at_utc,
    )
    return page, iframe


def upload_bundle(
    store: ObjectStore,
    plan: RunPlan,
    index: int,
    responses: tuple[EquityWebSourceResponse, ...],
) -> str:
    with RawBundle(plan.run_id, index) as bundle:
        for item in responses:
            bundle.append(item)
        key = bundle.finish()
        assert key is not None
        bundle.upload(store)
    return key


RECEIVED = datetime(2026, 9, 30, 15, tzinfo=UTC)


@pytest.fixture
def publication(tmp_path, monkeypatch):
    configure_price_publication(monkeypatch)
    configure_master_calendar_publication(monkeypatch)
    datasets = (
        "jquants.market_calendar",
        "jquants.daily_bars",
        external_assessment.SOURCE_RESPONSES_DATASET,
        EQUITY_WEB_RECEIPT_HEADERS.name,
        external_assessment.VALUATION_DATASET,
        external_assessment.RATING_DATASET,
        external_assessment.QUANTS_DATASET,
        external_assessment.ANALYST_FORECAST_DATASET,
        "tradingview.forecast_snapshots",
    )
    narrow_release_policy(monkeypatch, datasets=datasets)
    monkeypatch.setattr(
        publisher, "LAKE_DATASETS", {name: publisher.LAKE_DATASETS[name] for name in datasets}
    )
    monkeypatch.setattr(publisher, "lake_verified_git_commit", lambda: "a" * 40)
    monkeypatch.setattr(sources, "verified_git_commit", lambda: "a" * 40)
    database = market_store(tmp_path / "market.sqlite", short_sale_reports=())
    common = {
        "ticker": "7203",
        "fetched_at_utc": RECEIVED - timedelta(days=1),
        "source_url": "https://example.test/synthetic",
        "parser_version": "synthetic-1",
    }
    external_assessment_save_observations(
        database,
        [
            ExternalAssessmentModelValuationObservation(
                **common, distributor="monex", consensus_target=91
            ),
            ExternalAssessmentAnalystRatingObservation(**common, distributor="rakuten", rating=2),
            ExternalAssessmentModelValuationObservation(
                ticker="6758",
                fetched_at_utc=datetime(2026, 7, 31, 15, tzinfo=UTC),
                source_url="https://example.test/synthetic",
                parser_version="synthetic-1",
                distributor="monex",
                consensus_target=0,
                consensus_target_origin="synthetic-origin",
                consensus_target_count=0,
            ),
            ExternalAssessmentAnalystRatingObservation(
                ticker="6758",
                fetched_at_utc=datetime(2026, 7, 31, 15, tzinfo=UTC),
                source_url="https://example.test/synthetic",
                parser_version="synthetic-1",
                distributor="rakuten",
                rating=None,
                rating_updated_label="synthetic-label",
            ),
        ],
    )
    store = MemoryR2Store()
    mirror = tmp_path / "mirror"
    handle, _ = acquire(store, "daily")
    publish_native(
        store=store,
        database=database,
        mirror=mirror,
        handle=handle,
        handoff=None,
        directory=tmp_path,
        release_id="before-retail-daily",
    )
    plan = make_plan(
        sources=("monex",),
        run_id="monex-synthetic-daily",
        tickers=("7203", "6758"),
        universe_binding="synthetic-fixed-master",
        collector_binding=external_assessment_collector_binding(),
    )
    journal = new_result(plan, 0)
    originals = []
    for source, ticker in plan.cohorts[0].pairs:
        responses = pair_responses(
            source,
            ticker,
            received_at_utc=RECEIVED,
            value="123,456円" if ticker == "7203" else "--",
        )
        originals.extend(responses)
        observation = external_assessment_decode_attempt(responses)
        outcome = ExternalAssessmentCollectionOutcome(
            source,
            ticker,
            "observed",
            None,
            200,
            responses[0].attempt_id,
        )
        journal = record_outcome(plan, journal, outcome, observation)
    bundle_key = upload_bundle(store, plan, 0, tuple(originals))
    put_private(
        store,
        stage_key(plan, 0),
        stage_bytes(plan, CohortStage(journal, raw_bundle_keys=(bundle_key,))),
        previous_etag=None,
    )
    return store, plan, handle, database, mirror, tmp_path


@pytest.fixture
def independent_plans(publication):
    store, _original, handle, database, mirror, directory = publication
    selected = []
    for source in ("monex", "kabumap"):
        p = make_plan(
            run_id=f"{source}-independent",
            sources=(source,),
            tickers=("6758", "7203"),
            universe_binding=json.dumps({"master_asof": "2026-10-09"}),
            collector_binding=external_assessment_collector_binding(source=source),
        )
        journal = new_result(p, 0)
        originals = []
        for _, ticker in p.cohorts[0].pairs:
            responses = pair_responses(
                source, ticker, received_at_utc=RECEIVED + timedelta(seconds=1)
            )
            originals.extend(responses)
            observation = external_assessment_decode_attempt(responses)
            journal = record_outcome(
                p,
                journal,
                ExternalAssessmentCollectionOutcome(
                    source, ticker, "observed", None, 200, responses[0].attempt_id
                ),
                observation,
            )
        key = upload_bundle(store, p, 0, tuple(originals))
        staging.save_new_plan(store, p)
        store.store_object(
            staging.stage_key(p, 0),
            staging.stage_bytes(p, staging.CohortStage(journal, raw_bundle_keys=(key,))),
        )
        selected.append({"source": source, "run_id": p.run_id})
    return store, selected, handle, database, mirror, directory


def _plan(previous, *, run_id, tickers=("7203",), sources=("monex",), cohort_size=50):
    return make_plan(
        run_id=run_id,
        tickers=tickers,
        sources=sources,
        cohort_size=cohort_size,
        universe_binding=previous.universe_binding,
        collector_binding=external_assessment_collector_binding(
            source=sources[0] if len(sources) == 1 else None
        )
        if all(source in ("monex", "kabumap") for source in sources)
        else "synthetic-retired-collector",
    )


def _stage(store, plan, index, entries, responses=()):
    journal = new_result(plan, index)
    for source, ticker, status, attempt_id, observation, http_status in entries:
        journal = record_outcome(
            plan,
            journal,
            ExternalAssessmentCollectionOutcome(
                source,
                ticker,
                status,
                None if status == "observed" else "missing_theory_table",
                http_status,
                attempt_id,
            ),
            observation,
        )
    keys = (upload_bundle(store, plan, index, tuple(responses)),) if responses else ()
    store.store_object(
        stage_key(plan, index), stage_bytes(plan, CohortStage(journal, raw_bundle_keys=keys))
    )


def prepare_plan(
    store: ObjectStore, plan: RunPlan, *, confirmed_partial: bool = False, cumulative: bool = False
) -> PreparedPlan:
    return prepare_saved_stages(
        plan,
        staging.read_stages(store, plan),
        confirmed_partial=confirmed_partial,
        cumulative=cumulative,
    )


def ready_reference(store, plan, *, confirmed_partial=False):
    """Freeze the same exact source plan that the acquisition workflow hands off."""
    if staging.read_plan(store, plan.run_id) is None:
        staging.save_new_plan(store, plan)
    return save_ready(store, prepare_plan(store, plan, confirmed_partial=confirmed_partial))


class FixtureReceiptSource:
    def __init__(self, store):
        self.store = store

    def read_bytes(self, key):
        try:
            return self.store.get_bytes(key)
        except KeyError:
            raise LakeObjectError("missing fixture original") from None


def apply_native(store, references, *, database, mirror):
    """Use the actual fixed-header intake and its explicit prepared handoff."""
    state, handoff = sources._apply_external(
        store,
        references,
        market=database,
        mirror=mirror,
        receipt_source=FixtureReceiptSource(store),
    )
    assert state is not None
    return state, handoff


def refresh_native(store, database, mirror, *, mode="daily"):
    pointer = read_pointer_snapshot(store).pointer
    assert pointer is not None
    fixed = publisher._resolve_serving_release(store, mirror, pointer)
    with lake_session() as session:
        return hydrate_release(
            session,
            LakeObjectCache(root=mirror, source=FixtureReceiptSource(store)),
            store=database,
            release=fixed,
            bucket=None,
            mode=mode,
        )


def fresh_native_market(store, database, mirror):
    """A failed private attempt is discarded; start from the current compact pair."""
    with pull_current_machine(
        store, FixtureReceiptSource(store), directory=mirror.parent
    ) as pulled:
        database.write_bytes(pulled.market.read_bytes())
    return refresh_native(store, database, mirror)


@contextmanager
def fixed_native_reader(store, database, mirror):
    pointer = read_pointer_snapshot(store).pointer
    assert pointer is not None
    fixed = publisher._resolve_serving_release(store, mirror, pointer)
    with closing(sqlite3.connect(database)) as connection, lake_session() as session:
        reader = FixedReceiptReader(
            connection,
            session=session,
            cache=LakeObjectCache(root=mirror, source=FixtureReceiptSource(store)),
            release=fixed,
        )
        proof = (
            None
            if reader.raw is None
            else RetainedRowsProof.model_validate_json(
                proof_path(mirror, fixed.manifest_sha256).read_bytes()
            )
        )
        require_fixed_header_proof(reader, proof)
        yield reader


def retain_fixture_originals(batch, responses):
    """Seed historic immutable originals through the actual native owner."""
    store, _, handle, database, mirror, directory = batch
    with fixed_native_reader(store, database, mirror) as reader:
        proof = None if reader.raw is None else take_proof(mirror, reader.release.manifest_sha256)
        with receipt_intake(reader, proof=proof) as intake:
            inserted = intake.retain(responses)
            build = intake.finish(build_id=f"historic-{uuid4().hex}", producer_git_commit="a" * 40)
    assert build is not None
    publish_native(
        store=store,
        database=database,
        mirror=mirror,
        handle=handle,
        handoff=ReceiptSetHandoff.from_build(build),
        directory=directory,
        suffix=f"historic-{uuid4().hex}",
    )
    return inserted


def publish_native(
    *,
    store,
    database,
    mirror,
    handle,
    handoff,
    directory,
    release_id=None,
    suffix="machine",
    retain_verified_readback=None,
):
    """Build one actual compact Market/Runs pair; hydrate only its real projections."""

    def while_held():
        verify_held(store, handle)

    while_held()
    base = read_pointer_snapshot(store)
    ready = finish_machine_retirement(store, base, while_held=while_held)
    with publisher.prepare_market_lake(
        sqlite_path=database,
        mirror_root=mirror,
        store=store,
        base=base,
        release_id=release_id,
        receipt_set_handoff=handoff,
    ) as prepared:
        staged, published = publisher.stage_prepared_market_lake(
            prepared, store=store, retain_verified_readback=retain_verified_readback
        )
        fixed = resolve_release(
            LocalMirrorSource(mirror),
            staged.pointer.release_id,
            manifest_sha256=staged.pointer.manifest_sha256,
        )
        runs = directory / f"{suffix}-{fixed.release_id}.runs.sqlite"
        compact = directory / f"{suffix}-{fixed.release_id}.market.sqlite"
        publish_machine_generation(
            runs, release_id=fixed.release_id, release_sha256=fixed.manifest_sha256
        )
        prepare_market_transfer(
            prepared.source_snapshot,
            compact,
            release=fixed,
            mirror=mirror,
            bucket=None,
            expected_seal_origin=prepared.export.store_origin,
        )
        publish_staged_machine(
            store, lake=staged, market=compact, runs=runs, while_held=while_held, base=ready
        )
    refresh_native(store, database, mirror)
    return published


def integrate_ready_plans(batch, plans, suffix, *, confirmed_partial=False):
    """Exercise merge, the shared publisher and readback without a source-only publisher."""
    store, _, handle, database, mirror, directory = batch
    references = [
        ready_reference(store, plan, confirmed_partial=confirmed_partial) for plan in plans
    ]
    state, handoff = apply_native(store, references, database=database, mirror=mirror)
    assert state["failed"] == []
    publish_native(
        store=store,
        database=database,
        mirror=mirror,
        handle=handle,
        handoff=handoff,
        directory=directory,
        suffix=suffix,
    )
    return external_assessment.verify_and_seal(
        store, state, handle=handle, directory=directory / suffix, receipt_set=handoff
    )
