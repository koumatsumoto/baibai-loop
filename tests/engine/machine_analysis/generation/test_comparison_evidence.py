"""前回公開モデルは有限の任意seedであり、L1の代替ではない。"""

import gzip
import sqlite3
from concurrent.futures import Future
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from threading import Event
from types import SimpleNamespace

import pytest
from tests.helpers.external_assessment_html import monex_eps_section, monex_html
from tests.helpers.external_assessment_responses import response
from tests.helpers.financial_native import fixed_empty_financial_input
from tests.helpers.master_calendar_native import pinned_jp_listing, seed_listing_session
from tests.helpers.model_generation import fixture_plan, materialize_generation, publish_generation

from baibai_engine.machine_analysis.generation import query
from baibai_engine.machine_analysis.generation.comparison_evidence import SavedComparisonEvidence
from baibai_engine.machine_analysis.generation.contracts import (
    GeneratedModel,
    GenerationMetadata,
    InputSnapshot,
    ModelGeneration,
    ModelGenerationStream,
)
from baibai_engine.machine_analysis.generation.store import ModelGenerationStore
from baibai_engine.machine_analysis.models.external_assessment.analysis import analyze
from baibai_engine.machine_analysis.models.external_assessment.models import (
    MONEX_DAY_PAIR_METHOD_VERSION,
)
from baibai_engine.machine_analysis.observations.external_assessments.history import (
    ModelValuationHistory,
    MonexGenerationWindow,
    ObservationHistory,
)
from baibai_engine.machine_analysis.observations.external_assessments.monex_generation import (
    MonexEPSSeed,
)
from baibai_engine.machine_analysis.observations.external_assessments.monex_receipt import (
    project_monex_eps,
)
from baibai_engine.machine_analysis.observations.external_assessments.normalization import monex
from baibai_engine.machine_analysis.observations.external_assessments.normalization.decode import (
    decode_attempt,
)

DAY = date(2026, 11, 1)
AT = datetime(2026, 11, 1, tzinfo=UTC)
MARKET = InputSnapshot(kind="lake_release", reference="serving", sha256="a" * 64)


def generation(*, reference="serving", market=MARKET, as_of=DAY, evaluated=AT):
    return ModelGeneration(
        schema_version=2,
        subject_plan=fixture_plan(stocks=("1234", "5678", "9999")),
        generation_id=f"models-{reference}",
        as_of=as_of,
        evaluation_time=evaluated,
        inputs={"market": market},
        models=tuple(
            GeneratedModel(
                model_id=model,
                subject=ticker,
                calculation_revision="fixture",
                payload={
                    "financial": {
                        "reported_comparisons": [
                            {
                                "observation": {
                                    "ticker": ticker,
                                    "document": f"{reference}-{ticker}",
                                }
                            },
                            {"observation": {"ticker": "wrong-subject"}},
                            None,
                        ]
                    }
                },
            )
            for ticker in ("1234", "5678", "9999")
            for model in ("company_financials", "company_growth")
        ),
    )


def observations(path, *, market=MARKET, tickers=("1234",)):
    return SavedComparisonEvidence(market, path).observations(tickers=tickers, known_at=AT)


def test_only_pinned_serving_generation_is_read_not_newer_or_failed_attempt(tmp_path):
    path = tmp_path / "runs"
    store = ModelGenerationStore(path)
    publish_generation(generation(), path=path)
    publish_generation(generation(reference="newer"), path=path)
    failed = generation(reference="failed")

    def partial():
        yield failed.models[0]
        raise ValueError("failed publication")

    with pytest.raises(ValueError, match="failed publication"):
        store.publish_stream(
            ModelGenerationStream(
                GenerationMetadata.model_validate(failed.model_dump(exclude={"models"})),
                ("1234",),
                partial(),
            )
        )
    assert list(observations(path)) == [{"ticker": "1234", "document": "serving-1234"}]
    assert list(observations(path, market=MARKET.model_copy(update={"reference": "absent"}))) == []
    assert list(observations(path, market=MARKET.model_copy(update={"reference": "failed"}))) == []


@pytest.mark.parametrize("change", ["hash", "reference", "evaluation_time", "kind"])
def test_identity_and_future_evaluation_reject_before_payload_decode(tmp_path, monkeypatch, change):
    path = tmp_path / "runs"
    value = generation()
    if change in {"hash", "reference", "kind"}:
        field, replacement = {
            "hash": ("sha256", "b" * 64),
            "reference": ("reference", "other"),
            "kind": ("kind", "sqlite_snapshot"),
        }[change]
        value = value.model_copy(
            update={"inputs": {"market": MARKET.model_copy(update={field: replacement})}}
        )
    else:
        value = value.model_copy(update={"evaluation_time": AT + timedelta(days=1)})
    publish_generation(value, path=path)

    def forbidden(*args):
        raise AssertionError("rejected metadata must not expand model payloads")

    monkeypatch.setattr(query, "_decode_model", forbidden)
    assert list(observations(path)) == []


@pytest.mark.parametrize(
    "damage", ["missing", "obsolete", "not_sqlite", "gzip", "json", "payload", "shape"]
)
def test_missing_legacy_or_damaged_optional_store_is_a_cold_miss(tmp_path, damage):
    path = tmp_path / "runs"
    if damage == "obsolete":
        with closing(sqlite3.connect(path)) as connection:
            connection.execute("CREATE TABLE legacy(value TEXT)")
    elif damage == "not_sqlite":
        path.write_bytes(b"not a database")
    elif damage != "missing":
        publish_generation(generation(), path=path)
        body = {
            "gzip": b"broken gzip",
            "json": gzip.compress(b"{"),
            "payload": gzip.compress(b"[]"),
            "shape": gzip.compress(b'{"financial":{"reported_comparisons":"obsolete"}}'),
        }[damage]
        with closing(sqlite3.connect(path)) as connection, connection:
            connection.execute("UPDATE generated_model SET payload_gzip=?", (body,))
    before = path.read_bytes() if path.exists() else None
    assert list(observations(path)) == []
    assert (path.read_bytes() if path.exists() else None) == before


def test_only_requested_company_financials_decode_one_company_per_iteration(tmp_path, monkeypatch):
    path = tmp_path / "runs"
    publish_generation(generation(), path=path)
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute(
            "UPDATE generated_model SET payload_gzip=? WHERE model_id!='company_financials' OR subject='9999'",
            (b"unrelated malformed payload must never decode",),
        )
    decoded = []
    decode = query._decode_model

    def record(model, ticker, *args):
        decoded.append((model, ticker))
        return decode(model, ticker, *args)

    monkeypatch.setattr(query, "_decode_model", record)
    stream = observations(path, tickers=("5678", "1234", "1234"))
    assert decoded == []
    assert next(stream)["ticker"] == "1234"
    assert decoded == [("company_financials", "1234")]
    assert next(stream)["ticker"] == "5678"
    assert decoded == [("company_financials", "1234"), ("company_financials", "5678")]
    assert list(stream) == []


@pytest.mark.parametrize(
    ("other_ticker", "expected_parses", "prior_day_offset"), [("5678", 0, 0), ("1873", 1, 1)]
)
def test_generation_reuses_saved_comparisons_with_identical_complete_output(
    tmp_path, mocker, monkeypatch, other_ticker, expected_parses, prior_day_offset
):
    from tests.helpers.lake_release import market_store
    from tests.jobs.integration.test_edinet_fixed_consumer_input import ASOF, fixtures

    from baibai_engine.machine_analysis.generation import inputs
    from baibai_engine.machine_analysis.generation.edinet_inputs import (
        read_edinet_input,
        retain_edinet_input,
    )
    from baibai_engine.machine_analysis.models.company_financials.metrics.models import (
        DEFAULT_TTM_RULES,
    )
    from baibai_engine.machine_analysis.models.company_growth.models import InputRelease
    from baibai_engine.machine_analysis.observations.financials import edinet_comparison_reader
    from baibai_engine.storage.snapshots.writer import sealed_sqlite_snapshot
    from baibai_jobs.integration.edinet_list_native import materialize_lists

    store, _, _, lists, archives, _ = fixtures(tmp_path / "native")
    market = market_store(tmp_path / "market.sqlite")
    materialize_lists(lists, market)
    seed_listing_session(market, ASOF)
    runs = tmp_path / "runs.sqlite"
    prior_at = datetime.combine(ASOF + timedelta(days=1), datetime.min.time(), tzinfo=UTC)
    current_at = prior_at + timedelta(hours=1)
    with sealed_sqlite_snapshot(sqlite_path=market, mirror_root=tmp_path / "lake") as snapshot:
        fixed = read_edinet_input(
            store, retain_edinet_input(store, lists, archives, selected_at=prior_at)
        )
        arguments = dict(
            generation_id="models-serving",
            current_master=pinned_jp_listing(as_of=ASOF, tickers=("436A", other_ticker)),
            financial_input=fixed_empty_financial_input(tmp_path / "financial-native", ASOF),
            market_snapshot=snapshot,
            market_release=InputRelease(release_id="serving", manifest_sha256="a" * 64),
            economic_input=None,
            edinet_input=fixed,
            as_of=ASOF,
            evaluation_time=current_at,
            ttm_rules=DEFAULT_TTM_RULES,
            tickers=("436A", f" {other_ticker} ", "436A"),
        )
        store.get_keys.clear()
        with monkeypatch.context() as serial:
            serial.setattr(inputs, "_schedule_price_read", lambda *_: None)
            cold = materialize_generation(inputs.read_and_generate_models(**arguments))
        cold_archive_gets = [key for key in store.get_keys if key.endswith(".zip")]
        assert cold_archive_gets
        assert cold.result("company_financials", "436A").payload["financial"][
            "reported_comparisons"
        ]
        # A manually dated run can finish before the routine run with an earlier label.
        previous = materialize_generation(
            inputs.read_and_generate_models(
                **(
                    arguments
                    | {
                        "as_of": ASOF + timedelta(days=prior_day_offset),
                        "evaluation_time": prior_at,
                    }
                )
            )
        )
        publish_generation(previous, path=runs)
        saved_generation = runs.read_bytes()
        source = SavedComparisonEvidence(MARKET, runs)
        observations_spy = mocker.spy(SavedComparisonEvidence, "observations")
        extract_spy = mocker.spy(edinet_comparison_reader, "extract_comparisons")
        decode_spy = mocker.spy(query, "_decode_model")
        store.get_keys.clear()
        archive_waiting = Event()
        price_read = inputs._read_market_price_inputs
        archive_read = type(fixed.archives).read_xbrl_zip
        price_ready = Event()

        def overlapping_price(path, **kwargs):
            assert path == snapshot.path
            assert archive_waiting.wait(timeout=5)
            result = price_read(path, **kwargs)
            price_ready.set()
            return result

        def overlapping_archive(archives, doc_id):
            archive_waiting.set()
            assert price_ready.wait(timeout=5)
            return archive_read(archives, doc_id)

        mocker.patch.object(inputs, "_read_market_price_inputs", overlapping_price)
        mocker.patch.object(type(fixed.archives), "read_xbrl_zip", overlapping_archive)
        stream = inputs.read_and_generate_models(**arguments, comparison_evidence=source)
        warm = materialize_generation(stream)
        assert warm.model_dump_json() == cold.model_dump_json()
        assert sorted(key for key in store.get_keys if key.endswith(".zip")) == sorted(
            cold_archive_gets
        )
        assert [call.args[:2] for call in decode_spy.call_args_list] == [
            ("company_financials", ticker) for ticker in sorted(("436A", other_ticker))
        ]
        assert observations_spy.call_args.kwargs == {
            "tickers": tuple(sorted(("436A", other_ticker))),
            "known_at": current_at,
            "monex_seeds": {},
        }
        assert extract_spy.call_count == expected_parses
        assert all(call.kwargs["ticker"] != "436A" for call in extract_spy.call_args_list)
        assert runs.read_bytes() == saved_generation


@pytest.mark.parametrize("disclosure_fails", [False, True])
def test_overlapping_input_failure_keeps_disclosure_precedence_and_joins(
    tmp_path, monkeypatch, disclosure_fails
):
    from tests.helpers.lake_release import market_store

    from baibai_engine.machine_analysis.generation import inputs
    from baibai_engine.machine_analysis.models.company_financials.metrics.models import (
        DEFAULT_TTM_RULES,
    )
    from baibai_engine.machine_analysis.models.company_growth.models import InputRelease
    from baibai_engine.storage.snapshots.writer import sealed_sqlite_snapshot

    entered = Event()
    release = Event()
    finished = Event()

    def bad_price(path, **_kwargs):
        entered.set()
        try:
            assert release.wait(timeout=5)
            assert path.is_file()
            raise ValueError("invalid price basis")
        finally:
            finished.set()

    def disclosure(*_args, **_kwargs):
        assert entered.wait(timeout=5)
        release.set()
        if disclosure_fails:
            raise ValueError("invalid disclosure")
        return {}

    market = market_store(tmp_path / "market.sqlite", daily_bars=())
    seed_listing_session(market, DAY)
    monkeypatch.setattr(inputs, "_read_market_price_inputs", bad_price)
    monkeypatch.setattr(inputs, "read_comparison_population", disclosure)
    expected = "invalid disclosure" if disclosure_fails else "invalid price basis"
    with sealed_sqlite_snapshot(sqlite_path=market, mirror_root=tmp_path / "lake") as snapshot:
        fixed = SimpleNamespace(selected_at=snapshot.sealed_at, archives=None)
        with pytest.raises(ValueError, match=expected):
            inputs.read_and_generate_models(
                generation_id="model-input-failure",
                current_master=pinned_jp_listing(as_of=DAY),
                financial_input=fixed_empty_financial_input(tmp_path / "financial-native", DAY),
                market_snapshot=snapshot,
                market_release=InputRelease(release_id="test-release", manifest_sha256="a" * 64),
                economic_input=None,
                edinet_input=fixed,
                as_of=DAY,
                evaluation_time=snapshot.sealed_at,
                ttm_rules=DEFAULT_TTM_RULES,
                tickers=(),
            )
        assert finished.is_set()


def test_pending_local_price_read_is_cancelled_on_disclosure_failure(monkeypatch):
    from contextlib import ExitStack

    from baibai_engine.machine_analysis.generation import inputs

    queued = Future()
    drained = Event()

    class QueuedWorker:
        def __init__(self, *, max_workers):
            assert max_workers == 1

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            assert queued.cancelled()
            drained.set()

        def submit(self, _read):
            return queued

    monkeypatch.setattr(inputs, "ThreadPoolExecutor", QueuedWorker)

    def fail_disclosure():
        with ExitStack() as readers:
            inputs._schedule_price_read(readers, lambda: pytest.fail("queued work ran"))
            raise ValueError("invalid disclosure")

    with pytest.raises(ValueError, match="invalid disclosure"):
        fail_disclosure()
    assert drained.is_set()


@pytest.mark.parametrize(
    "case", ["proved", "no_proof", "old_prefix", "wrong_market", "wrong_method", "wrong_eval"]
)
@pytest.mark.parametrize("has_fiscal_eps", [True, False])
def test_prior_monex_observed_seed_uses_same_pinned_stream_only_with_retained_raw_proof(
    tmp_path, case, has_fiscal_eps
):
    ticker = "1234"
    native = response(
        "monex",
        ticker,
        (monex_html(ticker) + (monex_eps_section() if has_fiscal_eps else "")).encode(),
        url=monex.public_url(ticker),
        received_at_utc=AT,
    )
    price = decode_attempt((native,))
    assert price is not None
    eps = project_monex_eps(native, ticker=ticker, cutoff=AT, expected_prices=price)
    assert (eps.reference_eps is not None) is has_fiscal_eps
    external = analyze(
        ObservationHistory(
            ticker=ticker,
            cutoff=AT,
            monex_generation_window=MonexGenerationWindow(
                as_of=price.snapshot_date, received_through=AT
            ),
            model_valuations=(ModelValuationHistory(latest=price),),
        ),
        evaluated_at=AT,
        monex_fiscal_eps=eps,
    )
    if case == "wrong_eval":
        external = external.model_copy(update={"evaluated_at": AT + timedelta(days=1)})
    model = GeneratedModel(
        model_id="external_assessment",
        subject=ticker,
        calculation_revision="old-method"
        if case == "wrong_method"
        else MONEX_DAY_PAIR_METHOD_VERSION,
        payload=external.model_dump(mode="json"),
    )
    prior = generation()
    prior = prior.model_copy(update={"models": (*prior.models, model)})
    path = tmp_path / "runs.sqlite"
    publish_generation(prior, path=path)
    before = path.read_bytes()
    evidence = SavedComparisonEvidence(
        MARKET.model_copy(update={"sha256": "f" * 64}) if case == "wrong_market" else MARKET,
        path,
        retained_equity_through=(
            None if case == "no_proof" else DAY - timedelta(days=1) if case == "old_prefix" else DAY
        ),
    )
    seeds: dict[str, MonexEPSSeed] = {}
    observations = list(evidence.observations(tickers=(ticker,), known_at=AT, monex_seeds=seeds))
    assert observations == (
        [] if case == "wrong_market" else [{"ticker": ticker, "document": "serving-1234"}]
    )
    assert seeds == ({ticker: MonexEPSSeed(price, eps)} if case == "proved" else {})
    assert path.read_bytes() == before
