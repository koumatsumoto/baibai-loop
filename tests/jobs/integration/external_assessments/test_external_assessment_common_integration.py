import gzip
import json
import sqlite3
import uuid
from contextlib import closing
from datetime import timedelta

import pytest
from tests.helpers.external_assessment_html import monex_eps_section, monex_html
from tests.helpers.external_assessment_publication import (
    RECEIVED,
    FixtureReceiptSource,
    _plan,
    _stage,
    apply_native,
    pair_responses,
    prepare_plan,
    publish_native,
    refresh_native,
)
from tests.helpers.external_assessment_publication import (
    independent_plans as independent_plans,
)
from tests.helpers.external_assessment_publication import publication as publication
from tests.helpers.external_assessment_responses import response
from tests.helpers.r2_store import MemoryR2Store

import baibai_jobs.acquisition.external_assessments.staging as staging
import baibai_jobs.publication.snapshot_publication as publisher
from baibai_engine.machine_analysis.observations.external_assessments.models import (
    ModelValuationObservation,
)
from baibai_engine.machine_analysis.observations.external_assessments.monex_receipt import (
    read_monex_eps,
)
from baibai_engine.machine_analysis.observations.external_assessments.normalization import monex
from baibai_engine.machine_analysis.observations.external_assessments.normalization.decode import (
    decode_attempt as external_assessment_decode_attempt,
)
from baibai_engine.machine_analysis.observations.external_assessments.store import (
    save_observations as external_assessment_save_observations,
)
from baibai_engine.storage.objects.r2 import (
    LakeCASConflict,
    LakePublishError,
    R2Error,
)
from baibai_engine.storage.snapshots.models import LakeObject
from baibai_jobs.integration.external_assessment_ready import load_ready, save_ready
from baibai_jobs.integration.external_assessments import (
    VALUATION_DATASET,
    verify_and_seal,
)
from baibai_jobs.publication.external_assessment_verification import (
    history_digests as external_assessment_history_digests,
)


def ready_references(batch):
    store, selected, *_ = batch
    return [
        save_ready(store, prepare_plan(store, staging.read_plan(store, entry["run_id"])))
        for entry in selected
    ]


def test_ready_freezes_exact_stages_without_publishing_or_relying_on_mutable_checkpoints(
    independent_plans,
):
    store, selected, _, database, _, _ = independent_plans
    pointer = publisher._serving_pointer(store)
    before = database.read_bytes()
    references = ready_references(independent_plans)
    plan = staging.read_plan(store, selected[0]["run_id"])
    store.store_object(staging.stage_key(plan, 0), b"mutable checkpoint replaced by a retry")
    fixed = load_ready(store, references[0])
    assert fixed.plan.plan_sha256 == plan.plan_sha256
    assert fixed.accounting["attempted_completeness"] is True
    assert publisher._serving_pointer(store) == pointer
    assert database.read_bytes() == before


def test_two_ready_sources_use_one_common_publication_and_keep_separate_verified_terminals(
    independent_plans, monkeypatch
):
    store, selected, handle, database, mirror, directory = independent_plans
    references = ready_references(independent_plans)
    before = publisher._serving_pointer(store)
    state, handoff = apply_native(store, references, database=database, mirror=mirror)
    assert publisher._serving_pointer(store) == before
    assert state["failed"] == []
    # A separate source legitimately updates its facts in this same integration.
    with closing(sqlite3.connect(database)) as conn, conn:
        conn.execute("UPDATE jquants_daily_bars SET close = close + 1")
    published = publish_native(
        store=store,
        database=database,
        mirror=mirror,
        handle=handle,
        handoff=handoff,
        directory=directory,
    )
    object_serializations = []
    dump = LakeObject.model_dump

    def count_explicit_object_serialization(self, *args, **kwargs):
        object_serializations.append(self.key)
        return dump(self, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(LakeObject, "model_dump", count_explicit_object_serialization)
        results = verify_and_seal(
            store,
            state,
            handle=handle,
            directory=directory / "common-readback",
            receipt_set=handoff,
        )
    assert len(results) == 2
    # Native receipt-set identity has to hash exact original descriptors. This
    # must not serialize unrelated typed observations or other source graphs.
    fixed = publisher._resolve_serving_release(
        store, mirror, publisher._serving_pointer(store).pointer
    )
    raw_keys = {
        obj.key
        for part in fixed.dataset_manifest("equity_web.source_responses").partitions
        for obj in part.objects
    }
    assert set(object_serializations) == raw_keys
    terminals = [
        staging.read_terminal(store, staging.read_plan(store, item["run_id"])) for item in selected
    ]
    assert {item["release_id"] for item in terminals} == {published.release_id}
    assert len({item["plan_sha256"] for item in terminals}) == 2
    assert all(item["readback"] == "verified" for item in terminals)
    assert all(
        item["observations"] == 2 and "receipt_date_coverage" not in item for item in terminals
    )


@pytest.mark.parametrize(("backfill", "bound"), [(False, True), (True, True), (False, False)])
def test_common_seal_reuses_only_current_notice_and_exact_prior_origins(
    publication, backfill, bound, capsys
):
    store, previous, handle, database, mirror, directory = publication

    def apply_at(run, received):
        plan = _plan(previous, run_id=run, tickers=("9432",))
        raw = pair_responses("monex", "9432", received_at_utc=received)
        observed = external_assessment_decode_attempt(raw)
        _stage(
            store, plan, 0, [("monex", "9432", "observed", raw[0].attempt_id, observed, 200)], raw
        )
        staging.save_new_plan(store, plan)
        state, handoff = apply_native(
            store, [save_ready(store, prepare_plan(store, plan))], database=database, mirror=mirror
        )
        assert not state["failed"]
        publish_native(
            store=store,
            database=database,
            mirror=mirror,
            handle=handle,
            handoff=handoff,
            directory=directory,
        )
        pointer = publisher._serving_pointer(store).pointer
        assert pointer is not None
        release = publisher._resolve_serving_release(store, mirror, pointer)
        return state, handoff, release

    earlier = RECEIVED - timedelta(days=1)
    old_day, new_day = (RECEIVED, earlier) if backfill else (earlier, RECEIVED)
    state, handoff, prior = apply_at("historical-original-before", old_day)
    verify_and_seal(
        store, state, handle=handle, directory=directory / "before-seal", receipt_set=handoff
    )
    old = prior.dataset_manifest("equity_web.source_responses")
    old_objects = {obj for part in old.partitions for obj in part.objects}
    state, handoff, current = apply_at("historical-original-next", new_day)
    actual = current.dataset_manifest("equity_web.source_responses")
    objects = {obj for part in actual.partitions for obj in part.objects}
    assert old_objects < objects
    assert all((mirror / obj.key).is_file() for obj in objects)
    assert handoff.header_rows == 2
    gets = len(store.get_keys)
    capsys.readouterr()
    same_run_readback = directory / (current.manifest_sha256 if bound else "0" * 64)
    result = verify_and_seal(
        store,
        state,
        handle=handle,
        directory=directory / "after-seal",
        same_run_readback=same_run_readback,
        same_run_mirror=mirror,
        receipt_set=handoff,
    )
    assert result[0]["readback"] == "verified"
    raw_downloads = set(store.get_keys[gets:]) & {obj.key for obj in objects}
    # The old unselected original is never read; the selected new one is read back.
    assert raw_downloads == {obj.key for obj in objects - old_objects}
    lines = [
        line.removeprefix("external seal readback: ")
        for line in capsys.readouterr().err.splitlines()
        if line.startswith("external seal readback: ")
    ]
    assert len(lines) == 1
    transfers = json.loads(lines[0])
    assert transfers["prior_mirror_objects"] == transfers["prior_mirror_bytes"] == 0
    actual_objects = {
        obj.key: obj.bytes
        for manifest in current.dataset_manifests.values()
        for part in manifest.partitions
        for obj in part.objects
    }
    downloaded = [key for key in store.get_keys[gets:] if key in actual_objects]
    assert transfers["fetched_objects"] == len(downloaded)
    assert transfers["fetched_bytes"] == sum(actual_objects[key] for key in downloaded)
    assert transfers["reused_objects"] == transfers["prior_mirror_objects"]
    assert transfers["reused_bytes"] == transfers["prior_mirror_bytes"]


def test_common_integration_replays_frozen_monex_v4_with_or_without_reference_eps(publication):
    store, previous, handle, database, mirror, directory = publication
    references = []
    originals = []
    for ticker, lower in [("7203", ""), ("6758", monex_eps_section())]:
        plan = _plan(previous, run_id=f"monex-v4-replay-{ticker}", tickers=(ticker,))
        html = monex_html(ticker)
        for price in ("101円", "202円", "303円", "404円"):
            html = html.replace("1,234円", price, 1)
        url = monex.public_url(ticker)
        original = response(
            "monex", ticker, (html + lower).encode(), url=url, received_at_utc=RECEIVED
        )
        # Freeze the v4 observation independently of the decoder used inside merge_ready.
        frozen = ModelValuationObservation.model_validate(
            {
                "ticker": ticker,
                "distributor": "monex",
                "origin": "IFIS",
                "source_url": url,
                "fetched_at_utc": RECEIVED,
                "parser_version": "monex-theory-4",
                "currency": "JPY",
                "unit": "JPY/share",
                "per_company_forecast": 101,
                "per_consensus": 202,
                "pbr": 303,
                "consensus_target": 404,
                "per_company_forecast_origin": "Monex Scouter model",
                "per_consensus_origin": "Monex Scouter model",
                "pbr_origin": "Monex Scouter model",
                "consensus_target_origin": "IFIS",
            }
        )
        _stage(
            store,
            plan,
            0,
            [("monex", ticker, "observed", original.attempt_id, frozen, 200)],
            (original,),
        )
        staging.save_new_plan(store, plan)
        references.append(save_ready(store, prepare_plan(store, plan)))
        originals.append(original)

    state, handoff = apply_native(store, references, database=database, mirror=mirror)
    assert state["failed"] == []
    assert [
        (p["reference"], p["rows_added"], p["source_responses_added"]) for p in state["plans"]
    ] == [(ref, 1, 1) for ref in references]
    assert set(state["selected_digests"]) == {x.receipt_id for x in originals}
    publish_native(
        store=store,
        database=database,
        mirror=mirror,
        handle=handle,
        handoff=handoff,
        directory=directory,
    )
    legacy, extended = [
        read_monex_eps(
            database,
            receipt_id=x.receipt_id,
            ticker=x.requested_ticker,
            cutoff=RECEIVED,
            mirror=mirror,
        ).reference_eps
        for x in originals
    ]
    assert legacy is None
    assert (extended.current_fy.eps_jpy_per_share, extended.next_fy.eps_jpy_per_share) == (-3.5, 0)
    assert extended.rolling_one_year.eps_jpy_per_share == 123.4


def test_common_readback_failure_never_repairs_sqlite_or_seals_any_terminal(
    independent_plans, monkeypatch
):
    store, selected, handle, database, mirror, directory = independent_plans
    state, handoff = apply_native(
        store, ready_references(independent_plans), database=database, mirror=mirror
    )
    publish_native(
        store=store,
        database=database,
        mirror=mirror,
        handle=handle,
        handoff=handoff,
        directory=directory,
    )
    before = database.read_bytes()

    def reject(*args, **kwargs):
        raise ValueError("synthetic independent readback failure")

    monkeypatch.setattr(
        "baibai_jobs.integration.external_assessments.external_assessment_verify_release_history",
        reject,
    )
    for _ in range(2):
        with pytest.raises(ValueError, match="independent readback"):
            verify_and_seal(
                store,
                state,
                handle=handle,
                directory=directory / "failed-readback",
                receipt_set=handoff,
            )
        assert database.read_bytes() == before
        assert all(
            staging.read_terminal(store, staging.read_plan(store, item["run_id"])) is None
            for item in selected
        )


def test_explicit_partial_confirmation_keeps_access_halt_and_exact_partial_terminal(
    independent_plans,
):
    store, selected, handle, database, mirror, directory = independent_plans
    previous = staging.read_plan(store, selected[0]["run_id"])
    plan = _plan(
        previous, run_id="monex-common-partial", sources=("monex",), tickers=("7203", "6758")
    )
    responses = pair_responses("monex", "7203", received_at_utc=RECEIVED)
    observation = external_assessment_decode_attempt(responses)
    _stage(
        store,
        plan,
        0,
        [
            ("monex", "7203", "observed", responses[0].attempt_id, observation, 200),
            ("monex", "6758", "access_denied", str(uuid.uuid4()), None, 403),
        ],
        responses,
    )
    staging.save_new_plan(store, plan)
    original = store.values[staging.stage_key(plan, 0)].body
    with pytest.raises(ValueError, match="explicit confirmed partial"):
        prepare_plan(store, plan)
    reference = save_ready(store, prepare_plan(store, plan, confirmed_partial=True))
    state, handoff = apply_native(store, [reference], database=database, mirror=mirror)
    assert state["failed"] == []
    publish_native(
        store=store,
        database=database,
        mirror=mirror,
        handle=handle,
        handoff=handoff,
        directory=directory,
    )
    verify_and_seal(
        store,
        state,
        handle=handle,
        directory=directory / "partial-common-readback",
        receipt_set=handoff,
    )
    terminal = staging.read_terminal(store, plan)
    assert terminal["state_counts"]["failure"] == 1
    assert terminal["observations"] == 1
    assert terminal["receipt_date_coverage"] == {"2026-10-01": {"monex": 1}}
    assert terminal["readback"] == "verified"
    assert store.values[staging.stage_key(plan, 0)].body == original


def test_failed_decode_in_another_month_keeps_originals_and_does_not_block_healthy_seal(
    independent_plans,
):
    store, selected, handle, database, mirror, directory = independent_plans
    previous = staging.read_plan(store, selected[0]["run_id"])
    failed = _plan(previous, run_id="monex-failed-common", sources=("monex",))
    responses = pair_responses("monex", "7203", received_at_utc=RECEIVED.replace(month=6))
    observation = external_assessment_decode_attempt(responses).model_copy(
        update={"consensus_target": 999999.0}
    )
    _stage(
        store,
        failed,
        0,
        [("monex", "7203", "observed", responses[0].attempt_id, observation, 200)],
        responses,
    )
    staging.save_new_plan(store, failed)
    bad_ref = save_ready(store, prepare_plan(store, failed))
    good = ready_references(independent_plans)[1]
    june = {(VALUATION_DATASET, 2026, 6)}
    typed_before = external_assessment_history_digests(database, partitions=june)
    state, handoff = apply_native(store, [bad_ref, good], database=database, mirror=mirror)
    assert len(state["failed"]) == 1
    assert len(state["plans"]) == 1
    assert handoff is not None
    with closing(sqlite3.connect(database)) as conn:
        assert (
            conn.execute(
                "SELECT count(*) FROM equity_web_receipt_headers WHERE received_on LIKE '2026-06-%'"
            ).fetchone()[0]
            >= 1
        )
    assert external_assessment_history_digests(database, partitions=june) == typed_before
    publish_native(
        store=store,
        database=database,
        mirror=mirror,
        handle=handle,
        handoff=handoff,
        directory=directory,
    )
    results = verify_and_seal(
        store, state, handle=handle, directory=directory / "mixed-readback", receipt_set=handoff
    )
    assert len(results) == 1
    assert results[0]["readback"] == "verified"
    assert staging.read_terminal(store, failed) is None
    assert staging.read_terminal(store, staging.read_plan(store, selected[1]["run_id"])) is not None


@pytest.mark.parametrize(
    "corruption", ["gzip", "tar", "truncated", "missing-gzip-footer", "wrong-gzip-crc"]
)
def test_invalid_raw_container_keeps_retained_originals_and_allows_healthy_source_publication(
    independent_plans, corruption
):
    store, selected, handle, database, mirror, directory = independent_plans
    previous = staging.read_plan(store, selected[0]["run_id"])
    failed = _plan(
        previous,
        run_id="monex-broken-container",
        sources=("monex",),
        tickers=("6758", "7203"),
        cohort_size=1,
    )
    receipts = []
    for index, cohort in enumerate(failed.cohorts):
        source, ticker = cohort.pairs[0]
        responses = pair_responses(source, ticker, received_at_utc=RECEIVED.replace(month=6))
        receipts.append(responses[0].receipt_id)
        _stage(
            store,
            failed,
            index,
            [
                (
                    source,
                    ticker,
                    "observed",
                    responses[0].attempt_id,
                    external_assessment_decode_attempt(responses),
                    200,
                )
            ],
            responses,
        )
    staging.save_new_plan(store, failed)
    bad = save_ready(store, prepare_plan(store, failed))
    good = ready_references(independent_plans)[1]
    item = load_ready(store, bad)
    key = item.stages[1][0].raw_bundle_keys[0]
    original = store.values[key].body
    payload = {
        "gzip": b"not a gzip container",
        "tar": gzip.compress(b"not a tar header"),
        "truncated": original[:10],
        "missing-gzip-footer": original[:-8],
        "wrong-gzip-crc": original[:-8] + bytes([original[-8] ^ 1]) + original[-7:],
    }[corruption]
    store.store_object(key, payload, content_type="application/gzip")
    june = {(VALUATION_DATASET, 2026, 6)}
    typed_before = external_assessment_history_digests(database, partitions=june)
    state, handoff = apply_native(store, [bad, good], database=database, mirror=mirror)
    assert state["failed"] == [{"reference": bad, "reason": "ValueError"}]
    assert [entry["reference"] for entry in state["plans"]] == [good]
    assert receipts[0] in state["selected_digests"]
    assert receipts[1] not in state["selected_digests"]
    assert handoff is not None
    with closing(sqlite3.connect(database)) as conn:
        assert (
            conn.execute(
                "SELECT count(*) FROM equity_web_receipt_headers WHERE received_on LIKE '2026-06-%'"
            ).fetchone()[0]
            >= 1
        )
    assert external_assessment_history_digests(database, partitions=june) == typed_before
    publish_native(
        store=store,
        database=database,
        mirror=mirror,
        handle=handle,
        handoff=handoff,
        directory=directory,
    )
    results = verify_and_seal(
        store, state, handle=handle, directory=directory / "container-readback", receipt_set=handoff
    )
    assert len(results) == 1
    assert results[0]["readback"] == "verified"
    assert staging.read_terminal(store, failed) is None
    assert staging.read_terminal(store, staging.read_plan(store, selected[1]["run_id"])) is not None


@pytest.mark.parametrize("unexpected_score", [False, True])
def test_kabumap_fresh_score_readback_with_a_separate_tradingview_update(
    publication, unexpected_score
):
    store, previous, handle, database, mirror, directory = publication
    plan = _plan(previous, run_id="kabumap-common-score", sources=("kabumap",))
    responses = pair_responses("kabumap", "7203", received_at_utc=RECEIVED)
    observation = external_assessment_decode_attempt(responses)
    _stage(
        store,
        plan,
        0,
        [
            ("kabumap", "7203", "observed", responses[0].attempt_id, observation, 200),
        ],
        responses,
    )
    staging.save_new_plan(store, plan)
    reference = save_ready(store, prepare_plan(store, plan))
    state, handoff = apply_native(store, [reference], database=database, mirror=mirror)
    assert state["failed"] == []
    with closing(sqlite3.connect(database)) as conn, conn:
        conn.execute(
            "INSERT INTO tradingview_forecast_snapshots "
            "(snapshot_date,ticker,provider_symbol,fetched_at_utc,fetch_status) VALUES (?,?,?,?,?)",
            ("2026-09-30", "7203", "TSE:7203", RECEIVED.isoformat(), "ok"),
        )
    if unexpected_score:
        external_assessment_save_observations(
            database,
            [
                observation.model_copy(
                    update={
                        "fetched_at_utc": RECEIVED.replace(month=8),
                        "snapshot_date": observation.snapshot_date.replace(month=8),
                    }
                )
            ],
        )
    publish_native(
        store=store,
        database=database,
        mirror=mirror,
        handle=handle,
        handoff=handoff,
        directory=directory,
    )
    fresh = directory / "kabumap-fresh-readback"
    assert not fresh.exists()
    if unexpected_score:
        with pytest.raises(LakePublishError, match="unrelated external"):
            verify_and_seal(store, state, handle=handle, directory=fresh, receipt_set=handoff)
        assert staging.read_terminal(store, plan) is None
        return
    results = verify_and_seal(store, state, handle=handle, directory=fresh, receipt_set=handoff)
    assert results[0]["readback"] == "verified"
    assert staging.read_terminal(store, plan)["observations"] == 1
    assert any("quants_score_observations" in str(path) for path in fresh.rglob("*.parquet"))


def test_terminal_failure_resumes_only_pending_source_from_fresh_hydration(
    independent_plans, monkeypatch
):
    import baibai_jobs.integration.external_assessments as integration
    from baibai_engine.data_collection.receipts.public_pages.receipt_set import (
        receipt_header_identity,
    )
    from baibai_jobs.integration.external_assessment_ready import available_ready
    from baibai_jobs.publication.machine_pull import pull_current_machine

    store, selected, handle, database, mirror, directory = independent_plans
    references = ready_references(independent_plans)
    state, handoff = apply_native(store, references, database=database, mirror=mirror)
    publish_native(
        store=store,
        database=database,
        mirror=mirror,
        handle=handle,
        handoff=handoff,
        directory=directory,
    )
    put = integration.put_private
    failed_key = staging.prefix(selected[1]["run_id"]) + "/published.json"

    def fail_second(store, key, *args, **kwargs):
        if key == failed_key:
            raise LakePublishError("synthetic terminal response unavailable")
        return put(store, key, *args, **kwargs)

    monkeypatch.setattr(integration, "put_private", fail_second)
    with pytest.raises(LakePublishError, match="terminal response"):
        verify_and_seal(
            store, state, handle=handle, directory=directory / "first-readback", receipt_set=handoff
        )
    first_key = staging.prefix(selected[0]["run_id"]) + "/published.json"
    first_terminal = store.values[first_key].body
    assert failed_key not in store.values
    history = external_assessment_history_digests(database)
    with closing(sqlite3.connect(database)) as conn:
        originals = receipt_header_identity(conn)

    # A replacement runner starts from retained metadata, not this attempt's mutable DB.
    fresh = directory / "fresh.sqlite"
    fresh_mirror = directory / "fresh-mirror"
    with pull_current_machine(store, FixtureReceiptSource(store), directory=directory) as pulled:
        fresh.write_bytes(pulled.market.read_bytes())
    refresh_native(store, fresh, fresh_mirror)
    assert external_assessment_history_digests(fresh) == history
    with closing(sqlite3.connect(fresh)) as conn:
        assert receipt_header_identity(conn) == originals
    pending, failed = available_ready(store)
    assert failed == []
    assert pending == references[1:]
    resumed, resumed_handoff = apply_native(store, pending, database=fresh, mirror=fresh_mirror)
    assert resumed["failed"] == []
    assert resumed["plans"][0]["rows_added"] == 0
    assert resumed["plans"][0]["source_responses_added"] == 0
    publish_native(
        store=store,
        database=fresh,
        mirror=fresh_mirror,
        handle=handle,
        handoff=resumed_handoff,
        directory=directory,
    )
    monkeypatch.setattr(integration, "put_private", put)
    result = verify_and_seal(
        store,
        resumed,
        handle=handle,
        directory=directory / "resumed-readback",
        receipt_set=resumed_handoff,
    )
    assert len(result) == 1
    assert result[0]["source"] == "kabumap"
    assert result[0]["readback"] == "verified"
    assert store.values[first_key].body == first_terminal
    assert external_assessment_history_digests(fresh) == history
    with closing(sqlite3.connect(fresh)) as conn:
        assert receipt_header_identity(conn) == originals
    assert available_ready(store) == ([], [])


def test_terminal_acknowledgement_loss_does_not_reopen_a_verified_source(
    independent_plans, monkeypatch
):
    import baibai_jobs.integration.external_assessments as integration
    from baibai_jobs.integration.external_assessment_ready import available_ready

    store, selected, handle, database, mirror, directory = independent_plans
    reference = ready_references(independent_plans)[0]
    state, handoff = apply_native(store, [reference], database=database, mirror=mirror)
    publish_native(
        store=store,
        database=database,
        mirror=mirror,
        handle=handle,
        handoff=handoff,
        directory=directory,
    )
    put = integration.put_private

    def saved_then_lost(*args, **kwargs):
        put(*args, **kwargs)
        raise LakePublishError("synthetic acknowledgement lost")

    monkeypatch.setattr(integration, "put_private", saved_then_lost)
    with pytest.raises(LakePublishError, match="acknowledgement lost"):
        verify_and_seal(
            store, state, handle=handle, directory=directory / "lost-ack", receipt_set=handoff
        )
    plan = staging.read_plan(store, selected[0]["run_id"])
    assert staging.read_terminal(store, plan)["readback"] == "verified"
    pending, failed = available_ready(store)
    assert failed == []
    assert reference not in pending


@pytest.mark.parametrize("boundary", ["ready", "merge"])
@pytest.mark.parametrize(
    "error",
    [
        R2Error("transport unavailable"),
        LakeCASConflict("conditional generation changed"),
        LakePublishError("R2 is only text in this source-contract error"),
    ],
)
def test_external_source_failure_scope_uses_error_type(publication, monkeypatch, boundary, error):
    import baibai_jobs.integration.external_assessment_ready as ready
    import baibai_jobs.integration.external_assessments as integration

    store, _, _, database, mirror, _ = publication
    if boundary == "ready":
        store = MemoryR2Store()
    reference = {"key": "coordination/external-assessment/run/ready-fixed.json", "sha256": "a" * 64}
    store.store_object(reference["key"], b"{}")

    def reject(*args, **kwargs):
        raise error

    if boundary == "ready":
        monkeypatch.setattr(ready, "read_plan", reject)
        expected = {"run_id": "run", "reason": "LakePublishError"}
    else:
        monkeypatch.setattr(integration, "load_pending_ready", reject)
        expected = {"reference": reference, "reason": "LakePublishError"}

    def invoke():
        if boundary == "ready":
            return ready.available_ready(store)[1]
        return apply_native(store, [reference], database=database, mirror=mirror)[0]["failed"]

    if type(error) is not LakePublishError:
        with pytest.raises(type(error)):
            invoke()
    else:
        assert invoke() == [expected]
