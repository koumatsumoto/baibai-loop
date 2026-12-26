"""処理の開始をflushし、成功境界だけに完了を出す。私有値は表示しない。"""

import io
import sqlite3
from contextlib import ExitStack, closing
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from tests.helpers.financial_native import fixed_empty_financial_input
from tests.helpers.lake_release import market_store
from tests.helpers.master_calendar_native import pinned_jp_listing
from tests.helpers.price_native import seed_prices
from tests.helpers.r2_store import MemoryR2Store
from tests.jobs.integration.test_model_integration import integration as integration
from tests.jobs.publication import test_calendar_native_objects as calendar

from baibai_engine.data_collection.providers.jquants import financial_native
from baibai_engine.data_collection.providers.jquants.price_native import PriceL1
from baibai_engine.machine_analysis.generation import financial_inputs, inputs
from baibai_engine.machine_analysis.generation.contracts import ModelGenerationStream
from baibai_engine.machine_analysis.models.company_financials.metrics.models import (
    DEFAULT_TTM_RULES,
)
from baibai_engine.machine_analysis.models.company_growth.models import InputRelease
from baibai_engine.storage.objects.r2 import R2Error
from baibai_engine.storage.snapshots import writer
from baibai_jobs.integration import financial_native as financial_job
from baibai_jobs.integration import models
from baibai_jobs.integration.price_native import model_input as price_model_input
from baibai_jobs.publication import snapshot_publication as publication
from baibai_jobs.publication.datasets import LAKE_DATASETS
from baibai_jobs.publication.l1_price_export import export_prices_from_native_input

CANARY = "private-path-request-release-or-error"


class FlushedLog(io.StringIO):
    flushed = ""

    def flush(self):
        self.flushed = self.getvalue()


@pytest.fixture
def progress(monkeypatch):
    output = FlushedLog()
    for module in (writer, publication, models, inputs):
        monkeypatch.setattr(module, "sys", SimpleNamespace(stderr=output))
    return output


def assert_started(progress, phase):
    assert f"phase={phase} state=start\n" in progress.flushed
    assert f"phase={phase} state=done" not in progress.flushed


@pytest.mark.parametrize("module", [writer, publication, models, inputs])
def test_phase_messages_flush_only_fixed_label_and_elapsed(module, monkeypatch, progress):
    ticks = iter((10.0, 12.125))
    monkeypatch.setattr(module, "time", SimpleNamespace(perf_counter=lambda: next(ticks)))
    started = module._phase_progress("fixed")
    assert_started(progress, "fixed")
    module._phase_progress("fixed", started)
    assert progress.flushed.endswith("phase=fixed state=done elapsed_seconds=2.125\n")
    assert len(progress.flushed.splitlines()) == 2


@pytest.mark.parametrize("failure", [False, True])
def test_seal_done_means_ready_not_context_closed(tmp_path, monkeypatch, progress, failure):
    market = market_store(tmp_path / CANARY / "market.sqlite")
    backup = writer.backup_to_new_file
    digest = writer.sha256_file
    calls = []

    def observed_backup(*args, **kwargs):
        assert_started(progress, "seal")
        assert_started(progress, "seal.backup")
        calls.append("backup")
        return backup(*args, **kwargs)

    def observed_digest(*args, **kwargs):
        assert_started(progress, "seal")
        assert "phase=seal.backup state=done elapsed_seconds=" in progress.flushed
        assert_started(progress, "seal.sha256")
        calls.append("sha256")
        if failure:
            raise ValueError(CANARY)
        return digest(*args, **kwargs)

    monkeypatch.setattr(writer, "backup_to_new_file", observed_backup)
    monkeypatch.setattr(writer, "sha256_file", observed_digest)
    if failure:
        with (
            pytest.raises(writer.LakeBuildError, match=CANARY),
            writer.sealed_sqlite_snapshot(sqlite_path=market, mirror_root=tmp_path / "mirror"),
        ):
            pytest.fail("failed seal must not be yielded")
        assert_started(progress, "seal")
        assert_started(progress, "seal.sha256")
    else:
        with writer.sealed_sqlite_snapshot(
            sqlite_path=market, mirror_root=tmp_path / "mirror"
        ) as sealed:
            assert sealed.path.is_file()
            assert "phase=seal.sha256 state=done elapsed_seconds=" in progress.flushed
            assert "phase=seal state=done elapsed_seconds=" in progress.flushed
    assert calls == ["backup", "sha256"]
    assert CANARY not in progress.getvalue()


@pytest.mark.parametrize("failure", [False, True])
def test_dataset_done_follows_full_parity(tmp_path, monkeypatch, progress, failure):
    market = market_store(tmp_path / CANARY / "market.sqlite")
    dataset = LAKE_DATASETS["jquants.daily_bars"]
    parity = writer.validate_snapshot_parity

    def observed_parity(**kwargs):
        assert_started(progress, "export." + dataset.name)
        if failure:
            raise ValueError(CANARY)
        return parity(**kwargs)

    monkeypatch.setattr(writer, "validate_snapshot_parity", observed_parity)
    with writer.sealed_sqlite_snapshot(
        sqlite_path=market, mirror_root=tmp_path / "mirror"
    ) as sealed:
        arguments = dict(
            dataset=dataset,
            source_snapshot=sealed,
            mirror_root=tmp_path / "mirror",
            producer_git_commit="a" * 40,
            build_id=CANARY,
        )
        if failure:
            with pytest.raises(ValueError, match=CANARY):
                writer.export_dataset_snapshot(**arguments)
            assert_started(progress, "export." + dataset.name)
        else:
            report = writer.export_dataset_snapshot(**arguments)
            assert report.manifest_path.is_file()
            assert f"phase=export.{dataset.name} state=done elapsed_seconds=" in progress.flushed
    assert CANARY not in progress.getvalue()


def test_native_price_export_reports_its_dataset(tmp_path, progress):
    market = market_store(
        tmp_path / "market.sqlite",
        daily_bars=(("1301", "2026-01-31", 100.0, 1.0), ("1301", "2026-02-01", 110.0, 1.0)),
    )
    mirror, store = tmp_path / "mirror", MemoryR2Store()
    as_of = seed_prices(store, market, tmp_path / "native")
    saved = price_model_input(
        store,
        PriceL1(store, tmp_path / "fixed").fixed(),
        as_of=as_of,
        evaluated_at=datetime(2026, 2, 4, tzinfo=UTC),
        market=market,
    )
    with writer.sealed_sqlite_snapshot(sqlite_path=market, mirror_root=mirror) as snapshot:
        report = export_prices_from_native_input(
            source_snapshot=snapshot,
            saved=saved,
            mirror_root=mirror,
            producer_git_commit="a" * 40,
            build_id=CANARY,
        )
    assert report.manifest.totals.rows == 2
    assert "phase=export.jquants.daily_bars state=start\n" in progress.flushed
    assert "phase=export.jquants.daily_bars state=done elapsed_seconds=" in progress.flushed
    assert CANARY not in progress.getvalue()


def test_native_projection_and_prepare_boundaries(tmp_path, monkeypatch, progress):
    calendar.configure(monkeypatch)
    store, source = calendar.owner(tmp_path / "calendar")
    source.commit([calendar.attempt(CANARY)])
    calendar.native_dependencies(store, tmp_path)
    for phase in ("calendar", "price"):
        name = f"native_{phase}_model_input"
        original = getattr(publication, name)

        def observed(*args, _phase=phase, _original=original, **kwargs):
            assert_started(progress, "native_" + _phase)
            return _original(*args, **kwargs)

        monkeypatch.setattr(publication, name, observed)
    market = market_store(tmp_path / CANARY / "market.sqlite")
    with publication.prepare_market_lake(
        sqlite_path=market,
        mirror_root=tmp_path / "mirror",
        store=store,
        as_of=calendar.DAY,
        release_id=CANARY,
    ) as prepared:
        assert prepared.release.release_id == CANARY
        for phase in (
            "native_calendar",
            "native_price",
            "base_resolve",
            "release_prepare",
        ):
            assert f"phase={phase} state=done elapsed_seconds=" in progress.flushed
    assert CANARY not in progress.getvalue()
    assert "lake/pointers/market/current.json" not in store.values


@pytest.mark.parametrize("failure", [False, True])
def test_model_generation_done_waits_for_lazy_stream(integration, monkeypatch, progress, failure):
    arguments, events = integration
    generate = models.read_and_generate_models

    def observed_generate(**kwargs):
        assert_started(progress, "model_inputs")
        original = generate(**kwargs)

        def rows():
            assert "phase=model_inputs state=done" in progress.flushed
            assert_started(progress, "model_generation")
            yield next(original.models)
            if failure:
                raise ValueError(CANARY)
            yield from original.models

        return ModelGenerationStream(original.metadata, original.subjects, rows())

    monkeypatch.setattr(models, "read_and_generate_models", observed_generate)
    if failure:
        with pytest.raises(ValueError, match=CANARY):
            models.integrate_models(**arguments)
        assert_started(progress, "model_generation")
        assert "phase=screening" not in progress.flushed
        assert "phase=lake_stage" not in progress.flushed
        assert "publish" not in events
        assert not arguments["runs"].exists()
    else:
        result = models.integrate_models(**arguments)
        assert result["models_ready"] is True
        phases = (
            "model_inputs",
            "model_generation",
            "screening",
            "lake_stage",
            "machine_publish",
        )
        expected = [
            "phase=native_financial state=start",
            "phase=native_financial state=done",
            "phase=economic_input state=start",
            "phase=economic_input_retain state=start",
            "phase=economic_input_retain state=done",
            "phase=economic_input_rebuild state=start",
            "phase=economic_input_rebuild state=done",
            "phase=economic_input state=done",
        ] + [f"phase={phase} state={state}" for phase in phases for state in ("start", "done")]
        lines = [
            "phase=" + line.split("phase=", 1)[1].split(" elapsed_seconds=")[0]
            for line in progress.flushed.splitlines()
            if "phase=" in line
        ]
        assert lines == expected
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
    assert CANARY not in progress.getvalue()


@pytest.mark.parametrize(
    ("phase", "operation"),
    [
        ("economic_input_retain", "retain"),
        ("economic_input_rebuild", "rebuild"),
        ("model_inputs", "read_and_generate_models"),
        ("screening", "evaluate_discovery_rows"),
        ("lake_stage", "stage_prepared_market_lake"),
        ("machine_publish", "_publish_machine"),
    ],
)
def test_failed_phase_never_logs_done_or_publishes(
    integration, monkeypatch, progress, phase, operation
):
    arguments, events = integration
    error = ValueError(CANARY)

    def fail(*args, **kwargs):
        assert_started(progress, phase)
        raise error

    target = models.EconomicInputSession if operation in {"retain", "rebuild"} else models
    monkeypatch.setattr(target, operation, fail)
    with pytest.raises(ValueError, match=CANARY) as caught:
        models.integrate_models(**arguments)
    assert caught.value is error
    assert_started(progress, phase)
    assert "phase=machine_publish state=done" not in progress.flushed
    assert "publish" not in events
    assert CANARY not in progress.getvalue()


@pytest.mark.parametrize("phase", ["model_generation", "screening"])
@pytest.mark.parametrize("error_type", [sqlite3.DatabaseError, OSError])
def test_model_write_or_screening_failure_propagates(
    integration, monkeypatch, progress, caplog, phase, error_type
):
    arguments, events = integration
    error = error_type(CANARY)

    def fail(*args, **kwargs):
        raise error

    if phase == "model_generation":
        monkeypatch.setattr(models.ModelGenerationStore, "publish_stream", fail)
    else:
        monkeypatch.setattr(models, "evaluate_discovery_rows", fail)
    with pytest.raises(error_type, match=CANARY) as caught:
        models.integrate_models(**arguments)
    assert caught.value is error
    assert_started(progress, phase)
    assert "phase=machine_publish state=done" not in progress.flushed
    assert "publish" not in events
    assert CANARY not in progress.getvalue() + caplog.text


def test_native_financial_failure_keeps_start_only(integration, monkeypatch, progress):
    arguments, _events = integration
    monkeypatch.setattr(
        models, "FinancialL1", lambda *args: SimpleNamespace(fixed=lambda: object())
    )
    error = ValueError(CANARY)

    def fail(*args, **kwargs):
        assert_started(progress, "native_financial")
        raise error

    monkeypatch.setattr(models, "native_financial_model_input", fail)
    with pytest.raises(ValueError, match=CANARY) as caught:
        models.integrate_models(**arguments)
    assert caught.value is error
    assert_started(progress, "native_financial")
    assert "phase=economic_input" not in progress.flushed
    assert CANARY not in progress.getvalue()


@pytest.mark.parametrize("phase", ["source_head", "source_packs", "retained_descriptor"])
def test_financial_r2_failure_reports_which_existing_read_failed(
    integration, monkeypatch, progress, capsys, phase
):
    arguments, events = integration
    store = arguments["store"]
    start_puts = len(store.put_keys)
    error = R2Error(CANARY, http_status=500)
    observed = []

    def record(read):
        def get(key):
            if key == financial_native.HEAD_KEY:
                owner = "source_head"
            elif key.startswith(financial_native.PREFIX + "packs/"):
                owner = "source_packs"
            elif key.startswith(financial_inputs.INPUT_PREFIX):
                owner = "retained_descriptor"
            else:
                return read(key)
            observed.append((owner, key))
            if owner == phase:
                raise error
            return read(key)

        return get

    monkeypatch.setattr(store, "get_bytes", record(store.get_bytes))
    monkeypatch.setattr(store, "get_bytes_with_metadata", record(store.get_bytes_with_metadata))
    with pytest.raises(R2Error) as caught:
        models.integrate_models(**arguments)
    assert caught.value is error
    phases = ["source_head", "source_packs", "retained_descriptor"]
    assert [owner for owner, _ in observed] == phases[: phases.index(phase) + 1]
    # Descriptor retention may have finished its immutable PUT already. A
    # failed readback must not try another PUT or publish the Machine.
    expected_puts = [observed[-1][1]] if phase == "retained_descriptor" else []
    assert store.put_keys[start_puts:] == expected_puts
    assert "prepare" not in events
    assert "publish" not in events
    assert "phase=economic_input" not in progress.flushed
    assert_started(progress, "native_financial")
    assert capsys.readouterr().err == f"native financial: phase={phase} state=r2_error\n"


def test_financial_r2_error_survives_a_failed_log_flush(monkeypatch):
    class BrokenLog(io.StringIO):
        def flush(self):
            raise OSError("broken log")

    monkeypatch.setattr(financial_job, "sys", SimpleNamespace(stderr=BrokenLog()))
    error = R2Error(CANARY, http_status=500)
    with (
        pytest.raises(R2Error) as caught,
        financial_job.report_financial_r2_failure("source_packs"),
    ):
        raise error

    assert caught.value is error


@pytest.mark.parametrize("failure", [None, "edinet_comparisons", "pdf_financials", "price_series"])
def test_input_read_boundaries_preserve_failure(tmp_path, monkeypatch, progress, caplog, failure):
    phases = {
        "edinet_comparisons": "read_comparison_population",
        "pdf_financials": "read_pdf_statements",
        "price_series": "prepare_market_context_from_bars",
    }
    error = ValueError(CANARY)
    for phase, name in phases.items():
        original = getattr(inputs, name)

        def observed(*args, _phase=phase, _original=original, **kwargs):
            assert_started(progress, _phase)
            if failure == _phase:
                raise error
            return _original(*args, **kwargs)

        monkeypatch.setattr(inputs, name, observed)
    market = market_store(tmp_path / CANARY / "market.sqlite")
    with closing(sqlite3.connect(market)) as connection, connection:
        connection.execute(
            "INSERT INTO jquants_market_calendar VALUES (?, '1')", (calendar.DAY.isoformat(),)
        )
    with writer.sealed_sqlite_snapshot(
        sqlite_path=market, mirror_root=tmp_path / "mirror"
    ) as sealed:
        arguments = dict(
            generation_id=CANARY,
            financial_input=fixed_empty_financial_input(
                tmp_path / "financial-native", calendar.DAY
            ),
            market_snapshot=sealed,
            market_release=InputRelease(release_id=CANARY, manifest_sha256="a" * 64),
            economic_input=None,
            current_master=pinned_jp_listing(as_of=calendar.DAY),
            as_of=calendar.DAY,
            evaluation_time=calendar.AT,
            ttm_rules=DEFAULT_TTM_RULES,
            tickers=("1301",),
        )
        if failure is None:
            generated = inputs.read_and_generate_models(**arguments)
            assert generated.subjects == ("1301",)
            for phase in phases:
                assert f"phase={phase} state=done elapsed_seconds=" in progress.flushed
        else:
            with pytest.raises(ValueError, match=CANARY) as caught:
                inputs.read_and_generate_models(**arguments)
            assert caught.value is error
        if failure is not None:
            assert_started(progress, failure)
    assert CANARY not in progress.getvalue()
    assert CANARY not in caplog.text


def test_machine_publication_releases_the_checked_input_after_market_before_runs(
    tmp_path, monkeypatch, progress
):
    market = market_store(tmp_path / "market.sqlite")
    mirror = tmp_path / "mirror"
    events = []
    release = SimpleNamespace(manifest=object())
    previous = object()
    staged = SimpleNamespace(pointer=SimpleNamespace(release_id="new", manifest_sha256="a" * 64))
    pointer = SimpleNamespace(
        machine=SimpleNamespace(market=SimpleNamespace(size=6), runs=SimpleNamespace(size=10))
    )
    monkeypatch.setattr(models, "resolve_release", lambda *args, **kwargs: release)
    monkeypatch.setattr(models, "edinet_metrics_contract_is_current", lambda _: True)

    with ExitStack() as preparation:
        sealed = preparation.enter_context(
            writer.sealed_sqlite_snapshot(sqlite_path=market, mirror_root=mirror)
        )
        prepared = SimpleNamespace(
            source_snapshot=sealed, export=SimpleNamespace(store_origin=previous)
        )

        def compact(source, output, **kwargs):
            assert_started(progress, "machine_market_transfer")
            assert source is sealed
            assert source.path.is_file()
            assert kwargs["release"] is release
            assert kwargs["expected_seal_origin"] is previous
            events.append("market")
            output.touch()

        def close_prepared():
            assert events == ["market"]
            assert sealed.path.is_file()
            preparation.close()
            assert not sealed.path.exists()
            events.append("close")

        def runs(source, output, **kwargs):
            assert_started(progress, "machine_runs_transfer")
            assert events == ["market", "close"]
            events.append("runs")
            output.touch()

        def remote(*args, **kwargs):
            assert_started(progress, "machine_pair_publish")
            assert events == ["market", "close", "runs", "lease"]
            assert kwargs["market"].is_file()
            assert kwargs["runs"].is_file()
            events.append("remote")
            return SimpleNamespace(current=SimpleNamespace(pointer=pointer)), True

        monkeypatch.setattr(models, "prepare_market_transfer", compact)
        monkeypatch.setattr(models, "create_snapshot", runs)
        monkeypatch.setattr(models, "publish_staged_machine", remote)
        result = models._publish_machine(
            store=object(),
            staged=staged,
            base=object(),
            prepared=prepared,
            release_prepared=close_prepared,
            runs=tmp_path / "runs.sqlite",
            mirror=mirror,
            bucket=None,
            while_held=lambda: events.append("lease"),
        )
    assert result["market_bytes"] == 6
    assert result["runs_bytes"] == 10
    assert events == ["market", "close", "runs", "lease", "remote"]
    for phase in ("machine_market_transfer", "machine_runs_transfer", "machine_pair_publish"):
        assert f"phase={phase} state=done elapsed_seconds=" in progress.flushed
