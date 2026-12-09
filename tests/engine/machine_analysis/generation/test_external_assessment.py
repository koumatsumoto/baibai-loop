"""外部値の出所別selector、PIT、受領/予測の区別と副作用の境界。"""

import hashlib
import socket
import sqlite3
import subprocess
import sys
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from tests.helpers.external_assessment_observations import RECEIVED, rating, valuation

from baibai_engine.cli.external_assessment import main
from baibai_engine.machine_analysis.generation.runners.external_assessment import (
    external_assessment,
)
from baibai_engine.machine_analysis.models.external_assessment.analysis import analyze
from baibai_engine.machine_analysis.models.external_assessment.models import (
    MONEX_DAY_PAIR_METHOD_VERSION,
    SINGLE_CUTOFF_METHOD_VERSION,
    ExternalAssessment,
)
from baibai_engine.machine_analysis.observations.external_assessments.history import (
    MonexGenerationWindow,
)
from baibai_engine.machine_analysis.observations.external_assessments.models import (
    QuantsScoreObservation,
)
from baibai_engine.machine_analysis.observations.external_assessments.reader import (
    read_observation_population,
    read_observations,
)
from baibai_engine.machine_analysis.observations.external_assessments.store import save_observations
from baibai_engine.machine_analysis.observations.external_assessments.tradingview.contract import (
    COLUMNS,
    TABLE,
)
from baibai_engine.storage.sqlite.source_cache.schema import open_connection


def tv_row(path, fetched, *, status="ok", ticker="1234", **metrics):
    values = dict(
        snapshot_date=fetched.astimezone(ZoneInfo("Asia/Tokyo")).date().isoformat(),
        ticker=ticker,
        provider_symbol=f"TSE:{ticker}",
        fetched_at_utc=fetched.isoformat(),
        fetch_status=status,
        **metrics,
    )
    names = tuple(item[0] for item in COLUMNS)
    connection = open_connection(path)
    try:
        connection.execute(
            f"INSERT INTO {TABLE} ({','.join(names)}) VALUES ({','.join('?' for _ in names)})",
            tuple(values.get(name) for name in names),
        )
        connection.commit()
    finally:
        connection.close()


def read(path, cutoff=RECEIVED + timedelta(days=2)):
    return external_assessment(path, ticker="1234", cutoff=cutoff, evaluated_at=cutoff)


def quants(fetched, score_date, **changes):
    return QuantsScoreObservation(
        ticker="1234",
        fetched_at_utc=fetched,
        score_as_of_date=score_date,
        source_url="https://example.invalid/quants",
        parser_version="synthetic-1",
        **changes,
    )


def test_latest_two_are_selected_per_distributor_including_nulls(tmp_path):
    path = tmp_path / "market.sqlite"
    first = valuation(RECEIVED, distributor="monex", consensus_target=1000)
    latest = valuation(RECEIVED + timedelta(minutes=2), distributor="monex", consensus_target=1200)
    other_first = valuation(
        RECEIVED + timedelta(minutes=1), distributor="other", consensus_target=900
    )
    other_null = valuation(
        RECEIVED + timedelta(minutes=3), distributor="other", consensus_target=None
    )
    save_observations(path, [first, latest, other_first, other_null])
    sources = {source.inputs.latest.distributor: source for source in read(path).model_valuations}
    assert sources["monex"].inputs.previous == first
    assert sources["monex"].comparisons[0].delta == 200
    assert sources["other"].inputs.previous == other_first
    assert sources["other"].comparisons[0].state == "missing"
    assert sources["other"].comparisons[0].delta is None


def test_population_read_keeps_each_company_history_separate_and_matches_single_reads(tmp_path):
    path = tmp_path / "market.sqlite"
    rows = [
        valuation(RECEIVED, consensus_target=1000),
        valuation(RECEIVED + timedelta(minutes=1), consensus_target=1100),
        valuation(RECEIVED + timedelta(minutes=2), consensus_target=1200),
        valuation(RECEIVED + timedelta(minutes=3), consensus_target=2100).model_copy(
            update={"ticker": "5678"}
        ),
        valuation(RECEIVED + timedelta(minutes=4), consensus_target=2200).model_copy(
            update={"ticker": "5678"}
        ),
    ]
    save_observations(path, rows)
    cutoff = RECEIVED + timedelta(days=1)
    assert read_observation_population(path, tickers=(), cutoff=cutoff) == {}
    population = read_observation_population(path, tickers=("1234", "5678", "9999"), cutoff=cutoff)
    for ticker, history in population.items():
        assert history == read_observations(path, ticker, cutoff)
    assert population["1234"].model_valuations[0].latest.consensus_target == 1200
    assert population["1234"].model_valuations[0].previous.consensus_target == 1100
    assert population["5678"].model_valuations[0].previous.consensus_target == 2100
    assert population["9999"].model_valuations == ()


def test_original_origin_groups_do_not_merge_different_models_into_votes(tmp_path):
    path = tmp_path / "market.sqlite"
    save_observations(
        path,
        [
            valuation(
                consensus_target_origin="IFIS",
                per_company_forecast=1100,
                per_company_forecast_origin="Monex Scouter model",
            ),
            rating(origin="IFIS"),
        ],
    )
    result = read(path)
    groups = {group.origin: group.references for group in result.origin_groups}
    assert {(ref.distributor, ref.metric) for ref in groups["IFIS"]} == {
        ("monex", "consensus_target"),
    }
    assert groups["Monex Scouter model"][0].metric == "per_company_forecast"
    assert result.model_valuations[0].inputs.latest.consensus_target == 1200
    assert result.analyst_ratings == ()
    assert not hasattr(result, "composite_score")


def test_quants_native_scores_keep_separate_scale_and_basis_dates(tmp_path):
    path = tmp_path / "market.sqlite"
    first = quants(RECEIVED, "2026-10-09", growth_score=6, composite_score=60)
    latest = quants(RECEIVED + timedelta(days=1), "2026-10-10", growth_score=8, composite_score=65)
    save_observations(path, [first, latest])
    result = read(path).quants_scores[0]
    assert result.inputs.latest.score_as_of_date.isoformat() == "2026-10-10"
    assert result.inputs.previous.score_as_of_date.isoformat() == "2026-10-09"
    assert result.inputs.latest.score_scale_max == 10
    assert result.inputs.latest.composite_scale_max == 100
    assert result.comparisons[0].delta == 2
    assert result.comparisons[6].delta == 5
    assert result.comparisons[1].state == "missing"


def test_query_and_public_show_have_no_network_or_writes(tmp_path, monkeypatch, capsys):
    path = tmp_path / "market.sqlite"
    save_observations(path, [valuation(consensus_target_period=None, share_basis=None)])
    before = hashlib.sha256(path.read_bytes()).hexdigest()
    original = sqlite3.connect

    def connect(database, *args, **kwargs):
        # The canonical validator creates a private schema template in memory.
        if database == ":memory:":
            return original(database, *args, **kwargs)
        assert "mode=ro" in database
        connection = original(database, *args, **kwargs)

        def authorize(action, _a, _b, _db, _trigger):
            assert action not in {
                sqlite3.SQLITE_INSERT,
                sqlite3.SQLITE_UPDATE,
                sqlite3.SQLITE_DELETE,
                sqlite3.SQLITE_CREATE_TABLE,
                sqlite3.SQLITE_DROP_TABLE,
            }
            return sqlite3.SQLITE_OK

        connection.set_authorizer(authorize)
        return connection

    def forbidden(*_args, **_kwargs):
        pytest.fail("external assessment read attempted network I/O")

    monkeypatch.setattr(sqlite3, "connect", connect)
    monkeypatch.setattr(socket, "socket", forbidden)
    assert read(path).model_valuations[0].inputs.latest.share_basis is None
    assert (
        main(["show", "--db", str(path), "--ticker", "1234", "--cutoff", RECEIVED.isoformat()]) == 0
    )
    assert '"consensus_target"' in capsys.readouterr().out
    assert hashlib.sha256(path.read_bytes()).hexdigest() == before
    missing = tmp_path / "absent.sqlite"
    assert read(missing).model_valuations == ()
    assert not missing.exists()


def test_domain_import_does_not_start_composition_or_acquisition():
    subprocess.run(
        [
            sys.executable,
            "-c",
            """\nimport sys
from baibai_engine.machine_analysis.generation.runners.external_assessment import external_assessment
assert not any(name.startswith(("baibai_engine.investment_judgment", "baibai_engine.machine_analysis.screening", "baibai_engine.machine_analysis.models.company_financials", "baibai_engine.machine_analysis.models.market_context")) for name in sys.modules)
assert "baibai_jobs.acquisition.external_assessments.collection" not in sys.modules
assert not any(name.startswith("baibai_jobs.maintenance.tradingview") for name in sys.modules)
""",
        ],
        check=True,
    )


def test_show_parser_does_not_import_acquisition_or_store_implementations():
    subprocess.run(
        [
            sys.executable,
            "-c",
            """
import sys
from contextlib import closing
from baibai_engine.cli.external_assessment import build_parser
args = build_parser().parse_args([
    "show", "--ticker", "1234", "--cutoff", "2026-10-15T12:00:00+09:00"
])
assert args.command == "show"
assert "baibai_jobs.acquisition.external_assessments.collection" not in sys.modules
assert "baibai_engine.machine_analysis.observations.external_assessments.store" not in sys.modules
""",
        ],
        check=True,
    )


def test_saved_tradingview_revisions_are_read_without_reinterpretation(tmp_path):
    path = tmp_path / "market.sqlite"
    from baibai_engine.machine_analysis.observations.external_assessments.history import (
        TradingViewHistory,
        TradingViewObservation,
    )

    stored = TradingViewHistory(
        latest=TradingViewObservation(
            snapshot_date=RECEIVED.astimezone(ZoneInfo("Asia/Tokyo")).date(),
            ticker="1234",
            provider_symbol="TSE:1234",
            fetched_at_utc=RECEIVED,
            fetch_status="ok",
            eps_forecast_next_fy=10,
            quote_close=100,
        )
    )
    historical = read(path, RECEIVED).model_dump(mode="json")
    historical.update(
        method_version="same-series-v8-tradingview-receipts",
        tradingview={
            "inputs": stored.model_dump(mode="json"),
            "availability": "forecast_fields_present",
            "forecast_fields": ["eps_forecast_next_fy"],
            "comparison_basis": "metric_period_mapping_unconfirmed",
        },
    )
    assert ExternalAssessment.model_validate(historical).model_dump(mode="json") == historical

    # V5 recorded an explicit exclusion, V7 recorded its own comparisons.
    historical.update(
        method_version="same-series-v5-no-tradingview",
        tradingview={
            "inputs": {"latest": None, "previous": None},
            "availability": "excluded_by_source_terms",
            "forecast_fields": [],
            "comparisons": [],
        },
    )
    assert ExternalAssessment.model_validate(historical).model_dump(mode="json") == historical
    historical["method_version"] = "same-series-v7"
    historical["tradingview"]["availability"] = "not_observed"
    historical["tradingview"]["comparisons"] = [
        {"metric": "eps_forecast_next_fy", "state": "not_observed", "reason": "no_observation"}
    ]
    recorded = ExternalAssessment.model_validate(historical).tradingview
    assert [c.reason for c in recorded.comparisons] == ["no_observation"]
    assert "comparison_basis" not in recorded.model_dump()
    historical.pop("tradingview")
    with pytest.raises(ValueError, match="TradingView section differs"):
        ExternalAssessment.model_validate(historical)


def test_current_show_and_population_ignore_retired_tradingview(tmp_path, monkeypatch, capsys):
    from baibai_engine.machine_analysis.observations.external_assessments import reader

    path = tmp_path / "market.sqlite"
    tv_row(path, RECEIVED, eps_forecast_next_fy=10)
    marker = valuation(consensus_target_origin="IFIS")
    save_observations(path, [marker])
    before = path.read_bytes()
    open_reader = reader.connect_read_only

    def open_without_retired_reads(path):
        connection = open_reader(path)
        connection.set_authorizer(
            lambda action, table, *_: (
                sqlite3.SQLITE_DENY
                if action == sqlite3.SQLITE_READ and table == TABLE
                else sqlite3.SQLITE_OK
            )
        )
        return connection

    monkeypatch.setattr(reader, "connect_read_only", open_without_retired_reads)
    result = read_observation_population(path, tickers=("1234",), cutoff=RECEIVED)
    assert result["1234"].model_valuations[0].latest == marker
    assert (
        main(["show", "--db", str(path), "--ticker", "1234", "--cutoff", RECEIVED.isoformat()]) == 0
    )
    assert '"tradingview":' not in capsys.readouterr().out
    assert "tradingview" not in read(path, RECEIVED).model_dump(mode="json")
    assert path.read_bytes() == before


def test_quants_success_not_computed_success_history_keeps_missing_latest_at_cutoff(tmp_path):
    path = tmp_path / "market.sqlite"
    first = quants(RECEIVED, "2026-10-09", growth_score=6, composite_score=60)
    missing = quants(RECEIVED + timedelta(days=1), None, availability="not_computed")
    recovered = quants(
        RECEIVED + timedelta(days=2), "2026-10-11", growth_score=8, composite_score=65
    )
    assert save_observations(path, [first, missing, recovered]) == 3
    assert save_observations(path, [first, missing, recovered]) == 0
    assert read(path, RECEIVED - timedelta(microseconds=1)).quants_scores == ()
    assert read(path, RECEIVED).quants_scores[0].inputs.latest == first
    assert (
        read(path, missing.fetched_at_utc - timedelta(microseconds=1))
        .quants_scores[0]
        .inputs.latest
        == first
    )
    at_missing = read(path, missing.fetched_at_utc)
    series = at_missing.quants_scores[0]
    assert series.inputs.latest == missing
    assert series.inputs.previous == first
    assert series.inputs.latest.score_as_of_date is None
    assert series.inputs.latest.availability == "not_computed"
    assert series.comparisons[0].previous_value == 6
    assert all(item.state == "missing" for item in series.comparisons)
    assert all(item.latest_value is None and item.delta is None for item in series.comparisons)
    assert all(group.origin != "Quants Research" for group in at_missing.origin_groups)
    assert (
        read(path, recovered.fetched_at_utc - timedelta(microseconds=1))
        .quants_scores[0]
        .inputs.latest
        == missing
    )
    at_recovery = read(path, recovered.fetched_at_utc).quants_scores[0]
    assert at_recovery.inputs.latest == recovered
    assert at_recovery.inputs.previous == missing
    for index in (0, 6):
        assert at_recovery.comparisons[index].state == "recovered"
        assert at_recovery.comparisons[index].previous_value is None
        assert at_recovery.comparisons[index].delta is None
        assert not at_recovery.comparisons[index].comparable


@pytest.mark.parametrize("same_day_previous", [False, True])
def test_only_generation_monex_ranks_within_the_jst_day_even_with_two_later_receipts(
    tmp_path, same_day_previous
):
    path = tmp_path / "market.sqlite"
    # A and both later receipts have the *same UTC date*. D+1 midnight is ineligible.
    boundary = datetime.fromisoformat("2026-05-08T00:00:00+09:00")
    as_of = (boundary - timedelta(days=1)).date()
    a = boundary - timedelta(microseconds=1)
    p = a - timedelta(hours=8) if same_day_previous else a - timedelta(days=1)
    b = boundary + timedelta(minutes=5)
    cutoff = b + timedelta(seconds=7)
    prior = valuation(p, consensus_target=100)
    last = valuation(a, consensus_target=120)
    mono = [prior, last, valuation(boundary, consensus_target=180), valuation(b)]
    other = [
        valuation(x.fetched_at_utc + timedelta(microseconds=3), distributor="other") for x in mono
    ]
    only_later = [valuation(b, ticker="8888")]
    save_observations(path, [*mono, *other, *only_later])
    window = MonexGenerationWindow(as_of=as_of, received_through=cutoff)
    histories = read_observation_population(
        path, tickers=("1234", "8888"), cutoff=cutoff, monex_window=window
    )
    daily = analyze(histories["1234"], evaluated_at=cutoff)
    assert daily.method_version == MONEX_DAY_PAIR_METHOD_VERSION
    assert daily.cutoff == daily.evaluated_at == cutoff
    assert histories["8888"].model_valuations == ()
    assert daily.monex_fiscal_eps is None
    single = read(path, cutoff)
    by_source = {x.inputs.latest.distributor: x for x in daily.model_valuations}
    legacy = {x.inputs.latest.distributor: x for x in single.model_valuations}
    assert by_source["other"] == legacy["other"]
    assert "tradingview" not in daily.model_dump(mode="json")
    assert "tradingview" not in single.model_dump(mode="json")
    assert (by_source["monex"].inputs.latest, by_source["monex"].inputs.previous) == (last, prior)
    assert by_source["monex"].comparisons[0].delta == 20
    assert {
        r.fetched_at_utc
        for g in daily.origin_groups
        for r in g.references
        if r.distributor == "monex"
    } == {a}
    assert legacy["monex"].inputs.latest == mono[-1]
    assert legacy["monex"].inputs.previous == mono[-2]
    assert single.method_version == SINGLE_CUTOFF_METHOD_VERSION


@pytest.mark.parametrize("seal_first", [False, True])
def test_received_cutoff_is_inclusive_to_the_microsecond_and_keeps_nulls(tmp_path, seal_first):
    path = tmp_path / "market.sqlite"
    at = datetime.fromisoformat("2026-05-07T16:30:12.432101+09:00")
    before, after = at - timedelta(microseconds=1), at + timedelta(microseconds=1)
    seal, evaluation = (at, after) if seal_first else (after, at)
    rows = [valuation(before), valuation(at, consensus_target=None), valuation(after)]
    save_observations(path, rows)
    window = MonexGenerationWindow(as_of=at.date(), received_through=min(seal, evaluation))
    history = read_observation_population(
        path, tickers=("1234",), cutoff=evaluation, monex_window=window
    )["1234"]
    result = analyze(history, evaluated_at=evaluation)
    assert (
        result.model_valuations[0].inputs.latest,
        result.model_valuations[0].inputs.previous,
    ) == (rows[1], rows[0])
    assert result.model_valuations[0].comparisons[0].state == "missing"
    assert result.cutoff == result.evaluated_at == evaluation
    assert result.method_version == MONEX_DAY_PAIR_METHOD_VERSION


@pytest.mark.parametrize("bound", ["day", "clock"])
def test_unfiltered_history_cannot_be_relabeled_as_the_new_daily_method(tmp_path, bound):
    path = tmp_path / "market.sqlite"
    row = valuation()
    save_observations(path, [row])
    history = read_observations(path, row.ticker, RECEIVED)
    window = MonexGenerationWindow(
        as_of=row.snapshot_date - timedelta(days=int(bound == "day")),
        received_through=RECEIVED - timedelta(microseconds=int(bound == "clock")),
    )
    with pytest.raises(ValueError, match="outside the generation receipt window"):
        analyze(
            history.model_copy(update={"monex_generation_window": window}), evaluated_at=RECEIVED
        )
