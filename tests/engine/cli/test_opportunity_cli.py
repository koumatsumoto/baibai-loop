"""CLIごとの責務: 固定L2観測、明示価格の原稿、査読と公開用の読戻し。"""

import json
import sqlite3
from contextlib import closing
from datetime import UTC, date, datetime
from unittest.mock import Mock

import pytest
from tests.helpers.model_generation import (
    generation,
    publish_generation,
    publish_machine_generation,
)
from tests.helpers.price_native import project_price_records

from baibai_engine.cli.app import main
from baibai_engine.cli.investment_judgment import main as judgment_main
from baibai_engine.machine_analysis.generation.contracts import GeneratedModel, GenerationSubject
from baibai_engine.machine_analysis.observations.prices.adjusted_prices import read_price_bars
from baibai_engine.machine_analysis.screening import selection_store
from baibai_engine.machine_analysis.screening.discovery_contract import discovery_publication_id
from baibai_engine.storage.sqlite.source_cache import read as market_read
from baibai_engine.storage.sqlite.source_cache.lake_origin import (
    LakeStoreOrigin,
    write_lake_store_origin,
)


@pytest.mark.parametrize(
    ("market", "subject"),
    [("JP", "1234"), ("JP", "285A"), ("US", "us:alpaca:00000000-0000-4000-a000-000000000001")],
)
def test_selected_l2_observation_is_not_an_assessment_or_an_execution_quote(
    market, subject, tmp_path, capsys
):
    fixed = generation()
    observation = fixed.result("technical_analysis", "1234").model_copy(
        update={
            "subject": subject,
            "payload": {"price_basis": "price_adjusted_close", "rsi": None},
        }
    )
    fixed = fixed.model_copy(
        update={
            "market": market,
            "models": (observation,),
            "schema_version": 2,
            "subject_plan": {
                subject: GenerationSubject(scope="stock", model_ids=(observation.model_id,))
            },
        }
    )
    runs = tmp_path / "runs.sqlite"
    publish_generation(fixed, path=runs)
    args = [
        "opportunity",
        "evidence",
        "--runs-path",
        str(runs),
        "--generation-id",
        fixed.generation_id,
        "--subject",
        subject.lower() if market == "JP" else subject,
        "--market",
    ]
    assert main([*args, market]) == 0
    packet = json.loads(capsys.readouterr().out)
    assert packet["subject"] == subject
    assert packet["models"] == [observation.model_dump(mode="json")]
    assert main([*args, market, "--model", observation.model_id]) == 0
    saved = json.loads(capsys.readouterr().out)
    assert saved["market"] == market
    assert saved["as_of"] == fixed.as_of.isoformat()
    assert saved["observation"] == observation.model_dump(mode="json")
    assert "quote_price" not in saved
    assert "conclusion" not in saved
    assert main([*args, "US" if market == "JP" else "JP", "--model", observation.model_id]) == 1
    reason = (
        "generation not found"
        if market == "JP"
        else "ticker must be a 4-character ASCII alphanumeric string"
    )
    output = capsys.readouterr()
    assert output.out == ""
    assert reason in output.err


@pytest.mark.parametrize(
    ("market", "first", "second", "missing"),
    [
        ("JP", "1234", "285A", "3495"),
        (
            "US",
            "us:alpaca:00000000-0000-4000-a000-000000000001",
            "us:alpaca:00000000-0000-4000-a000-000000000002",
            "us:alpaca:00000000-0000-4000-a000-000000000003",
        ),
    ],
)
def test_multiple_subject_evidence_keeps_exact_observation_and_missing_state(
    market, first, second, missing, tmp_path, capsys
):
    fixed = generation()
    financial = fixed.result("company_financials", "1234")
    observations = (
        financial.model_copy(update={"subject": first}),
        financial.model_copy(
            update={
                "subject": second,
                "payload": {
                    "earnings_price": {"price_date": "2026-10-22"},
                    "expected_price_date": "2026-10-23",
                },
            }
        ),
    )
    fixed = fixed.model_copy(
        update={
            "market": market,
            "schema_version": 2,
            "subject_plan": {
                **{
                    subject: GenerationSubject(scope="stock", model_ids=("company_financials",))
                    for subject in (first, second, missing)
                },
                "market": GenerationSubject(scope="market", model_ids=("market_context",)),
            },
            "models": observations,
        }
    )
    runs = tmp_path / "runs.sqlite"
    publish_generation(fixed, path=runs)
    args = [
        "opportunity",
        "evidence",
        "--generation-id",
        fixed.generation_id,
        "--market",
        market,
        "--runs-path",
        str(runs),
    ]
    model = ["--model", "company_financials"]
    singles = {}
    for subject in (first, second):
        assert main([*args, *model, "--subject", subject]) == 0
        singles[subject] = json.loads(capsys.readouterr().out)
    subjects = ["--subject", second, "--subject", missing, "--subject", first]
    assert main([*args, *model, *subjects]) == 0
    batch = json.loads(capsys.readouterr().out)
    rows = batch.pop("observations")
    assert [row["subject"] for row in rows] == [second, missing, first]
    for row in (rows[0], rows[2]):
        subject = row.pop("subject")
        assert {**batch, **row} == singles[subject]
    assert rows[1] == {
        "subject": missing,
        "observation": None,
        "reason": "no_saved_observation",
    }
    if market == "JP":
        assert rows[0]["valuation_price_warning"]["observed_price_date"] == "2026-10-22"
    assert main([*args, "--subject", second, "--subject", first]) == 0
    full = json.loads(capsys.readouterr().out)
    assert [row["subject"] for row in full["subjects"]] == [second, first]
    assert {row["subject"] for row in full["models"]} == {first, second}
    assert main([*args, *subjects]) == 1
    unavailable = capsys.readouterr()
    assert not unavailable.out
    assert "no saved issuer observation" in unavailable.err
    if market == "JP":
        assert main([*args, *subjects, *model, "--edinet-cash-flow"]) == 0
        cash_rows = json.loads(capsys.readouterr().out)["observations"]
        assert cash_rows[1] == rows[1]
        assert all(
            row["edinet_cash_flow_unavailable"] == "no_eligible_retained_source_pair"
            for row in (cash_rows[0], cash_rows[2])
        )
    else:
        assert main([*args, *subjects, *model, "--edinet-cash-flow"]) == 1
        assert "only to Japanese company financials" in capsys.readouterr().err
    assert main([*args, *subjects, "--edinet-cash-flow"]) == 1
    assert (
        "multiple subjects cannot use optional EDINET source reads except"
        in capsys.readouterr().err
    )
    assert (
        main(
            [
                *args,
                *subjects,
                *model,
                "--edinet-source-field",
                "jppfs_cor:CashAndCashEquivalents",
                "InterimDuration",
            ]
        )
        == 1
    )
    assert (
        "multiple subjects cannot use optional EDINET source reads except"
        in capsys.readouterr().err
    )
    assert main([*args, *model, "--subject", second, "--subject", second.lower()]) == 1
    duplicate = capsys.readouterr()
    assert not duplicate.out
    assert "duplicate evidence subjects" in duplicate.err
    assert main([*args, *subjects, "--model", "company_finnacials"]) == 1
    typo = capsys.readouterr()
    assert not typo.out
    assert "no saved observation or planned stock model" in typo.err
    if market == "US":
        assert main([*args, *model, "--subject", first, "--subject", "market"]) == 1
        shared = capsys.readouterr()
        assert not shared.out
        assert "shared context instead of a stock" in shared.err

    # A planned stock model may be absent for all specified subjects; this isn't a typo.
    absent = "3496" if market == "JP" else "us:alpaca:00000000-0000-4000-a000-000000000004"
    assert main([*args, *model, "--subject", missing, "--subject", absent]) == 0
    absent_rows = json.loads(capsys.readouterr().out)["observations"]
    assert [row["subject"] for row in absent_rows] == [missing, absent]
    assert all(row["observation"] is None for row in absent_rows)


@pytest.mark.parametrize("kind", ["special", "extension", "both"])
def test_market_context_evidence_separates_stock_price_events_and_shared_observations(
    tmp_path, capsys, kind
):
    fixed = generation()
    stock = GeneratedModel(
        model_id="market_context",
        subject="1234",
        calculation_revision="v1",
        payload={
            "master": {"market_segment": "synthetic"},
            "price": {"avg_turnover_20d_oku": 0.05},
            "relative": {"relative_20d": -0.1},
            "price_path_relative": {"comparisons": []},
            "listed_successor_plan": {"conditions": ["shareholder_approval"]},
            "special_caution_designation": {
                "flag": "特別注意銘柄",
                "observed_on": "2026-01-05",
                "observed_at": "2026-01-05T10:00:00+00:00",
            },
            "listing_exit_designation": {
                "flag": "整理銘柄",
                "observed_on": "2026-01-05",
                "observed_at": "2026-01-05T10:00:00+00:00",
            },
        },
    )
    extension = [
        {
            "report": "2026年3月期 半期報告書",
            "extended_deadline": "2026-02-12",
            "observed_on": "2026-01-05",
            "observed_at": "2026-01-05T08:00:00+00:00",
        }
    ]
    payload = dict(stock.payload)
    if kind == "extension":
        del payload["special_caution_designation"]
    if kind != "special":
        payload["filing_deadline_extensions"] = extension
    stock = stock.model_copy(update={"payload": payload})
    reliability_fields = [
        key
        for key in ("special_caution_designation", "filing_deadline_extensions")
        if key in payload
    ]
    shared = fixed.result("market_context", "market")
    sector = shared.model_copy(update={"subject": "sector:related"})
    unrelated = shared.model_copy(update={"subject": "sector:unrelated"})
    plan = {
        **fixed.subject_plan,
        "1234": fixed.subject_plan["1234"].model_copy(
            update={"related_subjects": ("sector:related",)}
        ),
        "sector:related": GenerationSubject(scope="sector", model_ids=("market_context",)),
        "sector:unrelated": GenerationSubject(scope="sector", model_ids=("market_context",)),
    }
    fixed = fixed.model_copy(
        update={"subject_plan": plan, "models": (*fixed.models, stock, sector, unrelated)}
    )
    runs = tmp_path / "runs.sqlite"
    publish_generation(fixed, path=runs)
    original = runs.read_bytes()
    args = [
        "opportunity",
        "evidence",
        "--runs-path",
        str(runs),
        "--generation-id",
        fixed.generation_id,
        "--subject",
        "1234",
        "--market",
        "JP",
    ]
    assert main(args) == 0
    full = json.loads(capsys.readouterr().out)
    assert full["models"] == [
        row.model_dump(mode="json")
        for row in sorted(fixed.models, key=lambda row: (row.model_id, row.subject))
        if row.subject != unrelated.subject
    ]
    roles = full["market_context_evidence_roles"]
    assert roles["issuer_price_observation"] == {
        "subject": "1234",
        "model_id": "market_context",
        "payload_fields": ["price", "relative", "price_path_relative"],
        "perspective": "technical_analysis",
    }
    assert roles["issuer_event_observation"]["payload_fields"] == [
        "listing_exit_designation",
        "listed_successor_plan",
    ]
    assert roles["issuer_financial_reliability_observation"]["payload_fields"] == reliability_fields
    assert roles["shared_context_read"] == "stock_and_shared"
    assert roles["shared_observations"] == [
        {"subject": "market", "scope": "market", "model_id": "market_context"},
        {"subject": "sector:related", "scope": "sector", "model_id": "market_context"},
    ]
    assert main([*args, "--model", "market_context"]) == 0
    single = json.loads(capsys.readouterr().out)
    assert single["observation"] == stock.model_dump(mode="json")
    assert single["market_context_evidence_roles"] == {
        **roles,
        "shared_context_read": "stock_only",
        "shared_observations": [],
    }
    assert "issuer_financial_reliability_observation" not in full
    assert main([*args, "--model", "company_financials"]) == 0
    financial = json.loads(capsys.readouterr().out)
    assert financial["observation"] == fixed.result("company_financials", "1234").model_dump(
        mode="json"
    )
    assert financial["issuer_financial_reliability_observation"] == {
        **roles["issuer_financial_reliability_observation"],
        "observation": payload[reliability_fields[0]]
        if len(reliability_fields) == 1
        else {key: payload[key] for key in reliability_fields},
    }
    # The selected full detail carries the same financial interpretation,
    # with the original market observation only in its own model.
    assert (
        judgment_main(
            [
                "selection-context",
                "--market",
                "JP",
                "--scope",
                "specified_stocks",
                "--request",
                "財務開示の根拠を確認",
                "--ticker",
                stock.subject,
                "--generation-id",
                fixed.generation_id,
                "--runs-path",
                str(runs),
                "--db",
                str(tmp_path / "app.sqlite"),
            ],
            now=fixed.evaluation_time,
        )
        == 0
    )
    selected = json.loads(capsys.readouterr().out)["model_inputs"]["securities"][stock.subject]
    assert (
        selected["issuer_financial_reliability_observation"]
        == roles["issuer_financial_reliability_observation"]
    )
    for field in reliability_fields:
        assert selected["models"]["market_context"][field] == stock.payload[field]
    assert not (tmp_path / "app.sqlite").exists()
    assert runs.read_bytes() == original


def test_retained_jp_close_is_exact_unadjusted_and_never_carries_forward(
    tmp_path, capsys, monkeypatch
):
    market = tmp_path / "fixed-market.sqlite"
    # JPX Dec 16 public ordinary close ¥3,540 (p. 103); the other rows/actions are synthetic.
    project_price_records(
        market,
        [
            {
                "Code": ticker + "0",
                "Date": session,
                **dict.fromkeys(("O", "H", "L", "C"), close),
                "Vo": 1_000,
                "Va": 1_000 * close,
                "AdjFactor": factor,
                "ExRT": action,
            }
            for ticker, session, close, factor, action in [
                ("7131", "2026-12-16", 3540, 1, None),
                ("7131", "2026-12-17", 1775, 0.5, "1"),
                ("285A", "2026-12-16", 99.6, 1, None),
                ("285A", "2026-12-18", 99.9, 1, None),
            ]
        ],
    )
    adjusted = read_price_bars(
        market, start=date(2026, 12, 16), end=date(2026, 12, 17), tickers=("7131",)
    )
    assert adjusted["7131"][0].price == 1770

    args = ["opportunity", "retained-jp-close", "--market-path", str(market)]
    request = ["--ticker", "7131", "--session", "20261216"]
    assert main([*args, *request]) == 1
    missing_origin = capsys.readouterr()
    assert not missing_origin.out
    assert "market_origin_not_recorded" in missing_origin.err

    origin = LakeStoreOrigin("fixture-jp-20261218", "a" * 64)
    with closing(sqlite3.connect(market)) as connection, connection:
        write_lake_store_origin(connection, origin)
        # An old or partial projected row does not establish the session's retained coverage.
        connection.execute(
            "INSERT INTO jquants_daily_bars(ticker,traded_at,close) VALUES ('7131','2026-12-19',1700)"
        )
        connection.execute(
            "INSERT INTO jquants_daily_bars(ticker,traded_at,close,volume) "
            "VALUES ('9948','2026-12-18',100,0)"
        )
        # A partial retained copy can retain the exact positive coverage receipt without rows.
        connection.executemany(
            "INSERT INTO source_coverage(source,coverage_key,coverage_start,coverage_end,"
            "fetched_at_utc,record_count,status) VALUES (?,?,?,?,?,?,?)",
            [
                (
                    "jquants_daily_bars",
                    "native:gap",
                    "2026-12-21",
                    "2026-12-21",
                    "2026-12-21T08:00:00+00:00",
                    4474,
                    "ok",
                ),
                (
                    "jquants_daily_bars",
                    "native:empty",
                    "2026-12-20",
                    "2026-12-20",
                    "2026-12-20T08:00:00+00:00",
                    0,
                    "ok",
                ),
            ],
        )
    before = market.read_bytes()
    trace = []
    connect = market_read.connect_read_only

    def traced(path):
        connection = connect(path)
        assert connection.execute("PRAGMA query_only").fetchone()[0] == 1
        connection.set_trace_callback(trace.append)
        return connection

    monkeypatch.setattr(market_read, "connect_read_only", traced)
    assert main([*args, *request]) == 0
    output = capsys.readouterr()
    assert not output.err
    assert json.loads(output.out) == {
        "market": "JP",
        "ticker": "7131",
        "session": "2026-12-16",
        "close_yen": 3540.0,
        "open_yen": 3540.0,
        "session_low_yen": 3540.0,
        "session_high_yen": 3540.0,
        "volume": 1000.0,
        "turnover_value_yen": 3540000.0,
        "price_basis": "unadjusted_daily_close",
        "source": "jquants.daily_bars",
        "release_id": origin.release_id,
        "release_manifest_sha256": origin.release_manifest_sha256,
    }
    origin_read = next(
        i for i, statement in enumerate(trace) if "FROM lake_store_origin" in statement
    )
    quote_read = next(
        i for i, statement in enumerate(trace) if "FROM jquants_daily_bars b" in statement
    )
    assert trace.index("BEGIN") < origin_read < quote_read
    assert sum("FROM jquants_daily_bars b" in statement for statement in trace) == 1
    assert main([*args, "--ticker", "285a", "--session", "2026-12-16"]) == 0
    fractional = json.loads(capsys.readouterr().out)
    assert (fractional["ticker"], fractional["close_yen"]) == ("285A", 99.6)

    for ticker, session, reason in (
        ("7131", "2026-12-18", "retained_jp_close_not_found"),
        ("9948", "2026-12-18", "retained_jp_close_not_found"),
        ("7131", "2026-12-19", "retained_jp_price_coverage_unavailable"),
        ("7131", "2026-12-20", "retained_jp_close_not_found"),
        ("7131", "2026-12-21", "retained_jp_price_rows_unavailable"),
    ):
        assert main([*args, "--ticker", ticker, "--session", session]) == 1
        rejected = capsys.readouterr()
        assert not rejected.out
        assert reason in rejected.err
    assert market.read_bytes() == before


def test_retained_jp_close_reads_real_session_range_witnesses(tmp_path, capsys):
    market = tmp_path / "fixed-market.sqlite"
    # Fixed 2026-12-25 J-Quants witness: body cb381a73..., attempt 11668a27...
    # The compact proofs omit the first two opening prices; do not invent them.
    # The reported same-day yen turnover is retained in the matching L2 evidence.
    examples = [
        ("1381", None, 3245, 3180, 3215, 4300, 13837000),
        ("4495", None, 1855, 1800, 1842, 34800, 63094800),
        ("7079", 2600, 2609, 2541, 2598, 3400, 8733300),
    ]
    project_price_records(
        market,
        [
            {
                "Code": ticker + "0",
                "Date": "2026-12-25",
                "AdjFactor": 1,
                **dict(zip(("O", "H", "L", "C", "Vo", "Va"), values, strict=True)),
            }
            for ticker, *values in examples
        ],
    )
    with closing(sqlite3.connect(market)) as connection, connection:
        write_lake_store_origin(connection, LakeStoreOrigin("fixture-20261225", "b" * 64))
    before = market.read_bytes()
    for ticker, opening, high, low, close, volume, turnover in examples:
        assert (
            main(
                [
                    "opportunity",
                    "retained-jp-close",
                    "--market-path",
                    str(market),
                    "--ticker",
                    ticker,
                    "--session",
                    "2026-12-25",
                ]
            )
            == 0
        )
        result = json.loads(capsys.readouterr().out)
        assert (result["ticker"], result["session"], result["price_basis"]) == (
            ticker,
            "2026-12-25",
            "unadjusted_daily_close",
        )
        assert (
            result["open_yen"],
            result["session_high_yen"],
            result["session_low_yen"],
            result["close_yen"],
            result["volume"],
            result["turnover_value_yen"],
        ) == (opening, high, low, close, volume, turnover)
    assert market.read_bytes() == before


@pytest.mark.parametrize(
    ("overrides", "expected_fields"),
    [
        ({"O": None}, (None, 95, 105, 100000)),
        ({"L": None}, (99, None, None, 100000)),
        ({"H": None}, (99, None, None, 100000)),
        ({"L": -10}, (99, None, None, 100000)),
        ({"O": 106}, (None, None, None, 100000)),
        ({"O": 94}, (None, None, None, 100000)),
        ({"Va": None}, (99, 95, 105, None)),
        ({"Vo": None}, (99, 95, 105, 100000)),
        ({"H": 99}, None),
        ({"L": 101}, None),
        ({"Vo": 0}, None),
        ({"Va": 0}, None),
        (dict.fromkeys(("O", "H", "L", "C", "Vo", "Va")), None),
    ],
)
def test_retained_jp_range_keeps_independent_close_and_rejects_contradictions(
    tmp_path, capsys, overrides, expected_fields
):
    market = tmp_path / "fixed-market.sqlite"
    project_price_records(
        market,
        [
            {
                "Code": "13010",
                "Date": "2026-12-25",
                "AdjFactor": 1,
                "O": 99,
                "H": 105,
                "L": 95,
                "C": 100,
                "Vo": 1000,
                "Va": 100000,
                **overrides,
            }
        ],
    )
    with closing(sqlite3.connect(market)) as connection, connection:
        write_lake_store_origin(connection, LakeStoreOrigin("fixture-20261225", "b" * 64))
    before = market.read_bytes()
    status = main(
        [
            "opportunity",
            "retained-jp-close",
            "--market-path",
            str(market),
            "--ticker",
            "1301",
            "--session",
            "2026-12-25",
        ]
    )
    output = capsys.readouterr()
    if expected_fields is None:
        assert status == 1
        assert not output.out
        assert "retained_jp_close_not_found" in output.err
    else:
        assert status == 0
        result = json.loads(output.out)
        assert result["close_yen"] == 100
        assert (
            result["open_yen"],
            result["session_low_yen"],
            result["session_high_yen"],
            result["turnover_value_yen"],
        ) == expected_fields
        assert result["volume"] == overrides.get("Vo", 1000)
    assert market.read_bytes() == before


def test_legacy_jp_evidence_keeps_market_observation_with_issuer_only(tmp_path, capsys):
    fixed = generation()
    runs = tmp_path / "runs.sqlite"
    publish_generation(fixed, path=runs)
    args = [
        "opportunity",
        "evidence",
        "--market",
        "JP",
        "--generation-id",
        fixed.generation_id,
        "--runs-path",
        str(runs),
        "--subject",
    ]
    assert main([*args, "1234"]) == 0
    assert json.loads(capsys.readouterr().out)["models"] == [
        model.model_dump(mode="json") for model in fixed.models
    ]
    for subject, model in (("market", "market_context"), ("12340", "technical_analysis")):
        for options in ([], ["--model", model]):
            assert main([*args, subject, *options]) == 1
            output = capsys.readouterr()
            assert output.out == ""
            assert "ticker must be a 4-character ASCII alphanumeric string" in output.err


@pytest.mark.parametrize("damage", ["truncated", "invalid_deflate"])
def test_damaged_generated_model_reports_an_invalid_source(tmp_path, capsys, monkeypatch, damage):
    runs = tmp_path / "runs.sqlite"
    now = datetime(2026, 10, 25, tzinfo=UTC)
    monkeypatch.setattr(selection_store, "datetime", Mock(wraps=datetime, now=lambda _: now))
    publish_machine_generation(
        runs, release_id="previous", release_sha256="a" * 64, as_of=date(2026, 10, 22), select=False
    )
    publish_machine_generation(runs, release_id="current", release_sha256="b" * 64)
    current = "models-current"
    research = [
        "selection-context",
        "--scope",
        "specified_stocks",
        "--request",
        "個社資料を調べる",
        "--ticker",
        "1234",
        "--runs-path",
        str(runs),
        "--db",
        str(tmp_path / "no-app.sqlite"),
        "--generation-id",
        current,
        "--screening-selection-id",
        discovery_publication_id(current),
        "--research-asof",
        "2026-10-23",
    ]
    assert judgment_main(research, now=now) == 0
    assert json.loads(capsys.readouterr().out)["generation_id"] == current
    with closing(sqlite3.connect(runs)) as connection, connection:
        key = (current, "company_financials", "1234")
        payload = connection.execute(
            "SELECT payload_gzip FROM generated_model "
            "WHERE generation_id=? AND model_id=? AND subject=?",
            key,
        ).fetchone()[0]
        if damage == "truncated":
            payload = payload[:-1]
        else:
            # The 10-byte gzip header is intact; DEFLATE block type 3 is reserved.
            payload = payload[:10] + bytes((payload[10] | 0b110,)) + payload[11:]
        connection.execute(
            "UPDATE generated_model SET payload_gzip=? "
            "WHERE generation_id=? AND model_id=? AND subject=?",
            (payload, *key),
        )

    before = runs.read_bytes()
    failure = "saved generated model payload is unreadable"
    evidence = [
        "opportunity",
        "evidence",
        "--runs-path",
        str(runs),
        "--market",
        "JP",
        "--subject",
        "1234",
    ]
    for extra in ([], ["--model", "company_financials"]):
        assert main([*evidence, "--generation-id", current, *extra]) == 1
        output = capsys.readouterr()
        assert output.out == ""
        assert output.err == f"error: {failure}\n"
    assert judgment_main(research, now=now) == 3
    assert json.loads(capsys.readouterr().out) == {"status": "invalid_source", "reason": failure}

    for generation_id, model_id in (
        (current, "technical_analysis"),
        ("models-previous", "company_financials"),
    ):
        assert main([*evidence, "--generation-id", generation_id, "--model", model_id]) == 0
        result = json.loads(capsys.readouterr().out)
        assert result["generation_id"] == generation_id
        expected = generation().result(model_id, "1234")
        assert result["observation"] == expected.model_dump(mode="json")
    assert runs.read_bytes() == before


@pytest.mark.parametrize(
    ("market", "ticker", "currency"), [("JP", "1234", "JPY"), ("US", "EX.A", "USD")]
)
def test_author_can_keep_an_older_dated_quote_without_turning_it_into_todays_close(
    market, ticker, currency, tmp_path, capsys
):
    assessment = tmp_path / "assessment.json"
    draft = {
        "market": market,
        "ticker": ticker,
        "share_class": "class-a",
        "currency": currency,
        "as_of": "2026-12-09",
        "quote_date": "2026-12-08",
        "quote_price": "100.00",
        "horizon_end": "2027-12-09",
        "conclusion": "undetermined",
        "author": "researcher",
        "report_context": {
            "company_overview": "Provides ongoing maintenance for machinery.",
            "finance_and_growth": "Parts sales offset a decline in maintenance receipts.",
        },
        "rationale": "A newer traded close is not established.",
        "countercase": "Margin recovery.",
        "revisit_when": "Next verified trade.",
        "evidence": [{"label": "Synthetic Dec 8 unadjusted close for this share class"}],
    }
    assessment.write_text(json.dumps(draft))
    assert main(["opportunity", "draft", "--assessment", str(assessment)]) == 0
    validated = json.loads(capsys.readouterr().out)
    assert validated["quote_date"] == "2026-12-08"
    assert validated["quote_price"] == "100"
    assert main(["opportunity", "digest", "--assessment", str(assessment)]) == 0
    digest = capsys.readouterr().out.strip()
    review = tmp_path / "review.json"
    review.write_text(
        json.dumps(
            {
                "assessment_sha256": digest,
                "reviewer": "independent",
                "reviewed_at": "2026-12-09T10:00:00Z",
            }
        )
    )
    db = tmp_path / "opportunity.sqlite"
    save = [
        "opportunity",
        "save",
        "--assessment",
        str(assessment),
        "--review",
        str(review),
        "--db",
        str(db),
    ]
    assert main(save) == 0
    assert capsys.readouterr().out.strip() == digest
    # A corrected quote cannot use the old review, even if the original field was left in.
    for edited in (
        json.dumps({**draft, "quote_price": "101"}),
        '{"quote_price":"101",' + json.dumps(draft)[1:],
    ):
        assessment.write_text(edited)
        assert main(save) == 1
        assert capsys.readouterr().out == ""
    assert main(["opportunity", "list", "--db", str(db), "--market", market]) == 0
    [current] = json.loads(capsys.readouterr().out)
    assert (current["ticker"], current["quote_date"], current["quote_price"]) == (
        ticker,
        "2026-12-08",
        "100",
    )
    assert current["assessment_id"] == digest
    assert current["conclusion"] == "undetermined"
    assert "author" not in current
    assert "reviewer" not in current
