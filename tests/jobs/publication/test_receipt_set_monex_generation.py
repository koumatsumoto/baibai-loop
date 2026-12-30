"""Native cold-original Monex generation agrees with exact decoded source facts and qualified seeds."""

import json
from contextlib import closing
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta

import pytest
from tests.helpers.external_assessment_html import monex_eps_section, monex_html
from tests.helpers.external_assessment_responses import response
from tests.helpers.financial_native import fixed_empty_financial_input, seed_empty_financial
from tests.helpers.master_calendar_native import pinned_jp_listing
from tests.helpers.screening_sqlite import seed_daily_bars
from tests.jobs.publication.test_receipt_object_set_lineage import graph as graph
from tests.jobs.publication.test_receipt_set_owner import (
    _append_and_stage,
    _objects,
    _rehydrate,
    _Source,
    append_receipts,
)
from tests.jobs.publication.test_receipt_set_owner import applied_cold_daily as applied_cold_daily
from tests.jobs.publication.test_receipt_set_owner import native as native

from baibai_engine.cli.opportunity import main as opportunity
from baibai_engine.data_collection.receipts.native_sources.store import initialize_database
from baibai_engine.data_collection.receipts.public_pages import receipt_set as original_reader
from baibai_engine.data_collection.receipts.public_pages.receipt_set import (
    FixedReceiptReader,
    SelectedReceiptReader,
    require_fixed_header_proof,
)
from baibai_engine.data_collection.receipts.public_pages.receipts import EquityWebReceiptError
from baibai_engine.data_collection.receipts.public_pages.snapshot_contracts import (
    EQUITY_WEB_RECEIPT_HEADERS as HEADER,
)
from baibai_engine.data_collection.receipts.public_pages.snapshot_contracts import (
    EQUITY_WEB_SOURCE_RESPONSES as RAW,
)
from baibai_engine.machine_analysis.generation.comparison_evidence import SavedComparisonEvidence
from baibai_engine.machine_analysis.generation.contracts import InputSnapshot
from baibai_engine.machine_analysis.generation.inputs import read_and_generate_models
from baibai_engine.machine_analysis.generation.query import read_generation
from baibai_engine.machine_analysis.generation.store import ModelGenerationStore
from baibai_engine.machine_analysis.models.company_financials.metrics.models import (
    DEFAULT_TTM_RULES,
)
from baibai_engine.machine_analysis.models.company_growth.models import InputRelease
from baibai_engine.machine_analysis.observations.external_assessments import monex_generation
from baibai_engine.machine_analysis.observations.external_assessments.history import (
    MonexGenerationWindow,
    latest_monex,
)
from baibai_engine.machine_analysis.observations.external_assessments.monex_generation import (
    MonexEPSSeed,
    read_generation_monex_eps,
)
from baibai_engine.machine_analysis.observations.external_assessments.monex_receipt import (
    project_monex_eps,
)
from baibai_engine.machine_analysis.observations.external_assessments.normalization import monex
from baibai_engine.machine_analysis.observations.external_assessments.normalization.decode import (
    decode_attempt,
)
from baibai_engine.machine_analysis.observations.external_assessments.reader import (
    read_observation_population,
)
from baibai_engine.machine_analysis.observations.external_assessments.store import save_observations
from baibai_engine.machine_analysis.screening.policies.discovery import evaluate_discovery_rows
from baibai_engine.machine_analysis.screening.selection_query import read_publication
from baibai_engine.machine_analysis.screening.selection_store import ScreeningSelectionStore
from baibai_engine.storage.objects.r2 import LakePublishError, R2Error
from baibai_engine.storage.snapshots import writer
from baibai_engine.storage.snapshots.duck import lake_session
from baibai_engine.storage.snapshots.keys import current_release_pointer_key
from baibai_engine.storage.snapshots.models import ReleaseDatasetPolicy, ReleasePolicy
from baibai_engine.storage.snapshots.objects import LakeObjectCache, LakeObjectError
from baibai_engine.storage.snapshots.release import create_release
from baibai_engine.storage.snapshots.sources import sha256_file
from baibai_engine.storage.sqlite.source_cache.read import connect_read_only
from baibai_engine.storage.sqlite.source_cache.schema import open_connection
from baibai_jobs.integration import models as model_job
from baibai_jobs.integration.late_common import _newly_visible_market_receipts
from baibai_jobs.integration.models import _project_company_models
from baibai_jobs.publication import snapshot_write_cli
from baibai_jobs.publication.datasets import LAKE_DATASETS
from baibai_jobs.publication.lease import release as release_lease
from baibai_jobs.publication.lease import verify_held
from baibai_jobs.publication.machine_current import MachineSwitchUnconfirmed, read_machine_current
from baibai_jobs.publication.machine_pull import pull_current_machine
from baibai_jobs.publication.receipt_set import export_receipt_headers, prepared_receipt_reader

_DAY = date(2026, 11, 2)
_AT = datetime(2026, 11, 2, 10, tzinfo=UTC)
_EVALUATED = _AT + timedelta(seconds=2)


def _page(ticker, stamp=_AT, extra=None):
    return response(
        "monex",
        ticker,
        (monex_html(ticker) + (monex_eps_section() if extra is None else extra)).encode(),
        url=monex.public_url(ticker),
        received_at_utc=stamp,
    )


def _market_inputs(path, subjects, observations):
    seed_daily_bars(
        path,
        [
            (ticker, day, price, 1.0)
            for ticker in subjects
            for day, price in (("2026-10-30", 100.0), (_DAY.isoformat(), 101.0))
        ],
    )
    with closing(open_connection(path)) as conn, conn:
        conn.executemany(
            "INSERT OR IGNORE INTO jquants_market_calendar VALUES (?, '1')",
            [("2026-10-30",), (_DAY.isoformat(),)],
        )
    save_observations(path, observations)


def _generation(f, snapshot, *, generation_id, release, reader, comparison=None):
    return read_and_generate_models(
        generation_id=generation_id,
        market_snapshot=snapshot,
        market_release=release,
        economic_input=None,
        financial_input=f["financial"],
        current_master=f["master"],
        tickers=f["subjects"],
        as_of=_DAY,
        evaluation_time=_EVALUATED,
        ttm_rules=DEFAULT_TTM_RULES,
        comparison_evidence=comparison,
        selected_receipts=reader,
    )


@pytest.fixture
def native_monex(native, tmp_path):
    # The prior fixed actual originals include two selected pages in the same
    # native physical day, a selected page in the previous month, and a page
    # whose valid retained bytes cannot be interpreted as the old price row.
    a, b, c = (_page(ticker) for ticker in ("7203", "6758", "1301"))
    d = _page(
        "9432",
        _AT - timedelta(days=3),
        extra=monex_eps_section()
        .replace("-3.5円", "－")
        .replace("123.4円", "－")
        .replace("0.0円", "－"),
    )
    bad_price_page = _page("4567")
    bad_html = replace(bad_price_page, body=b"<html>unrecognized Monex page</html>")
    prior = (a, b, c, d, bad_html)
    prior_observations = tuple(decode_attempt((x,)) for x in (a, b, c, d, bad_price_page))
    _, _, fixed, _ = _append_and_stage(
        native, tmp_path, responses=prior, expected_additions=len(prior), build_id="prior-monex"
    )
    f = _rehydrate(native, tmp_path, fixed, "monex-current")
    late_duplicate = _page("1301")  # exact same page/time, distinct immutable IDs
    new = _page("6501")
    future = _page("7203", _AT + timedelta(days=1))
    additions = (late_duplicate, new, future)
    # Actual older Runs uses the same retained prior receipt/source price facts.
    subjects = ("1301", "4567", "6501", "6758", "7203", "9432")
    _market_inputs(f["hot"], subjects, prior_observations)
    financial = fixed_empty_financial_input(tmp_path / "financial-native", _DAY)
    master = pinned_jp_listing(as_of=_DAY, tickers=subjects, received_at=_AT - timedelta(hours=1))
    prior_runs = tmp_path / "qualified-prior-runs.sqlite"
    common = {"financial": financial, "master": master, "subjects": subjects}
    # Build real prior Runs through the same native owner, with a separate
    # prior mirror so the current cold-read assertions still exercise storage.
    prior_mirror = tmp_path / "prior-monex-mirror"
    with (
        writer.sealed_sqlite_snapshot(sqlite_path=f["hot"], mirror_root=prior_mirror) as snapshot,
        closing(connect_read_only(snapshot.path)) as conn,
        lake_session() as session,
    ):
        conn.execute("BEGIN")
        reader = FixedReceiptReader(
            conn,
            session=session,
            cache=LakeObjectCache(root=prior_mirror, source=_Source(f["store"])),
            release=fixed,
        )
        require_fixed_header_proof(reader, f["proof"])
        generated = _generation(
            common,
            snapshot,
            reader=reader,
            generation_id=f"models-{fixed.release_id}",
            release=InputRelease(
                release_id=fixed.release_id, manifest_sha256=fixed.manifest_sha256
            ),
        )
        assert ModelGenerationStore(prior_runs).publish_stream(generated).created
    comparison = SavedComparisonEvidence(
        market=InputSnapshot(
            kind="lake_release", reference=fixed.release_id, sha256=fixed.manifest_sha256
        ),
        runs=prior_runs,
        retained_equity_through=fixed.dataset_manifest(RAW.name).data_as_of,
    )
    seeds = {}
    # Real persisted prior-generation reader; no manufactured signed seed.
    list(comparison.observations(tickers=subjects, known_at=_EVALUATED, monex_seeds=seeds))
    assert set(seeds) == {"7203", "6758", "1301", "9432"}

    # The new fixed generation consumes exactly these source price observations.
    observations = (*prior_observations, decode_attempt((new,)), decode_attempt((future,)))
    _market_inputs(f["hot"], subjects, observations)
    mirror = f["hot_cache"].root
    with closing(open_connection(f["hot"])) as conn, lake_session() as session:
        prepared = append_receipts(
            FixedReceiptReader(conn, session=session, cache=f["hot_cache"], release=fixed),
            additions,
            proof=f["proof"],
            build_id="model-new-only",
            producer_git_commit="d" * 40,
        )
        assert (
            conn.execute(
                "SELECT 1 FROM sqlite_schema WHERE name='equity_web_source_responses'"
            ).fetchone()
            is None
        )
    history = read_observation_population(
        f["hot"],
        tickers=subjects,
        cutoff=_EVALUATED,
        monex_window=MonexGenerationWindow(as_of=_DAY, received_through=_EVALUATED),
    )
    latest = {
        ticker: price
        for ticker, value in history.items()
        if (price := latest_monex(value.model_valuations)) is not None
    }
    assert latest["7203"].fetched_at_utc == _AT
    assert latest["9432"].fetched_at_utc == d.received_at_utc
    return locals()


def test_native_monex_grouped_originals_and_qualified_seed_match_exact_sources(
    native_monex, monkeypatch, capsys
):
    x = native_monex
    f = x["f"]
    # Expected direct projection of the unique, valid matching originals.
    # Duplicate 1301, unparseable 4567 and future 7203 are excluded.
    baseline = {
        item.requested_ticker: project_monex_eps(
            item,
            ticker=item.requested_ticker,
            cutoff=_EVALUATED,
            expected_prices=x["latest"][item.requested_ticker],
        )
        for item in (x["a"], x["b"], x["d"], x["new"])
    }
    assert set(baseline) == {"7203", "6758", "9432", "6501"}
    assert baseline["7203"].reference_eps.current_fy.eps_jpy_per_share == -3.5
    assert baseline["6758"].reference_eps.next_fy.eps_jpy_per_share == 0
    assert baseline["9432"].reference_eps.current_fy.eps_jpy_per_share is None
    assert baseline["9432"].reference_eps.next_fy.eps_jpy_per_share is None
    capsys.readouterr()

    visits, decoded = [], []
    actual_iter = original_reader.iter_receipt_object_rows
    actual_projection = monex_generation.project_monex_eps

    def visit(session, cache, part, obj, **kwargs):
        visits.append(obj.key)
        yield from actual_iter(session, cache, part, obj, **kwargs)

    def project(receipt, **kwargs):
        decoded.append(receipt.receipt_id)
        return actual_projection(receipt, **kwargs)

    monkeypatch.setattr(original_reader, "iter_receipt_object_rows", visit)
    monkeypatch.setattr(monex_generation, "project_monex_eps", project)
    with (
        writer.sealed_sqlite_snapshot(sqlite_path=f["hot"], mirror_root=x["mirror"]) as snap,
        lake_session() as session,
        prepared_receipt_reader(
            source_snapshot=snap,
            prepared=x["prepared"],
            session=session,
            cache=f["hot_cache"],
        ) as reader,
    ):
        cold = read_generation_monex_eps(
            reader.connection,
            latest=x["latest"],
            cutoff=_EVALUATED,
            as_of=_DAY,
            selected_receipts=reader,
        )
        assert cold == baseline
        wanted = (x["a"], x["b"], x["d"], x["bad_html"], x["new"])
        assert set(decoded) == {item.receipt_id for item in wanted}
        assert (
            len(visits)
            == len(set(visits))
            == len({reader.header(item.receipt_id).object_key for item in wanted})
        )
        assert "ambiguous=1 failed=1" in capsys.readouterr().err

        # A real qualified prior Runs supplies a/b/c/d. Invalidate b's body
        # witness, and test an otherwise convincing candidate on a new object.
        # Neither may avoid reading the exact selected original.
        seeds = dict(x["seeds"])
        seeds["6758"] = MonexEPSSeed(
            seeds["6758"].prices,
            seeds["6758"].receipt.model_copy(update={"body_sha256": "0" * 64}),
        )
        seeds["6501"] = MonexEPSSeed(x["latest"]["6501"], cold["6501"])
        visits.clear()
        decoded.clear()
        warm = read_generation_monex_eps(
            reader.connection,
            latest=x["latest"],
            cutoff=_EVALUATED,
            as_of=_DAY,
            selected_receipts=reader,
            prior_observed=seeds,
        )
        assert warm == baseline
        assert set(decoded) == {x["b"].receipt_id, x["bad_html"].receipt_id, x["new"].receipt_id}
        assert len(visits) == len(set(visits)) == 2
        assert "reused_usable=1 unresolved=1 reused_unresolved=1" in capsys.readouterr().err
        # The old C seed cannot make either of its same-clock originals unique.
        assert x["c"].receipt_id not in decoded
        assert x["late_duplicate"].receipt_id not in decoded
        assert x["future"].receipt_id not in decoded
        # A verified current header view alone does not establish prior
        # retained object membership. The absence of a new-key list must not
        # qualify this real prior Runs seed.
        unproven = SelectedReceiptReader(
            reader.connection, session=session, cache=f["hot_cache"], raw=reader.raw
        )
        decoded.clear()
        assert read_generation_monex_eps(
            unproven.connection,
            latest={"7203": x["latest"]["7203"]},
            cutoff=_EVALUATED,
            as_of=_DAY,
            selected_receipts=unproven,
            prior_observed={"7203": x["seeds"]["7203"]},
        ) == {"7203": baseline["7203"]}
        assert decoded == [x["a"].receipt_id]


@pytest.mark.parametrize("fault", ["missing", "digest"])
def test_selected_corrupt_or_unavailable_original_is_not_a_missing_eps(native_monex, fault):
    x = native_monex
    f = x["f"]
    with (
        writer.sealed_sqlite_snapshot(sqlite_path=f["hot"], mirror_root=x["mirror"]) as snap,
        lake_session() as session,
        prepared_receipt_reader(
            source_snapshot=snap,
            prepared=x["prepared"],
            session=session,
            cache=f["hot_cache"],
        ) as reader,
    ):
        key = reader.header(x["a"].receipt_id).object_key
        if fault == "missing":
            f["store"].values.pop(key)
        else:
            stored = f["store"].values[key]
            f["store"].values[key] = replace(stored, body=b"X" + stored.body[1:])
        assert not (x["mirror"] / key).exists()
        with pytest.raises(
            LakeObjectError, match=r"missing fixture original|object digest differs"
        ):
            read_generation_monex_eps(
                reader.connection,
                latest={"9432": x["latest"]["9432"], "7203": x["latest"]["7203"]},
                cutoff=_EVALUATED,
                as_of=_DAY,
                selected_receipts=reader,
            )


def test_actual_model_and_discovery_outputs_equal_with_or_without_qualified_seed(native_monex):
    x = native_monex
    f = x["f"]
    native_mirror = x["mirror"]
    ordinary = (
        "jquants.daily_bars",
        "jquants.market_calendar",
        "external_assessment.model_valuation_observations",
    )
    catalog = {
        RAW.name: RAW,
        HEADER.name: HEADER,
        **{name: LAKE_DATASETS[name] for name in ordinary},
    }
    policy = ReleasePolicy(
        profile="production",
        policy_version=1,
        datasets=tuple(
            ReleaseDatasetPolicy(dataset=name, required=True, require_complete_coverage=False)
            for name in catalog
        ),
        max_manifest_bytes=16 * 1024**2,
        max_objects=10_000,
    )
    with (
        writer.sealed_sqlite_snapshot(sqlite_path=f["hot"], mirror_root=native_mirror) as snap,
        lake_session() as session,
        prepared_receipt_reader(
            source_snapshot=snap,
            prepared=x["prepared"],
            session=session,
            cache=f["hot_cache"],
        ) as selected,
    ):
        # Create one real fixed native release for these exact source/model
        # inputs; don't call the old origin the new generation's identity.
        headers = export_receipt_headers(
            source_snapshot=snap,
            prepared=x["prepared"],
            mirror_root=native_mirror,
            producer_git_commit="d" * 40,
            build_id="model-cold-headers",
        )
        reports = [
            writer.export_dataset_snapshot(
                dataset=catalog[name],
                source_snapshot=snap,
                mirror_root=native_mirror,
                producer_git_commit="d" * 40,
                build_id="model-" + name.replace(".", "-"),
            )
            for name in ordinary
        ]
        path, release = create_release(
            dataset_manifest_paths=[
                x["prepared"].raw.manifest_path,
                headers.manifest_path,
                *(report.manifest_path for report in reports),
            ],
            mirror_root=native_mirror,
            release_id="model-cold-fixed",
            catalog=catalog,
            policy=policy,
        )
        fixed_input = InputRelease(release_id=release.release_id, manifest_sha256=sha256_file(path))
        generation_id = f"models-{release.release_id}"

        def collect(snapshot, reader, comparison):
            generation = _generation(
                x,
                snapshot,
                generation_id=generation_id,
                release=fixed_input,
                reader=reader,
                comparison=comparison,
            )
            rows = {}
            models = tuple(_project_company_models(generation, rows))
            selection = evaluate_discovery_rows(
                generation.metadata, tickers=generation.subjects, rows=rows
            )
            return models, selection

        cold = collect(snap, selected, None)
        assert all(model.subject for model in cold[0])
        assert any(
            model.model_id == "external_assessment" and model.payload.get("monex_fiscal_eps")
            for model in cold[0]
        )
        assert _newly_visible_market_receipts(
            snap.path,
            after=_EVALUATED,
            through=x["future"].received_at_utc,
        )
        warm = collect(snap, selected, x["comparison"])
        assert cold == warm
        # Directly bound the exact future receipt: absence before its cutoff,
        # presence at its actual receive clock, on the native header index.
        assert not _newly_visible_market_receipts(
            snap.path,
            after=_EVALUATED,
            through=x["future"].received_at_utc - timedelta(microseconds=1),
        )


@pytest.mark.parametrize(
    ("applied_cold_daily", "fault"),
    [
        ("native-model", "none"),
        ("native-machine-no-new", "none"),
        ("native-machine-forward", "none"),
        ("native-model", "missing-handoff"),
        ("native-model", "changed-header"),
        ("native-model", "pre-cas"),
        ("native-model", "unknown"),
        ("native-model", "lost-response"),
    ],
    indirect=["applied_cold_daily"],
)
def test_actual_native_model_job_publishes_compact_pair_and_preserves_originals(
    applied_cold_daily, tmp_path, monkeypatch, capsys, fault
):
    f = applied_cold_daily
    store, mirror, market = f["store"], f["mirror"], f["market"]
    seed_empty_financial(store, tmp_path / "financial-actual-job", f["as_of"])
    economic = tmp_path / "economic.sqlite"
    initialize_database(economic).close()
    runs = f["runs"]
    lease_path, handle, base = f["lease_path"], f["lease"], f["base"]
    monkeypatch.setattr(model_job, "producer_recipe_sha256", lambda: "d" * 64)

    selected = []
    publish = ScreeningSelectionStore.publish

    def capture(self, selection_id, selection):
        result = publish(self, selection_id, selection)
        generated = read_generation(selection.generation_id, path=self._path)
        selected.append((selection, generated.result("external_assessment", "7203")))
        return result

    monkeypatch.setattr(ScreeningSelectionStore, "publish", capture)
    prior_pointer = store.values["lake/pointers/market/current.json"].body
    prior_runs = sha256_file(runs)
    old_members = base.pointer.machine
    old_objects = _objects(f["fixed"].dataset_manifest(RAW.name))
    old_bytes = {key: store.values[key].body for key in old_objects}
    store.get_keys.clear()
    store.put_keys.clear()
    handoff = f["handoff"]
    if fault == "missing-handoff":
        handoff = None
    elif fault == "changed-header":
        with closing(open_connection(market)) as connection, connection:
            connection.execute("UPDATE equity_web_receipt_headers SET body_sha256=?", ("0" * 64,))
    pointer_attempts = []
    put_file = store.put_file

    def put(key, path, **options):
        if fault == "pre-cas" and key.startswith("machine/payloads/"):
            raise R2Error("fixture denied before CAS", http_status=403)
        if key == current_release_pointer_key():
            pointer_attempts.append(key)
            if fault == "unknown":
                raise R2Error("fixture response lost before switch")
            result = put_file(key, path, **options)
            if fault == "lost-response":
                raise R2Error("fixture committed, response lost")
            return result
        return put_file(key, path, **options)

    monkeypatch.setattr(store, "put_file", put)

    def run():
        return model_job.integrate_models(
            store=store,
            market=market,
            economic=economic,
            runs=runs,
            mirror=mirror,
            as_of=f["as_of"],
            lease_handle=lease_path,
            growth_start=None,
            edinet_input=InputSnapshot.model_validate(f["persisted"]["edinet_input"]),
            current_master=pinned_jp_listing(as_of=f["as_of"], tickers=("7203",)),
            base=base,
            receipt_set_handoff=handoff,
            receipt_source=f["source"],
        )

    errors = {
        "missing-handoff": (LakePublishError, "requires its exact source application handoff"),
        "changed-header": (EquityWebReceiptError, "sealed receipt headers differ"),
        "pre-cas": (R2Error, "denied before CAS"),
        "unknown": (MachineSwitchUnconfirmed, "switch is not confirmed"),
    }
    if fault in errors:
        error, message = errors[fault]
        with pytest.raises(error, match=message):
            run()
        assert not old_objects.keys() & set(store.get_keys)
        assert store.values[current_release_pointer_key()].body == prior_pointer
        assert sha256_file(runs) == prior_runs
        assert {old_members.market.key, old_members.runs.key} <= store.values.keys()
        assert pointer_attempts == ([current_release_pointer_key()] if fault == "unknown" else [])
        if fault in {"missing-handoff", "changed-header"}:
            assert selected == []
            assert not [key for key in store.put_keys if key.startswith("lake/")]
        else:
            assert len(selected) == 1
        assert not any("/ack-" in key or key.endswith("/published.json") for key in store.put_keys)
        assert {key: store.values[key].body for key in old_objects} == old_bytes
        verify_held(store, handle)
        release_lease(store, handle)
        return
    result = run()
    assert pointer_attempts == [current_release_pointer_key()]
    assert not old_objects.keys() & set(store.get_keys)
    assert not old_objects.keys() & set(store.put_keys)
    assert {key: store.values[key].body for key in old_objects} == old_bytes
    assert not {old_members.market.key, old_members.runs.key} & store.values.keys()
    assert result["models_ready"]
    assert result["machine"]["superseded_members_removed"]
    assert not any("/ack-" in key or key.endswith("/published.json") for key in store.put_keys)
    [(selection, model)] = selected
    assert "7203" in selection.universe_tickers
    if f["mode"] == "native-model":
        eps = model.payload["monex_fiscal_eps"]
        assert eps["receipt_id"] == f["new"][0].receipt_id
        assert eps["reference_eps"]["current_fy"]["eps_jpy_per_share"] == -3.5
        assert eps["reference_eps"]["next_fy"]["eps_jpy_per_share"] == 0.0
    else:
        assert model.payload.get("monex_fiscal_eps") is None

    # Strict real reader of the newly current paired files, not just a local
    # model that the writer could fail to publish. The new Market is compact,
    # the frozen old generation is not represented as a new result.
    current = read_machine_current(store)
    assert current.pointer.release_id == result["lake"]["release_id"]
    with pull_current_machine(store, f["source"], directory=tmp_path) as pulled:
        assert pulled.current == current
        assert pulled.release.dataset_manifest_sha256[RAW.name] == handoff.raw_manifest_sha256
        assert pulled.release.dataset_manifest(HEADER.name).totals.rows == handoff.header_rows
        original_set = _objects(pulled.release.dataset_manifest(RAW.name))
        assert original_set == {
            **old_objects,
            **{key: obj for key, obj in original_set.items() if key not in old_objects},
        }
        assert len(original_set) == len(old_objects) + (not f["no_new"])
        if f["no_new"]:
            assert pulled.release.dataset_manifest(RAW.name) == f["fixed"].dataset_manifest(
                RAW.name
            )
            assert pulled.release.dataset_manifest(HEADER.name) == f["fixed"].dataset_manifest(
                HEADER.name
            )
        else:
            for key in original_set.keys() - old_objects.keys():
                assert store.put_keys.count(key) == store.get_keys.count(key) == 1
        with closing(open_connection(pulled.market)) as conn:
            assert (
                conn.execute(
                    "SELECT 1 FROM sqlite_schema WHERE name='equity_web_source_responses'"
                ).fetchone()
                is None
            )
            for name in (
                "equity_web_receipt_headers",
                "jquants_daily_bars",
            ):
                assert conn.execute(f"SELECT count(*) FROM {name}").fetchone() == (0,)
        generated = read_generation(result["generation_id"], path=pulled.runs)
        assert generated.result("external_assessment", "7203") == model
        assert (
            read_publication(path=pulled.runs, selection_id=result["selection_id"]).selection
            == selection
        )
        capsys.readouterr()
        assert (
            opportunity(
                [
                    "evidence",
                    "--market",
                    "JP",
                    "--generation-id",
                    result["generation_id"],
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
        assert evidence["generation_id"] == result["generation_id"]
        assert evidence["observation"] == model.model_dump(mode="json")
        # Actual full hot hydration of the newly selected compact Market. The
        # fixed body-free proof is regenerated, but old original bodies are not.
        f["store"].get_keys.clear()
        mirror = tmp_path / "current-native-full"
        with lake_session() as session:
            report = snapshot_write_cli.hydrate_release(
                session,
                LakeObjectCache(root=mirror, source=f["source"]),
                store=pulled.market,
                release=pulled.release,
                bucket=None,
                mode="full",
            )
        assert RAW.name not in report.rows
        assert (report.retained_rows.rows, report.retained_rows.row_sha256) == (
            handoff.header_rows,
            handoff.header_sha256,
        )
    assert not original_set.keys() & set(store.get_keys)
    verify_held(store, handle)
    release_lease(store, handle)
