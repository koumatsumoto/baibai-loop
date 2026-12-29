"""未知の銘柄を価格対権利の問いから実際の根拠へ。発見は割安・発注の認定ではない。"""

import gzip
import json
from datetime import UTC, datetime, timedelta
from unittest.mock import Mock

import pytest
from tests.helpers.archived_technical_financial import seed_archived_context
from tests.helpers.listed_successor_plan import listed_successor_plan
from tests.helpers.model_generation import (
    fixture_plan,
    generation,
    publish_generation,
    seed_retired_header,
)

from baibai_engine.cli.investment_judgment import main
from baibai_engine.investment_judgment.workflow.discovery import PriceCoordinateMinimum, _explore
from baibai_engine.machine_analysis.screening import selection_store
from baibai_engine.machine_analysis.screening.contracts import ScreeningSelection
from baibai_engine.machine_analysis.screening.discovery_contract import (
    DiscoveryPolicy,
    DiscoverySelection,
    discovery_publication_id,
)
from baibai_engine.machine_analysis.screening.selection_store import ScreeningSelectionStore


def observation(ticker, **fields):
    return {
        "ticker": ticker,
        "name": None,
        "sector": None,
        "models_recorded": True,
        "screening_lane": "no_current_hypothesis",
        "financial_state": "not_selected",
        "technical_state": "not_matched",
        "matched_paths": {"growth": [], "financial": []},
        "missing": [],
        "coordinates": [],
        "price": None,
        "price_date": None,
        "expected_price_date": None,
        "basis": None,
        "price_ready": False,
        "book_equity": None,
        "capital_action": None,
        **fields,
    }


def test_observed_zero_missing_price_and_non_neutral_coverage_remain_separate():
    rights = observation(
        "1001", capital_action={"observations": 1, "share_basis_adjustments": None}
    )
    no_event = observation(
        "1002", capital_action={"observations": 0, "share_basis_adjustments": None}
    )
    negative = observation("1003", book_equity={"amount_yen": -9}, price=23, price_ready=False)
    zero = observation("1004", book_equity={"amount_yen": 0})
    absent = observation("1005", models_recorded=False)
    known = observation(
        "1006",
        screening_lane="alternative_financial_research",
        price=24,
        price_ready=True,
        matched_paths={
            "growth": ["profit_growth"],
            "financial": ["business_expansion", "operating_recovery"],
        },
        coordinates=[{"price_group": "reported", "price_value": 0.01, "business_value": -0.1}],
    )
    rows = [known, zero, negative, no_event, rights, absent]
    universe = [r["ticker"] for r in rows]
    menu = _explore(rows, universe, question=None, page=0)
    counts = {q["key"]: q["company_count"] for q in menu["questions"]}
    assert counts == {
        "earning_power": 1,
        "reported_cash_generation": 0,
        "operating_recovery": 1,
        "reinvestment": 1,
        "reported_assets": 2,
        "capital_change": 1,
        "conditional_event": 0,
        "input_gap": 5,
        "technical_only": 0,
        "outside_display": 5,
        "no_coordinate": 5,
        "universe": 6,
    }
    assert menu["coverage"]["without_stock_models"] == 1
    assert "rows" not in menu
    assert _explore(rows, universe, question="reported_assets", page=0)["rows"][1]["observations"][
        "book_equity"
    ] == {"amount_yen": 0}
    assert (
        _explore(rows, universe, question="capital_change", page=0)["rows"][0]["observations"]
        == rights
    )
    result = _explore(rows, universe, question="no_coordinate", page=0)["rows"]
    assert [(r["ticker"], r["observations"]["models_recorded"]) for r in result][-2:] == [
        ("1004", True),
        ("1005", False),
    ]


def test_input_gap_distinguishes_missing_technical_inputs_from_an_observed_negative():
    # A short history can leave the technical routes unresolved despite a current traded close.
    financial = {"growth": ["profit_growth"], "financial": []}
    rows = [
        observation(
            ticker,
            technical_state=technical,
            price=price,
            price_ready=price is not None,
            financial_state="research_candidate",
            screening_lane="growth_research",
            matched_paths=financial,
        )
        for ticker, technical, price in [
            ("1001", "unavailable", 24),
            ("1002", "not_matched", 24),
            ("1003", "unavailable", None),
        ]
    ]
    universe = [row["ticker"] for row in rows]

    def members(question):
        result = _explore(rows, universe, question=question, page=0)
        return [entry["ticker"] for entry in result["rows"]]

    assert members("input_gap") == ["1001", "1003"]
    assert members("universe") == members("earning_power") == universe


def test_technical_only_crosses_saved_lanes_without_reclassifying_financial_evidence():
    rows = [
        observation(
            str(2000 + i),
            technical_state="matched",
            screening_lane="input_review" if i % 2 else "no_current_hypothesis",
            financial_state="input_unresolved" if i % 2 else "not_selected",
            price=24,
            price_ready=True,
        )
        for i in range(25)
    ]
    technical_only = [row["ticker"] for row in rows]
    rows.extend(
        [
            observation(
                "3001",
                technical_state="matched",
                matched_paths={"growth": ["profit_growth"], "financial": []},
            ),
            observation(
                "3002",
                technical_state="matched",
                matched_paths={"growth": [], "financial": ["operating_recovery"]},
            ),
            observation("3003", technical_state="unavailable"),
            observation("3004", technical_state="not_matched"),
        ]
    )
    universe = [row["ticker"] for row in rows]
    menu = _explore(rows, universe, question=None, page=0)
    technical = next(q for q in menu["questions"] if q["key"] == "technical_only")
    assert technical["company_count"] == 25
    reversed_rows = tuple(reversed(rows))
    pages = [_explore(reversed_rows, universe, question="technical_only", page=n) for n in (0, 1)]
    assert pages[0]["next_args"] == [
        "--discovery-question",
        "technical_only",
        "--screening-page",
        "1",
    ]
    assert pages[1]["next_args"] is None
    assert [r["ticker"] for page in pages for r in page["rows"]] == technical_only
    assert [r["observations"] for page in pages for r in page["rows"]] == rows[:25]


def test_existing_capital_and_new_investment_answer_different_questions():
    book = {
        "path_id": "capital_productivity",
        "variant": "reported_profit_latest_book",
        "price_group": "sector:book_price",
        "price_value": 1.25,
        "business_value": 0.08,
    }
    expansion = {
        "path_id": "business_expansion",
        "variant": "quarter",
        "price_group": "sector:annual_ttm_sales_price",
        "price_value": 2.0,
        "business_value": 0.03,
    }
    rows = [
        observation(
            ticker,
            matched_paths={"growth": [], "financial": [c["path_id"] for c in coordinates]},
            coordinates=coordinates,
        )
        for ticker, coordinates in [("1001", [book]), ("1002", [book, expansion])]
    ]
    universe = [r["ticker"] for r in rows]
    earnings = _explore(rows, universe, question="earning_power", page=0)
    assert [r["observations"] for r in earnings["rows"]] == rows
    investing = _explore(rows, universe, question="reinvestment", page=0)
    assert [r["ticker"] for r in investing["rows"]] == ["1002"]
    exact = PriceCoordinateMinimum("earning_power", "annual_ttm", "reported", 0.05)
    narrowed = _explore(rows, universe, question="earning_power", page=0, minimum=exact)
    assert narrowed["coordinate_comparison"]["not_comparable"] == 2
    assert narrowed["rows"] == []


def test_reported_cash_question_is_independent_and_scope_comparisons_do_not_mix():
    def cash(scope, value):
        return {
            "path_id": "reported_cash_generation",
            "variant": f"reported_annual_{scope}",
            "price_group": f"market:reported_annual_fcf:{scope}",
            "business_group": f"サービス業:reported_annual_fcf_margin:{scope}",
            "price_value": value,
            "business_value": 0.1,
        }

    rows = [
        observation(
            "1001",
            matched_paths={"growth": [], "financial": ["reported_cash_generation"]},
            coordinates=[cash("consolidated", 0.09)],
            technical_state="matched",
        ),
        observation(
            "1002",
            matched_paths={"growth": [], "financial": ["reported_cash_generation"]},
            coordinates=[cash("non_consolidated", 0.15)],
        ),
        observation("1003", matched_paths={"growth": ["profit_growth"], "financial": []}),
        observation(
            "1004",
            matched_paths={"growth": [], "financial": ["reported_cash_generation"]},
            coordinates=[cash("consolidated", 0.12)],
            nonpublic_event={},
        ),
    ]
    universe = [r["ticker"] for r in rows]
    cash_only = _explore(rows, universe, question="reported_cash_generation", page=0)
    assert [r["ticker"] for r in cash_only["rows"]] == ["1001", "1002"]
    assert [
        r["ticker"] for r in _explore(rows, universe, question="earning_power", page=0)["rows"]
    ] == ["1003"]
    assert not _explore(rows, universe, question="technical_only", page=0)["rows"]
    minimum = PriceCoordinateMinimum(
        "reported_cash_generation",
        "reported_annual_consolidated",
        "market:reported_annual_fcf:consolidated",
        0.08,
    )
    compared = _explore(
        rows, universe, question="reported_cash_generation", page=0, minimum=minimum
    )
    assert [r["ticker"] for r in compared["rows"]] == ["1001"]
    assert compared["coordinate_comparison"]["not_comparable"] == 1


def test_question_pages_reach_every_match_without_promotion_or_replacement():
    rows = [observation(str(2000 + i)) for i in range(32)]
    universe = [r["ticker"] for r in rows]
    pages = [
        _explore(tuple(reversed(rows)), universe, question="universe", page=n) for n in range(3)
    ]
    assert [p["total"] for p in pages] == [32] * 3
    assert pages[0]["next_args"] == ["--discovery-question", "universe", "--screening-page", "1"]
    assert pages[1]["next_args"] is None
    assert [r["ticker"] for p in pages for r in p["rows"]] == universe


def test_jp_continuation_cannot_switch_to_a_new_selection(tmp_path, monkeypatch, capsys):
    runs = tmp_path / "runs"
    base = ["selection-context", "--scope", "discover_new", "--request", "営業回復を調べる"]
    base += ["--runs-path", str(runs)]
    question = ["--discovery-question", "operating_recovery"]
    seed = generation()
    first_clock = seed.evaluation_time
    second_clock = first_clock + timedelta(minutes=1)
    clock = Mock(wraps=datetime)
    monkeypatch.setattr(selection_store, "datetime", clock)
    universe = tuple(str(i) for i in range(1001, 1027))

    def publish(key, at, omitted=None):
        fixed = seed.model_copy(
            update={
                "generation_id": key,
                "evaluation_time": at,
                "subject_plan": fixture_plan(stocks=universe),
                "models": (),
            }
        )
        publish_generation(fixed, path=runs)
        matched = dict(
            screening_lane="growth_research",
            financial_state="research_candidate",
            matched_paths={"financial": [], "growth": ["operating_recovery"]},
        )
        rows = tuple(observation(t, **(matched if t != omitted else {})) for t in universe)
        clock.now.return_value = at
        identity = discovery_publication_id(key)
        assert ScreeningSelectionStore(runs).publish(
            identity,
            ScreeningSelection(key, universe, DiscoverySelection(DiscoveryPolicy(), rows, {})),
        )
        return identity

    def cli(args, *, now, status=0):
        assert main(args, now=now) == status
        return json.loads(capsys.readouterr().out)

    def codes(value):
        return tuple(row["ticker"] for row in value["discovery"]["rows"])

    previous = publish("page-first", first_clock)
    first = cli([*base, *question], now=first_clock)
    assert first["screening_selection_id"] == previous
    assert codes(first) == universe[:24]
    assert first["discovery"]["total"] == 26

    current = publish("page-next", second_clock, omitted=universe[0])
    next_args = first["discovery"]["next_args"]
    result = cli([*base, *next_args], now=second_clock, status=3)
    assert result == {
        "status": "invalid_source",
        "reason": "pin --screening-selection-id for a later page",
    }

    continued = cli([*first["repeat_command_args"][1:], *next_args], now=second_clock)
    assert continued["screening_selection_id"] == previous
    assert codes(continued) == universe[24:]
    output = tmp_path / "export.json"
    pinned_args = [*first["repeat_command_args"][1:], *question]
    exported = cli([*pinned_args, "--all-screening-rows", "--out", str(output)], now=second_clock)
    assert exported == {
        "status": "ready",
        "generation_id": first["generation_id"],
        "screening_selection_id": previous,
        "exported_rows": 26,
        "output_file": str(output),
    }
    full = json.loads(output.read_text())
    assert full["discovery"]["rows"] == first["discovery"]["rows"] + continued["discovery"]["rows"]
    assert full["discovery"]["next_args"] is None
    assert full["input_known_at"] == first["input_known_at"]
    assert full["research_as_of"] == first["research_as_of"]
    assert (
        cli([*pinned_args, "--all-screening-rows"], now=second_clock, status=3)["status"]
        == "invalid_source"
    )
    for extra in (["--screening-page", "1"], ["--compare-ticker", "1001"]):
        invalid = tmp_path / "invalid.json"
        assert (
            cli(
                [*pinned_args, *extra, "--all-screening-rows", "--out", str(invalid)],
                now=second_clock,
                status=3,
            )["status"]
            == "invalid_source"
        )
        assert not invalid.exists()
    restarted = cli([*base, *question], now=second_clock)
    assert restarted["screening_selection_id"] == current
    assert codes(restarted) == universe[1:25]
    assert restarted["discovery"]["total"] == 25


def test_cli_question_to_one_fixed_company_and_finite_comparison(tmp_path, monkeypatch, capsys):
    import baibai_engine.machine_analysis.generation.query as generation_query
    import baibai_engine.machine_analysis.screening.selection_query as screening_query

    runs = tmp_path / "runs"
    gen, source, _ = seed_archived_context(runs)
    rows = tuple(
        observation(
            ticker,
            book_equity={"amount_yen": 0} if ticker == "2345" else None,
            technical_state="matched" if ticker == "2345" else "not_matched",
            capital_action=(
                {"observations": 0, "share_basis_adjustments": 0} if ticker == "2345" else None
            ),
        )
        for ticker in source.universe_tickers
    )
    identity = discovery_publication_id(gen.generation_id)
    current = ScreeningSelection(
        gen.generation_id, source.universe_tickers, DiscoverySelection(DiscoveryPolicy(), rows, {})
    )
    ScreeningSelectionStore(runs).publish(identity, current)
    now = datetime.now(UTC) + timedelta(seconds=1)
    before = runs.read_bytes()

    def cli(args, *, expected=0):
        assert main(args, now=now) == expected
        return json.loads(capsys.readouterr().out)

    def wide(*_args, **_kwargs):
        pytest.fail("ordinary discovery must not open the old all-company publication")

    monkeypatch.setattr(screening_query, "read_publication", wide)
    real = generation_query.read_research_model_inputs_from_connection
    captured = []

    def limited(connection, generation_id, *, targets: tuple, market="JP"):
        assert market == "JP"
        assert generation_id == gen.generation_id
        assert connection.in_transaction
        assert connection.execute("PRAGMA database_list").fetchone()[2] == str(runs)
        captured.append(targets)
        return real(connection, generation_id, targets=targets, market=market)

    monkeypatch.setattr(generation_query, "read_research_model_inputs_from_connection", limited)
    base = [
        "selection-context",
        "--scope",
        "discover_new",
        "--request",
        "普通株資産を調べる",
        "--runs-path",
        str(runs),
        "--db",
        str(tmp_path / "not_an_app"),
    ]
    first = cli(base)
    output = tmp_path / "discovery-context.json"
    for _ in range(2):
        assert cli([*base, "--out", str(output)]) == first
        assert json.loads(output.read_text()) == first
    assert first["screening_selection_id"] == identity
    assert "candidate_tickers" not in first
    assert "model_inputs" not in first
    fixed = first["repeat_command_args"][1:]
    listed = cli(
        [
            *fixed,
            *next(
                q["append_args"]
                for q in first["discovery"]["questions"]
                if q["key"] == "reported_assets"
            ),
        ]
    )
    assert listed["discovery"]["total"] == 1
    technical = cli([*fixed, "--discovery-question", "technical_only"])
    assert technical["screening_selection_id"] == identity
    assert [r["ticker"] for r in technical["discovery"]["rows"]] == ["2345"]
    assert not captured
    (row,) = listed["discovery"]["rows"]
    assert row["observations"]["book_equity"] == {"amount_yen": 0}
    evidence = cli([*fixed, *row["detail_args"], "--compare-ticker", "4567"])
    assert captured == [("2345", "4567")]
    assert [r["ticker"] for r in evidence["discovery"]["rows"]] == ["2345", "4567"]
    assert [r["capital_action"] for r in evidence["discovery"]["rows"]] == [
        {"observations": 0, "share_basis_adjustments": 0},
        None,
    ]
    capital_scope = first["discovery"]["coverage"]["capital_event_scope"]
    assert "0件を未発生とせず" in capital_scope
    assert evidence["discovery"]["basis"].count(capital_scope) == 1
    assert listed["discovery"]["coverage"]["capital_event_scope"] == capital_scope
    assert set(evidence["model_inputs"]["securities"]) == {"2345", "4567"}
    assert evidence["input_known_at"] == listed["input_known_at"] == first["input_known_at"]
    assert evidence["screening_selection_id"] == listed["screening_selection_id"] == identity
    assert cli(evidence["repeat_command_args"][1:]) == evidence
    priced = cli(
        [
            *fixed,
            "--discovery-question",
            "reported_assets",
            "--price-coordinate-min",
            "earning_power",
            "annual_ttm",
            "reported",
            "0.05",
        ]
    )
    assert priced["discovery"]["total"] == 0
    assert priced["discovery"]["coordinate_comparison"]["not_comparable"] == 1
    assert not (tmp_path / "not_an_app").exists()
    assert runs.read_bytes() == before
    absent = cli([*fixed, "--compare-ticker", "9999"])
    assert absent["discovery"]["outside_universe"] == ["9999"]
    assert capital_scope not in absent["discovery"]["basis"]
    assert not absent["model_inputs"]["securities"]["9999"]["models"]
    gaps = cli([*fixed, "--discovery-question", "input_gap"])
    assert gaps["discovery"]["total"] == len(rows)
    assert gaps["screening_selection_id"] == identity
    assert "candidate_tickers" not in gaps
    specified = cli([*fixed, "--scope", "specified_stocks", "--ticker", "4567"])
    assert list(specified["model_inputs"]["securities"]) == ["4567"]
    assert "held_tickers" not in specified
    compared = cli(
        [*fixed, "--scope", "specified_stocks", "--ticker", "4567", "--compare-ticker", "2345"]
    )
    assert cli(compared["repeat_command_args"][1:]) == compared
    generation_only = [*base, "--generation-id", gen.generation_id]
    tickers = ("1234", "2345", "3456", "4567")
    requested = [arg for ticker in tickers for arg in ("--ticker", ticker)]
    named = cli([*generation_only, "--scope", "specified_stocks", *requested])
    assert named["screening_selection_id"] is None
    assert named["candidate_tickers"] == []
    assert set(named["model_inputs"]["securities"]) == set(tickers)
    direct_review = cli([*generation_only, "--scope", "review_positions"])
    assert direct_review["screening_selection_id"] is None
    assert direct_review["holding_scope"] == "no_ledger_record"
    holdings = cli([*fixed, "--scope", "review_positions"])
    assert holdings["holding_scope"] == "no_ledger_record"
    assert holdings["held_tickers"] is None
    monkeypatch.setattr(
        "baibai_engine.investment_judgment.workflow.selection_query._ledger_positions",
        lambda *_args: tickers,
    )
    held = cli([*fixed, "--scope", "review_positions"])
    assert held["held_tickers"] == list(tickers)
    assert set(held["model_inputs"]["securities"]) == set(tickers)
    for view in (named, first, listed, evidence, specified, direct_review, holdings, held):
        assert "capacity" not in view
    # 旧世代で元本文を勝手に開かず、索引なしを候補0件としない。
    legacy = cli([*base, "--screening-selection-id", "technical-policy"], expected=3)
    assert legacy["missing_inputs"] == [{"code": "current_discovery_index_required"}]
    assert "candidate_tickers" not in legacy
    assert all("--compare-ticker" not in q["append_args"] for q in first["discovery"]["questions"])


def test_explicit_comparison_does_not_mix_groups_or_fill_a_missing_value():
    minimum = PriceCoordinateMinimum("earning_power", "annual_ttm", "reported", 0.05)
    coordinate = {
        "path_id": "earning_power",
        "variant": "annual_ttm",
        "price_group": "reported",
        "price_value": 0.05,
    }
    rows = [
        observation(str(3000 + i), coordinates=cs)
        for i, cs in enumerate(
            (
                [coordinate],
                [{**coordinate, "price_value": 0.04}],
                [{**coordinate, "variant": "full_fy"}],
                [{**coordinate, "price_group": "forecast"}],
                [],
                [{**coordinate, "price_value": None}],
                [coordinate, coordinate],
            )
        )
    ]
    data = _explore(
        rows, [row["ticker"] for row in rows], question="universe", page=0, minimum=minimum
    )
    assert data["coordinate_comparison"]["within_question"] == 7
    assert (
        data["coordinate_comparison"]["at_or_above"] == data["coordinate_comparison"]["below"] == 1
    )
    assert data["coordinate_comparison"]["not_comparable"] == 5
    assert [r["ticker"] for r in data["rows"]] == ["3000"]
    many = [
        observation(str(4000 + i), coordinates=[{**coordinate, "price_value": 0.06}])
        for i in range(28)
    ]
    assert _explore(
        many, [r["ticker"] for r in many], question="universe", page=0, minimum=minimum
    )["next_args"] == [
        "--discovery-question",
        "universe",
        *minimum.args(),
        "--screening-page",
        "1",
    ]
    with pytest.raises(ValueError, match="finite"):
        PriceCoordinateMinimum("earning_power", "annual_ttm", "reported", float("nan"))


@pytest.mark.parametrize("with_older_current", [False, True])
def test_cli_implicit_discovery_stops_at_newest_old_index(
    tmp_path, monkeypatch, capsys, with_older_current
):
    runs, app = tmp_path / "runs", tmp_path / "absent-app"
    generation, source, now = seed_archived_context(runs)
    store = ScreeningSelectionStore(runs)
    rows = tuple(observation(ticker) for ticker in source.universe_tickers)
    with monkeypatch.context() as patch:
        clock = Mock(wraps=datetime)
        patch.setattr(selection_store, "datetime", clock)
        if with_older_current:
            clock.now.return_value = now + timedelta(seconds=1)
            store.publish(
                discovery_publication_id(generation.generation_id),
                ScreeningSelection(
                    generation.generation_id,
                    source.universe_tickers,
                    DiscoverySelection(DiscoveryPolicy(), rows, {}),
                ),
            )
        archived_id = f"selection-{generation.generation_id}-opportunity-discovery-v1"
        seed_retired_header(runs, generation.generation_id, archived_id, now + timedelta(seconds=2))
    now += timedelta(seconds=3)
    args = [
        "selection-context",
        "--request",
        "株を調べる",
        "--scope",
        "discover_new",
        "--runs-path",
        str(runs),
        "--db",
        str(app),
    ]
    before = runs.read_bytes()

    with monkeypatch.context() as patch:
        decompress = Mock(wraps=gzip.decompress)
        patch.setattr(gzip, "decompress", decompress)
        assert main(args, now=now) == 3
        result = json.loads(capsys.readouterr().out)
        assert result["status"] == "inputs_required"
        assert result["missing_inputs"] == [{"code": "current_discovery_index_required"}]
        assert result["screening_selection_id"] == archived_id
        assert "repeat_command_args" not in result
        assert "discovery" not in result
        decompress.assert_not_called()

        assert main([*args, "--screening-selection-id", archived_id], now=now) == 3
        pinned = json.loads(capsys.readouterr().out)
        assert pinned["status"] == "inputs_required"
        assert pinned["missing_inputs"] == [{"code": "current_discovery_index_required"}]
        assert "discovery" not in pinned
        decompress.assert_not_called()
    assert runs.read_bytes() == before
    assert not app.exists()


@pytest.mark.parametrize("kind", ["nonpublic_event", "listing_exit_designation"])
def test_cli_event_separates_normal_questions_and_keeps_universe(tmp_path, capsys, kind):
    runs = tmp_path / "runs"
    gen, source, _ = seed_archived_context(runs)
    event = {
        "flag": "監理銘柄（確認中）",
        "reason_kind": "nonpublic_related",
        "observed_on": "2026-01-05",
        "observed_at": "2026-01-05T10:00:00+00:00",
        "designated_on": "2025-12-30",
        "list_bundle_id": "list",
        "list_resource_name": "整理銘柄",
        "reason_bundle_id": "reason",
        "reason_resource_name": "reason:2345",
    }
    if kind == "listing_exit_designation":
        event = {
            "flag": "整理銘柄",
            "observed_on": "2026-01-05",
            "observed_at": "2026-01-05T10:00:00+00:00",
        }
    rows = tuple(
        observation(
            ticker,
            screening_lane="conditional_event_research" if ticker == "2345" else "growth_research",
            financial_state="research_candidate",
            matched_paths={"financial": [], "growth": ["profit_growth"]},
            price=1240,
            price_ready=True,
            **({kind: event} if ticker == "2345" else {}),
        )
        for ticker in source.universe_tickers
    )
    sid = discovery_publication_id(gen.generation_id)
    ScreeningSelectionStore(runs).publish(
        sid,
        ScreeningSelection(
            gen.generation_id,
            source.universe_tickers,
            DiscoverySelection(DiscoveryPolicy(), rows, {}),
        ),
    )
    args = [
        "selection-context",
        "--scope",
        "discover_new",
        "--request",
        "非公開化の別条件",
        "--runs-path",
        str(runs),
        "--screening-selection-id",
        sid,
    ]
    now = datetime.now(UTC) + timedelta(seconds=1)

    def cli(*extra):
        assert main([*args, *extra], now=now) == 0
        return json.loads(capsys.readouterr().out)["discovery"]

    events = cli("--discovery-question", "conditional_event")
    assert [r["ticker"] for r in events["rows"]] == ["2345"]
    assert events["rows"][0]["observations"][kind] == event
    usual = cli("--discovery-question", "earning_power")
    assert [r["ticker"] for r in usual["rows"]] == [
        t for t in source.universe_tickers if t != "2345"
    ]
    universe = cli("--discovery-question", "universe")
    assert [r["ticker"] for r in universe["rows"]] == list(source.universe_tickers)
    details = cli("--compare-ticker", "2345")
    assert details["rows"][0][kind] == event
    if kind == "nonpublic_event":
        assert "非該当を証明せず" in details["basis"]
    else:
        assert "整理銘柄" in details["basis"]
        assert "listing_exit_designation_scope" in events["coverage"]
        assert "nonpublic_event" not in details["rows"][0]


@pytest.mark.parametrize("with_exit", [False, True])
def test_cli_listed_successor_question_overlaps_ordinary_paths(tmp_path, capsys, with_exit):
    runs = tmp_path / "runs"
    gen, source, _ = seed_archived_context(runs)
    affected = {"1234", "2345"}
    assert affected <= set(source.universe_tickers)
    rows = tuple(
        observation(
            ticker,
            screening_lane="growth_research",
            financial_state="research_candidate",
            matched_paths={
                "financial": ["earning_power", "reported_cash_generation"],
                "growth": ["profit_growth"],
            },
            price=1240,
            price_ready=True,
            **(
                {"listed_successor_plan": listed_successor_plan(ticker)}
                if ticker in affected
                else {}
            ),
            **(
                {
                    "listing_exit_designation": {
                        "flag": "整理銘柄",
                        "observed_on": "2026-01-05",
                        "observed_at": "2026-01-05T10:00:00+00:00",
                    }
                }
                if with_exit and ticker == "1234"
                else {}
            ),
        )
        for ticker in source.universe_tickers
    )
    sid = discovery_publication_id(gen.generation_id)
    ScreeningSelectionStore(runs).publish(
        sid,
        ScreeningSelection(
            gen.generation_id,
            source.universe_tickers,
            DiscoverySelection(DiscoveryPolicy(), rows, {}),
        ),
    )
    args = [
        "selection-context",
        "--scope",
        "discover_new",
        "--request",
        "後継株比較",
        "--runs-path",
        str(runs),
        "--screening-selection-id",
        sid,
    ]
    now = datetime.now(UTC) + timedelta(seconds=1)

    def cli(*extra):
        assert main([*args, *extra], now=now) == 0
        return json.loads(capsys.readouterr().out)["discovery"]

    events = cli("--discovery-question", "conditional_event")
    assert [r["ticker"] for r in events["rows"]] == sorted(affected)
    assert all(
        r["observations"]["listed_successor_plan"] == listed_successor_plan(r["ticker"])
        for r in events["rows"]
    )
    for question in ("earning_power", "reported_cash_generation", "universe"):
        normal = cli("--discovery-question", question)
        assert [r["ticker"] for r in normal["rows"]] == [
            t
            for t in source.universe_tickers
            if not (with_exit and question != "universe" and t == "1234")
        ]
    details = cli("--compare-ticker", "1234", "--compare-ticker", "2345")
    assert "予定条件" in details["basis"]
    assert [r["ticker"] for r in details["rows"]] == ["1234", "2345"]
