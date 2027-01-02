"""Normal generation fixes native economic membership, without a daily DB copy."""

import json
import sqlite3
from contextlib import closing, nullcontext
from datetime import date, timedelta

import pytest
from tests.helpers.edinet_native import empty_edinet_input
from tests.helpers.financial_native import seed_empty_financial
from tests.helpers.lake_policy import narrow_release_policy
from tests.helpers.lake_release import market_store
from tests.helpers.master_calendar_native import pinned_jp_listing, seed_calendar
from tests.helpers.model_generation import seed_previous_selection_method
from tests.helpers.price_native import seed_prices
from tests.helpers.r2_store import CheckedMemoryR2Store
from tests.helpers.tradingview_market import CLOCK, capture

import baibai_jobs.integration.models as job
import baibai_jobs.publication.snapshot_publication as publication
from baibai_engine.cli.investment_judgment import main as research_cli
from baibai_engine.data_collection.providers.tradingview.market_receipts import (
    retain_market_capture,
)
from baibai_engine.data_collection.receipts.native_sources.confirmations import (
    confirm_source_response,
)
from baibai_engine.data_collection.receipts.native_sources.store import initialize_database
from baibai_engine.machine_analysis.generation.economic_inputs import (
    EconomicInputSession,
    rebuild_economic_input,
)
from baibai_engine.machine_analysis.generation.query import read_generation
from baibai_engine.machine_analysis.screening.discovery_contract import DiscoverySelection
from baibai_engine.machine_analysis.screening.selection_query import read_publication
from baibai_engine.storage.objects.r2 import LakePublishError
from baibai_engine.storage.snapshots.keys import current_release_pointer_key
from baibai_engine.storage.snapshots.models import canonical_lake_model_bytes
from baibai_engine.storage.snapshots.objects import LocalMirrorSource
from baibai_jobs.cli import main as jobs_cli
from baibai_jobs.publication.datasets import LAKE_DATASETS
from baibai_jobs.publication.machine_current import require_market_origin, require_runs_publication

DAY = date(2026, 1, 5)


def seed(path, *, value="100000", at=CLOCK):
    with closing(initialize_database(path)) as connection, connection:
        confirm_source_response(
            connection,
            source_id="fred-payems",
            fetched_at=at,
            records_by_day={date(2026, 1, 1): [{"PAYEMS": value}]},
        )


@pytest.fixture
def integration(tmp_path, monkeypatch):
    names = ("jquants.daily_bars", "jquants.market_calendar")
    narrow_release_policy(monkeypatch, datasets=names)
    monkeypatch.setattr(publication, "LAKE_DATASETS", {name: LAKE_DATASETS[name] for name in names})
    monkeypatch.setattr(publication, "lake_verified_git_commit", lambda: "a" * 40)
    monkeypatch.setattr(job, "_load_handle", lambda _: None)
    monkeypatch.setattr(job, "verify_held", lambda *_: None)
    monkeypatch.setattr(
        job, "open_lake_source", lambda *, mirror, **_: nullcontext(LocalMirrorSource(mirror))
    )
    market = market_store(
        tmp_path / "market.sqlite",
        daily_bars=(("1301", DAY.isoformat(), 100, 1),),
        short_sale_reports=(),
    )
    economic = tmp_path / "economic.sqlite"
    seed(economic)
    with closing(initialize_database(economic)) as connection:
        retain_market_capture(connection, capture())
    store = CheckedMemoryR2Store()
    seed_empty_financial(store, tmp_path / "financial-native", DAY)
    seed_prices(store, market, tmp_path / "native-price", as_of=DAY)
    seed_calendar(store, market, tmp_path / "native-calendar", as_of=DAY)
    return dict(
        store=store,
        edinet_input=empty_edinet_input(store, tmp_path),
        market=market,
        economic=economic,
        runs=tmp_path / "runs.sqlite",
        mirror=tmp_path / "mirror",
        as_of=DAY,
        current_master=pinned_jp_listing(as_of=DAY),
        lease_handle=tmp_path / "lease",
        growth_start=None,
    )


def test_daily_cli_generates_without_articles_and_retains_economic_input(
    integration, tmp_path, monkeypatch, capsys
):
    args = integration
    original = args["economic"].read_bytes()
    # The CLI consumes an existing Machine pair; publish a real synthetic predecessor.
    prior = job.integrate_models(**args)
    assert prior["models_ready"] is True
    prior_pair = job.read_machine_current(args["store"]).pointer.machine

    class FixtureTransport:
        def __new__(
            cls, *, bucket, env=None, verify_put_with_head=True, socket_timeout_seconds=None
        ):
            assert socket_timeout_seconds in (None, 5)
            return args["store"]

    monkeypatch.setattr(job, "Boto3R2Store", FixtureTransport)
    monkeypatch.setenv("GITHUB_REPOSITORY", "example/baibai-loop")
    monkeypatch.setenv("GITHUB_REF", "refs/heads/main")
    monkeypatch.setenv(
        "GITHUB_WORKFLOW_REF",
        "example/baibai-loop/.github/workflows/cloud-daily-batch-current.yml@refs/heads/main",
    )
    monkeypatch.setenv("GITHUB_RUN_ID", "1")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "1")
    report = tmp_path / "report.json"
    report.write_text(
        json.dumps({"asof": DAY.isoformat(), "edinet_input": args["edinet_input"].model_dump()})
    )
    notice = tmp_path / "notice.json"
    listing = tmp_path / "current.json"
    pinned_jp_listing(as_of=DAY, output=listing)
    assert (
        jobs_cli(
            [
                "model-integration",
                "--asof",
                DAY.isoformat(),
                "--market",
                str(args["market"]),
                "--economic",
                str(args["economic"]),
                "--runs",
                str(args["runs"]),
                "--mirror",
                str(args["mirror"]),
                "--lease-handle",
                str(args["lease_handle"]),
                "--integration-report",
                str(report),
                "--notice-output",
                str(notice),
                "--daily-origin",
                "--current-listing-master",
                str(listing),
            ]
        )
        == 0
    )
    result = json.loads(notice.read_bytes())
    assert result["models_ready"] is True
    assert result["daily_run"] == "1-1"
    assert args["economic"].read_bytes() == original
    machine = job.read_machine_current(args["store"]).pointer
    assert machine is not None
    assert machine.machine is not None
    for role, validate in (("market", require_market_origin), ("runs", require_runs_publication)):
        member = getattr(machine.machine, role)
        loaded = tmp_path / f"readback-{role}.sqlite"
        args["store"].download_file(
            member.key, loaded, expect_bytes=member.size, expect_etag=member.etag
        )
        validate(machine, loaded)
        assert getattr(prior_pair, role).key not in args["store"].values
    readback_runs = tmp_path / "readback-runs.sqlite"
    for path in (args["runs"], readback_runs):
        assert read_generation(prior["generation_id"], path=path) is None
        assert read_publication(path=path, selection_id=prior["selection_id"]) is None
    # Use the actual transferred fixture bytes, not the producer's working Runs.
    saved = read_generation(result["generation_id"], path=readback_runs)
    assert saved is not None
    assert saved.generation_id != prior["generation_id"]
    assert (saved.inputs["market"].reference, saved.inputs["market"].sha256) == (
        machine.release_id,
        machine.manifest_sha256,
    )
    assert saved.subject_plan is not None
    assert {k for k, plan in saved.subject_plan.items() if plan.scope != "stock"} == {"market"}
    current = read_publication(path=readback_runs, selection_id=result["selection_id"])
    assert current is not None
    assert current.generation.generation_id == result["generation_id"]
    assert read_publication(path=args["runs"]) == current
    discovery = current.selection.result
    assert isinstance(discovery, DiscoverySelection)
    row = next(row for row in discovery.rows if row["ticker"] == "1301")
    assert (row["price"], row["price_date"]) == (100, DAY.isoformat())
    capsys.readouterr()
    assert (
        research_cli(
            [
                "selection-context",
                "--request",
                "公開された固定の価格根拠を調べる",
                "--scope",
                "discover_new",
                "--research-asof",
                DAY.isoformat(),
                "--known-at",
                current.published_at.isoformat(),
                "--generation-id",
                result["generation_id"],
                "--screening-selection-id",
                result["selection_id"],
                "--runs-path",
                str(readback_runs),
                "--db",
                str(tmp_path / "absent-app.sqlite"),
                "--compare-ticker",
                "1301",
            ],
            now=current.published_at,
        )
        == 0
    )
    context = json.loads(capsys.readouterr().out)
    assert context["status"] == "ready"
    assert context["generation_id"] == saved.generation_id
    assert context["screening_selection_id"] == current.selection_id
    assert context["discovery"]["rows"] == [row]
    assert (
        context["model_inputs"]["securities"]["1301"]["models"]["market_context"]["price"]["close"]
        == 100
    )
    identity = saved.inputs["economic"]
    assert identity.kind == "native_l1"
    assert identity.sha256 == result["economic_input_sha256"]
    actual = saved.result("market_context", "market").payload
    expected = {key: actual[key] for key in ("reading", "tradingview_market")}
    payrolls = next(
        row for row in actual["reading"]["series"] if row["series_id"] == "us.nonfarm_payrolls"
    )
    assert (payrolls["latest_value"], payrolls["observed_at"]) == (100000, "2026-01-01")
    assert payrolls["vintage_at"] == CLOCK.isoformat()
    cold = rebuild_economic_input(args["store"], args["economic"], identity)
    assert (cold.as_of, cold.evaluation_time) == (saved.as_of, saved.evaluation_time)
    assert cold.context == expected
    objects = {
        key: value
        for key, value in args["store"].values.items()
        if key.startswith("fixed-inputs/economic/")
    }
    assert objects
    assert all(item.content_type == "application/json" for item in objects.values())
    assert all(b'PAYEMS": "100000"' not in item.body for item in objects.values())
    root = json.loads(
        objects[f"fixed-inputs/economic/v1/{identity.descriptor['selection_sha256']}.json"].body
    )
    assert root["as_of"] == saved.as_of.isoformat()
    assert root["evaluation_time"] == saved.evaluation_time.isoformat().replace("+00:00", "Z")

    seed(args["economic"], value="200000", at=CLOCK + timedelta(minutes=2))
    with closing(initialize_database(args["economic"])) as connection:
        retain_market_capture(
            connection,
            capture(receipt_id="failed-later", error=True, received=CLOCK + timedelta(minutes=3)),
        )
    later = EconomicInputSession(args["store"]).retain(
        args["economic"], as_of=saved.as_of, evaluation_time=saved.evaluation_time
    )
    assert rebuild_economic_input(args["store"], args["economic"], later).context != expected
    args["runs"].unlink()  # L2 results are not an input to the cold calculation.
    after = args["economic"].read_bytes()
    assert rebuild_economic_input(args["store"], args["economic"], identity).context == expected
    assert args["economic"].read_bytes() == after


@pytest.mark.parametrize("failure", ["metadata", "original"])
def test_economic_fixed_input_failure_does_not_publish_generation_or_lake(
    integration, monkeypatch, failure
):
    args = integration
    if failure == "metadata":
        put = args["store"].put_file

        def fail_metadata(key, *values, **kwargs):
            if key.startswith("fixed-inputs/economic/"):
                raise LakePublishError("fixed metadata not saved")
            return put(key, *values, **kwargs)

        monkeypatch.setattr(args["store"], "put_file", fail_metadata)
        error = LakePublishError
    else:
        retain = job.EconomicInputSession.retain

        def remove_original(*values, **kwargs):
            saved = retain(*values, **kwargs)
            with closing(sqlite3.connect(args["economic"])) as connection, connection:
                connection.execute("DELETE FROM economic_source_records")
            return saved

        monkeypatch.setattr(job.EconomicInputSession, "retain", remove_original)
        error = ValueError
    with pytest.raises(error):
        job.integrate_models(**args)
    assert not args["runs"].exists()
    assert current_release_pointer_key() not in args["store"].values


@pytest.mark.parametrize(
    "mode",
    [
        "identical",
        "git-only",
        "producer-recipe-changed",
        "prior-selection-method",
        "prior-recipe-missing",
        "new-economic",
        "new-price",
        "prior-growth-window",
        "failure",
        "handoff",
        "old-report",
        "old-asof",
        "ordinary-identical",
        "ordinary-new-economic",
        "ordinary-new-price",
        "ordinary-handoff",
        "ordinary-producer-recipe-changed",
    ],
)
def test_daily_cli_preserves_date_and_only_recomputes_for_material_input(
    integration, tmp_path, monkeypatch, mode
):
    from datetime import UTC, datetime

    import baibai_jobs.integration.sources as sources
    from baibai_engine.data_collection.providers.jquants.contracts import JQuantsPage
    from baibai_engine.data_collection.providers.jquants.price_native import PriceAttempt, PriceL1
    from baibai_engine.machine_analysis.generation.edinet_inputs import (
        read_edinet_input,
        retain_edinet_input,
    )

    ordinary = mode.startswith("ordinary-")
    mode = mode.removeprefix("ordinary-")
    args = integration
    store = args["store"]
    monkeypatch.setattr(job, "producer_recipe_sha256", lambda: "a" * 64)
    with monkeypatch.context() as previous:
        if mode == "prior-recipe-missing":
            generate = job.read_and_generate_models

            def old_generation(**kwargs):
                kwargs.pop("producer_recipe_sha256")
                return generate(**kwargs)

            previous.setattr(job, "read_and_generate_models", old_generation)
        prior = job.integrate_models(
            **{**args, "growth_start": DAY if mode == "prior-growth-window" else None}
        )
    base = job.read_machine_current(store)
    original_runs = args["runs"].read_bytes()
    assert base.pointer is not None
    before = require_runs_publication(base.pointer, args["runs"])
    assert before.producer_recipe_sha256 == (None if mode == "prior-recipe-missing" else "a" * 64)
    if mode == "prior-selection-method":
        assert base.pointer.machine is not None
        pointer = base.pointer
        seed_previous_selection_method(
            args["runs"], before.generation_id, "opportunity-discovery-v4"
        )
        # Represent the older publication on the synthetic store, including its
        # exact immutable transfer identity. The previous producer recipe is
        # deliberately equal, so policy identity itself must prevent retention.
        key = pointer.machine.runs.key
        store.store_object(key, args["runs"].read_bytes(), content_type="application/vnd.sqlite3")
        member = store.head(key)
        old_runs = pointer.machine.runs.model_copy(
            update={"etag": member.etag, "size": member.size}
        )
        previous = pointer.model_copy(
            update={"machine": pointer.machine.model_copy(update={"runs": old_runs})}
        )
        store.store_object(current_release_pointer_key(), canonical_lake_model_bytes(previous))
        base = job.read_machine_current(store)
        monkeypatch.setattr(
            job, "can_retain_current", lambda **_: pytest.fail("prior policy cannot be retained")
        )
    if mode == "git-only":
        monkeypatch.setattr(publication, "lake_verified_git_commit", lambda: "b" * 40)
    if mode == "producer-recipe-changed":
        monkeypatch.setattr(job, "producer_recipe_sha256", lambda: "b" * 64)

    class FixtureTransport:
        def __new__(
            cls, *, bucket, env=None, verify_put_with_head=True, socket_timeout_seconds=None
        ):
            return store

    monkeypatch.setattr(job, "Boto3R2Store", FixtureTransport)
    monkeypatch.setenv("GITHUB_REPOSITORY", "example/baibai-loop")
    monkeypatch.setenv("GITHUB_REF", "refs/heads/main")
    monkeypatch.setenv(
        "GITHUB_WORKFLOW_REF",
        "example/baibai-loop/.github/workflows/cloud-daily-batch-current.yml@refs/heads/main",
    )
    monkeypatch.setenv("GITHUB_RUN_ID", "12")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "1")
    old = DAY - timedelta(days=1)
    fixed = read_edinet_input(store, args["edinet_input"])
    # Same two original heads with a different genuine freeze clock.
    edinet = retain_edinet_input(
        store,
        fixed.lists,
        fixed.archives,
        selected_at=datetime.fromisoformat("2026-01-05T01:00:00+00:00"),
    )
    assert edinet != args["edinet_input"]
    if mode == "new-economic":
        seed(args["economic"], value="200000", at=CLOCK + timedelta(minutes=2))
    if mode == "new-price":
        # Same-session correction is new evidence, even though the effective
        # generation date has not advanced. Commit a genuine native attempt.
        received = datetime(2026, 1, 5, 7, 1, tzinfo=UTC)
        page = JQuantsPage(
            "daily_bars",
            {"date": DAY.isoformat()},
            received,
            json.dumps(
                {
                    "data": [
                        {
                            "Code": "13010",
                            "Date": DAY.isoformat(),
                            "O": 100,
                            "H": 104,
                            "L": 100,
                            "C": 103,
                            "Vo": 1,
                            "Va": 103,
                            "AdjFactor": 1,
                        }
                    ]
                }
            ).encode(),
        )
        PriceL1(store, tmp_path / "native-price").commit(
            (PriceAttempt("corrected-same-day", DAY, received, (page,)),)
        )

    report = tmp_path / "applied.json"
    report.write_text(
        json.dumps(
            {
                "asof": (old if mode == "old-report" else DAY).isoformat(),
                "edinet_input": edinet.model_dump(),
                "handoffs": [{"entry": {"source": "jpx", "stage_id": "new"}}]
                if mode == "handoff"
                else [],
                "extractions": {"native_lists": {"exit_code": 1}} if mode == "failure" else {},
                "external": None,
                "external_failed": [],
            }
        )
    )
    notice = tmp_path / "notice.json"
    listing = tmp_path / "current.json"
    pinned_jp_listing(as_of=DAY, output=listing)
    argv = [
        "model-integration",
        "--asof",
        (old if mode == "old-asof" else DAY).isoformat(),
        "--market",
        str(args["market"]),
        "--economic",
        str(args["economic"]),
        "--runs",
        str(args["runs"]),
        "--mirror",
        str(args["mirror"]),
        "--lease-handle",
        str(args["lease_handle"]),
        "--integration-report",
        str(report),
        "--notice-output",
        str(notice),
        "--daily-origin",
        "--current-listing-master",
        str(listing),
    ]
    if not ordinary and mode != "old-asof":
        argv += ["--late-requested-asof", old.isoformat()]
    writes = len(store.put_keys)
    status = jobs_cli(argv)
    result = json.loads(notice.read_bytes())
    if mode in {"old-report", "old-asof"}:
        assert status == 1
        assert not result["models_ready"]
        assert job.read_machine_current(store) == base
        assert len(store.put_keys) == writes
        return
    assert status == 0
    assert result["models_ready"] is True
    assert result["asof"] == DAY.isoformat()
    if ordinary:
        assert "requested_asof" not in result
    else:
        assert result["requested_asof"] == old.isoformat()
    current = job.read_machine_current(store)
    if mode in {"identical", "failure", "git-only"}:
        assert result["retained_current"] is True
        assert current == base
        assert current.payload == base.payload
        assert args["runs"].read_bytes() == original_runs
        assert result["generation_id"] == prior["generation_id"]
        assert not any(
            key.startswith(("machine/payloads/", "lake/manifests/"))
            or key == current_release_pointer_key()
            for key in store.put_keys[writes:]
        )
        # The actual source-seal CLI uses the retained pointer, then leaves a
        # genuine native failure visible to source-check.
        monkeypatch.setattr(sources, "Boto3R2Store", FixtureTransport)
        monkeypatch.setattr(sources, "_load_handle", lambda _: None)
        monkeypatch.setattr(sources, "verify_held", lambda *_: None)
        assert (
            sources.main(
                [
                    "seal",
                    "--directory",
                    str(tmp_path),
                    "--lease-handle",
                    str(args["lease_handle"]),
                    "--daily-readback-notice",
                    str(notice),
                ]
            )
            == 0
        )
        assert json.loads(report.read_bytes())["canonical_generations"] == {
            "lake_release_id": base.pointer.release_id,
            "lake_manifest_sha256": base.pointer.manifest_sha256,
        }
        assert sources.main(["check", "--directory", str(tmp_path)]) == (mode == "failure")
    else:
        assert not result.get("retained_current")
        assert current != base
        assert current.pointer is not None
        after = require_runs_publication(current.pointer, args["runs"])
        assert after.as_of == DAY
        if mode == "prior-selection-method":
            assert result["selection_method"] == "opportunity-discovery-v6"
            assert result["selection_id"].endswith("-opportunity-discovery-v6")
        assert after.producer_recipe_sha256 == (
            "b" * 64 if mode == "producer-recipe-changed" else "a" * 64
        )
        assert read_generation(prior["generation_id"], path=args["runs"]) is None
        if mode == "new-price":
            with closing(sqlite3.connect(args["market"])) as conn:
                assert conn.execute(
                    "SELECT close FROM jquants_daily_bars WHERE ticker='1301' AND traded_at=?",
                    (DAY.isoformat(),),
                ).fetchone() == (103.0,)
