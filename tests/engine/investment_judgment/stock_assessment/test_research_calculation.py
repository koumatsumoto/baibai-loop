"""Draft arithmetic shares existing checks and leaves publication and inputs intact."""

import json
import socket
import sqlite3
from copy import deepcopy
from datetime import datetime
from decimal import Decimal

import pytest
from tests.helpers.calculation_inputs import fixture_inputs

import baibai_engine.cli.investment_judgment as workspace_cli
from baibai_engine.cli.assessment_calculation import main
from baibai_engine.investment_judgment.stock_assessment.calculation import (
    CalculationInput,
    calculate,
)
from baibai_engine.opportunities.model import OpportunityAssessment

NOW = datetime.fromisoformat("2026-09-07T18:00:00+09:00")


@pytest.fixture(autouse=True)
def forbid_database_and_network(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("calculate must not connect to a database or network")

    monkeypatch.setattr(sqlite3, "connect", forbidden)
    monkeypatch.setattr(socket, "socket", forbidden)


def inputs_payload(*, numerator=1, denominator=3, numerator_unit="JPY", denominator_unit="JPY"):
    payload = fixture_inputs(as_of="2026-09-07", quote_as_of="2026-09-04")
    payload["input_snapshot"]["facts"][0]["value"] = 1000
    for name, value, unit in (
        ("numerator", numerator, numerator_unit),
        ("denominator", denominator, denominator_unit),
    ):
        payload["input_snapshot"]["facts"].append(
            dict(
                fact_id=name,
                fact_kind="other",
                value=value,
                unit=unit,
                as_of="2026-09-04",
                source_ids=["annual"],
            )
        )
    payload["derived"] = {
        "metrics": [
            dict(
                metric_id="ratio",
                unit="JPY_per_share"
                if denominator_unit == "shares" and numerator_unit == "JPY"
                else "ratio",
                as_of="2026-09-04",
                input_fact_ids=["numerator", "denominator"],
                assumption="同じ期間・株式basisの一次資料から独立確認",
                source_ids=["annual"],
            )
        ]
    }
    return payload


def _waiting_input():
    payload = inputs_payload()
    payload["input_snapshot"]["facts"][0]["value"] = 100
    valuation = payload["valuation"]
    valuation.update(horizon_months=12, required_annual_return_pct=10)
    valuation["base"].update(terminal_value_per_share_yen=108, cash_distribution_per_share_yen=2)
    valuation["downside"].update(terminal_value_per_share_yen=78, cash_distribution_per_share_yen=2)
    payload["price_comparison"] = {
        "price_yen": 95,
        "hypothetical_quantity": 200,
        "waiting_terms": {
            "initial_cash_yen": 20100,
            "deadline": "2026-10-09",
            "lot_size": 100,
            "partial_fill_quantity": 100,
            "entry_fee_bps": 10,
            "terminal_sale_fee_bps": 10,
            "base_missed_distribution_per_share_yen": 1,
            "downside_missed_distribution_per_share_yen": 2,
        },
    }
    return payload


@pytest.mark.parametrize(
    ("market", "currency", "ticker", "price", "terminal", "cases", "against_ten"),
    [
        ("US", "USD", "DECK", "75.68", "83.7828470371", [("D0", "0")], [True]),
        (
            "JP",
            "JPY",
            "6267",
            "4325",
            "4735.15",
            [("D0", "0"), ("D50 条件付き", "50")],
            [False, False],
        ),
    ],
)
def test_opportunity_fees_use_the_authored_quote_and_case_distribution(
    tmp_path, capsys, market, currency, ticker, price, terminal, cases, against_ten
):
    path = tmp_path / "assessment.json"
    path.write_text(
        json.dumps(
            {
                "market": market,
                "currency": currency,
                "ticker": ticker,
                "share_class": "common",
                "quote_date": "2026-12-21" if market == "US" else "2026-12-22",
                "as_of": "2026-12-22",
                "horizon_end": "2027-06-30",
                "quote_price": price,
                "author": "author",
                "conclusion": "undetermined",
                "rationale": "test case",
                "countercase": "test case",
                "revisit_when": "next filing",
                "current_value_per_share": "10",
                "ex_distribution_comparison": {
                    "excluded_eligible_distribution_pv_per_share": "1",
                    "evidence_label": "fixture",
                },
                "evidence": [{"label": "fixture"}],
                "scenarios": [
                    {"label": label, "terminal_value": terminal, "distributions": dist}
                    for label, dist in cases
                ],
            }
        ),
        encoding="utf-8",
    )
    original = path.read_bytes()
    command = ["calculate", "--opportunity-fees", str(path)]
    hypothetical = "72.50" if market == "US" else "4200"
    for buy, sell in [("0", "0"), ("30", "30"), ("59.5", "200"), ("200", "200")]:
        assert workspace_cli.main([*command, buy, sell]) == 0
        original_stdout = capsys.readouterr().out
        output = json.loads(original_stdout)
        assert (output["market"], output["currency"], output["ticker"]) == (
            market,
            currency,
            ticker,
        )
        assert output["quote_price"] == price
        assert output["quote_date"] == ("2026-12-21" if market == "US" else "2026-12-22")
        assert output["horizon_end"] == "2027-06-30"
        assert (output["entry_fee_bps"], output["terminal_sale_fee_bps"]) == (buy, sell)
        assert len(output["scenarios"]) == len(cases)
        for row, (label, dist), exceeds_ten in zip(
            output["scenarios"], cases, against_ten, strict=True
        ):
            assert (row["label"], row["distributions"]) == (label, dist)
            entry_factor = 1 + Decimal(buy) / 10000
            net = Decimal(terminal) * (1 - Decimal(sell) / 10000) + Decimal(dist)
            actual = Decimal(row["return_fraction_after_fees"])
            expected = (net - Decimal(price) * entry_factor) / (Decimal(price) * entry_factor)
            assert abs(actual - expected) < Decimal("1e-26")
            assert abs(Decimal(row["break_even_entry_price"]) - net / entry_factor) < Decimal(
                "1e-22"
            )
            if (buy, sell) == ("30", "30"):
                assert (actual > Decimal("0.1")) is exceeds_ten
                if label != "D0" or market == "US":
                    assert f"{actual * 100:.1f}" == "10.0"

        assert (
            workspace_cli.main([*command, buy, sell, "--hypothetical-d0-entry-price", hypothetical])
            == 0
        )
        comparison = json.loads(capsys.readouterr().out)
        assert comparison.pop("hypothetical_d0_entry_price") == hypothetical
        assert comparison.pop("hypothetical_distributions_per_share") == "0"
        reference_outlay = Decimal(hypothetical) * (1 + Decimal(buy) / 10000)
        sale = Decimal(terminal) * (1 - Decimal(sell) / 10000)
        expected_d0 = (sale - reference_outlay) / reference_outlay
        for row in comparison["scenarios"]:
            actual_d0 = Decimal(row.pop("hypothetical_d0_return_fraction_after_fees"))
            assert abs(actual_d0 - expected_d0) < Decimal("1e-26")
        # Even the original conditional-distribution label, cash and price stay intact.
        assert json.dumps(comparison, ensure_ascii=False, indent=2) + "\n" == original_stdout

        for target in ("0", "0.1"):
            assert (
                workspace_cli.main([*command, buy, sell, "--target-d0-return-fraction", target])
                == 0
            )
            boundary = json.loads(capsys.readouterr().out)
            assert boundary.pop("target_d0_return_fraction") == target
            assert boundary.pop("target_d0_distributions_per_share") == "0"
            entry_factor = 1 + Decimal(buy) / 10000
            net_sale = Decimal(terminal) * (1 - Decimal(sell) / 10000)
            for row in boundary["scenarios"]:
                price_limit = Decimal(row.pop("target_d0_entry_price_max"))
                expected = net_sale / (entry_factor * (1 + Decimal(target)))
                assert abs(price_limit - expected) < Decimal("1e-22")
                assert abs(net_sale / (price_limit * entry_factor) - 1 - Decimal(target)) < Decimal(
                    "1e-26"
                )
            # Authored D, case labels, horizon and the original price remain unchanged.
            assert json.dumps(boundary, ensure_ascii=False, indent=2) + "\n" == original_stdout
    for invalid in ("-1", "-2", "NaN", "Infinity"):
        assert (
            workspace_cli.main([*command, "30", "30", "--target-d0-return-fraction", invalid]) == 2
        )
        error = capsys.readouterr()
        assert not error.out
        assert error.err.startswith("error: ")
    for invalid in ("0", "-1", "NaN", "Infinity"):
        assert (
            workspace_cli.main([*command, "30", "30", "--hypothetical-d0-entry-price", invalid])
            == 2
        )
        error = capsys.readouterr()
        assert not error.out
        assert error.err.startswith("error: ")
    for buy, sell in [("-1", "0"), ("0", "10000"), ("NaN", "0")]:
        assert workspace_cli.main([*command, buy, sell]) == 2
        error = capsys.readouterr()
        assert not error.out
        assert error.err.startswith("error: ")
    assert path.read_bytes() == original

    # The same analysis of an existing edition keeps its review attached. A valid draft
    # whose contents no longer match that review must not silently become a new basis.
    authored = json.loads(original)
    assessment_id = OpportunityAssessment.model_validate(authored).digest()
    record = {
        "assessment": authored,
        "review": {
            "assessment_sha256": assessment_id,
            "reviewer": "peer",
            "reviewed_at": "2026-12-23T00:00:00Z",
        },
    }
    opts = [
        "30",
        "30",
        "--hypothetical-d0-entry-price",
        hypothetical,
        "--target-d0-return-fraction",
        "0.1",
        "--cash-period-return-fraction",
        "0.01",
    ]
    assert workspace_cli.main([*command, *opts]) == 0
    draft_result = json.loads(capsys.readouterr().out)
    path.write_text(json.dumps(record), encoding="utf-8")
    reviewed_bytes = path.read_bytes()
    assert workspace_cli.main([*command, *opts]) == 0
    assert json.loads(capsys.readouterr().out) == {**draft_result, "assessment_id": assessment_id}
    assert path.read_bytes() == reviewed_bytes
    record["assessment"]["quote_price"] = str(Decimal(price) + 1)
    path.write_text(json.dumps(record), encoding="utf-8")
    assert workspace_cli.main([*command, *opts]) == 2
    assert capsys.readouterr() == (
        "",
        "error: Value error, review does not match the exact assessment\n",
    )

    authored = json.loads(original)
    # Even eligible distributions cannot make a positive D0 entry feasible at a zero sale value.
    authored["scenarios"][0]["terminal_value"] = "0"
    authored["scenarios"][0]["distributions"] = "50"
    path.write_text(json.dumps(authored), encoding="utf-8")
    assert workspace_cli.main([*command, "30", "30", "--target-d0-return-fraction", "0.1"]) == 0
    zero = json.loads(capsys.readouterr().out)["scenarios"][0]
    assert Decimal(zero["target_d0_entry_price_max"]) == 0
    assert Decimal(zero["break_even_entry_price"]) > 0

    authored = json.loads(original)
    authored["evidence"][0]["label"] = "Corrected private comparison evidence"
    path.write_text(json.dumps(authored), encoding="utf-8")
    assert workspace_cli.main([*command, "30", "30"]) == 2
    error = capsys.readouterr()
    assert not error.out
    assert error.err == (
        "error: Value error, ex_distribution_comparison must identify one existing evidence label\n"
    )

    # Field-level exception text can contain the input; it remains undisclosed here.
    authored["evidence"][0] = {"label": "fixture", "public_url": "https://example.com:private-data"}
    path.write_text(json.dumps(authored), encoding="utf-8")
    assert workspace_cli.main([*command, "30", "30"]) == 2
    error = capsys.readouterr()
    assert not error.out
    assert error.err == "error: invalid opportunity assessment; check it with opportunity draft\n"

    missing = tmp_path / "private-filename.json"
    assert workspace_cli.main(["calculate", "--opportunity-fees", str(missing), "30", "30"]) == 2
    assert capsys.readouterr() == ("", "error: could not read assessment JSON\n")


@pytest.mark.parametrize(
    ("ticker", "price", "terminal", "distribution", "cash_return", "minimum"),
    [
        # The December 28 reviewed 6061/9709 scenario coordinates, not new valuations.
        ("6061", "2172", "2391.09", "13", "0", "2172.03209629"),
        ("9709", "1225", "1301.76", "33", "0", "1199.27281846"),
        # Synthetic boundaries: positive cash return without distributions, and distributions
        # alone exceeding a negative cash-period return comparator.
        ("1234", "100", "110", "0", "0.02", "102.61384152"),
        ("1234", "100", "0", "95", "-0.1", "0"),
    ],
)
def test_opportunity_minimum_terminal_price_to_match_cash(
    tmp_path, capsys, ticker, price, terminal, distribution, cash_return, minimum
):
    path = tmp_path / "cash-comparison.json"
    path.write_text(
        json.dumps(
            {
                "market": "JP",
                "currency": "JPY",
                "ticker": ticker,
                "share_class": "ordinary",
                "quote_date": "2026-12-28",
                "as_of": "2026-12-28",
                "horizon_end": "2027-12-31",
                "quote_price": price,
                "author": "author",
                "conclusion": "undetermined",
                "rationale": "test case",
                "countercase": "test case",
                "revisit_when": "next filing",
                "evidence": [{"label": "fixture"}],
                "scenarios": [
                    {"label": "center", "terminal_value": terminal, "distributions": distribution},
                    {"label": "flat", "terminal_value": price, "distributions": distribution},
                ],
            }
        ),
        encoding="utf-8",
    )
    original = path.read_bytes()
    command = ["calculate", "--opportunity-fees", str(path), "30", "30"]
    assert workspace_cli.main(command) == 0
    original_stdout = capsys.readouterr().out
    assert workspace_cli.main([*command, "--cash-period-return-fraction", cash_return]) == 0
    comparison = json.loads(capsys.readouterr().out)
    assert comparison.pop("cash_period_return_fraction") == cash_return
    cash_terminal = Decimal(price) * Decimal("1.003") * (1 + Decimal(cash_return))
    for row in comparison["scenarios"]:
        threshold = Decimal(row.pop("minimum_terminal_price_to_match_cash"))
        assert threshold.quantize(Decimal("0.00000001")) == Decimal(minimum)
        received = threshold * Decimal("0.997") + Decimal(distribution)
        if threshold:
            assert abs(received - cash_terminal) < Decimal("1e-22")
        else:
            assert received >= cash_terminal
    assert json.dumps(comparison, ensure_ascii=False, indent=2) + "\n" == original_stdout
    assert path.read_bytes() == original
    for invalid in ("-1", "NaN", "Infinity"):
        assert workspace_cli.main([*command, "--cash-period-return-fraction", invalid]) == 2
        error = capsys.readouterr()
        assert not error.out
        assert error.err.startswith("error: ")


def test_cash_period_return_requires_opportunity_fees(tmp_path, capsys):
    assert (
        workspace_cli.main(
            ["calculate", str(tmp_path / "not-read"), "--cash-period-return-fraction", "0"]
        )
        == 2
    )
    assert capsys.readouterr() == (
        "",
        "error: --cash-period-return-fraction requires --opportunity-fees\n",
    )


@pytest.mark.parametrize("yen_cash_rate", ["0.006", "-0.1"])
def test_opportunity_d0_yen_cash_comparison_preserves_usd_and_fixed_price(
    tmp_path, capsys, yen_cash_rate
):
    # Synthetic USD valuation; distributions deliberately differ from D0.
    path = tmp_path / "assessment.json"
    authored = {
        "market": "US",
        "currency": "USD",
        "ticker": "TEST",
        "share_class": "common",
        "quote_date": "2026-12-24",
        "as_of": "2026-12-25",
        "horizon_end": "2027-12-31",
        "quote_price": "100",
        "author": "author",
        "conclusion": "undetermined",
        "rationale": "test case",
        "countercase": "test case",
        "revisit_when": "next filing",
        "evidence": [{"label": "fixture"}],
        "scenarios": [
            {"label": "usual", "terminal_value": "115", "distributions": "8"},
            {"label": "downturn", "terminal_value": "85", "distributions": "8"},
            {"label": "zero", "terminal_value": "0", "distributions": "100"},
        ],
    }
    path.write_text(json.dumps(authored), encoding="utf-8")
    original = path.read_bytes()
    command = [
        "calculate",
        "--opportunity-fees",
        str(path),
        "30",
        "30",
        "--hypothetical-d0-entry-price",
        "90",
        "--target-d0-return-fraction",
        "0.10",
        "--cash-period-return-fraction",
        "0.03",
    ]
    assert workspace_cli.main(command) == 0
    original_stdout = capsys.readouterr().out
    comparison = [*command, "--yen-cash-period-return-fraction", yen_cash_rate]
    for ratio in (None, "0.85", "1", "1.15"):
        args = [] if ratio is None else ["--effective-jpy-per-usd-exit-entry-ratio", ratio]
        assert workspace_cli.main([*comparison, *args]) == 0
        output = json.loads(capsys.readouterr().out)
        assert output.pop("yen_cash_period_return_fraction") == yen_cash_rate
        assert output.pop("yen_cash_d0_distributions_per_share") == "0"
        if ratio is not None:
            assert output.pop("effective_jpy_per_usd_exit_entry_ratio") == ratio
        outlay = Decimal("100") * Decimal("1.003")
        yen_cash = Decimal(yen_cash_rate)
        for row in output["scenarios"]:
            net_sale = Decimal(row["terminal_value"]) * Decimal("0.997")
            threshold = row.pop("minimum_effective_jpy_per_usd_exit_entry_ratio_to_match_yen_cash")
            if net_sale:
                assert abs(Decimal(threshold) * net_sale / outlay - 1 - yen_cash) < Decimal("1e-26")
            else:
                assert threshold is None
            if ratio is None:
                assert "d0_yen_return_fraction_after_fees" not in row
                assert "d0_yen_return_fraction_vs_cash" not in row
                assert "maximum_d0_entry_price_to_match_yen_cash_usd" not in row
                continue
            maximum = Decimal(row.pop("maximum_d0_entry_price_to_match_yen_cash_usd"))
            cap_terminal = maximum * Decimal("1.003") * (1 + yen_cash)
            assert abs(cap_terminal - net_sale * Decimal(ratio)) < Decimal("1e-22")
            result = Decimal(row.pop("d0_yen_return_fraction_after_fees"))
            expected = net_sale * Decimal(ratio) / outlay - 1
            assert abs(result - expected) < Decimal("1e-26")
            difference = Decimal(row.pop("d0_yen_return_fraction_vs_cash"))
            assert abs(difference - (expected - yen_cash)) < Decimal("1e-26")
            if not net_sale:
                assert result == Decimal("-1")
                assert maximum == 0
            if ratio == "0.85" and row["label"] == "usual":
                assert result < 0
                assert net_sale / outlay - 1 > Decimal("0.14")
                if yen_cash > 0:
                    # Local +10% is compatible with the original USD entry, but
                    # that price exceeds the separate USD cap for the yen cash goal.
                    assert maximum < Decimal("100") < Decimal(row["target_d0_entry_price_max"])
                else:
                    assert maximum > Decimal("100")
        # All existing USD outputs are exactly unchanged, including the separate
        # hypothetical entry, USD cash alternative and conditional distributions.
        assert json.dumps(output, ensure_ascii=False, indent=2) + "\n" == original_stdout
    assert path.read_bytes() == original

    for invalid in ("-1", "NaN", "Infinity"):
        assert workspace_cli.main([*command, "--yen-cash-period-return-fraction", invalid]) == 2
        assert capsys.readouterr().out == ""
    for invalid in ("0", "-1", "NaN", "Infinity"):
        assert (
            workspace_cli.main([*comparison, "--effective-jpy-per-usd-exit-entry-ratio", invalid])
            == 2
        )
        assert capsys.readouterr().out == ""

    args = ["--effective-jpy-per-usd-exit-entry-ratio", "0.85"]
    assert workspace_cli.main([*command, *args]) == 2
    assert capsys.readouterr() == (
        "",
        (
            "error: --effective-jpy-per-usd-exit-entry-ratio requires "
            "--yen-cash-period-return-fraction\n"
        ),
    )
    assert (
        workspace_cli.main(["calculate", str(path), "--yen-cash-period-return-fraction", "0"]) == 2
    )
    assert capsys.readouterr() == (
        "",
        "error: --yen-cash-period-return-fraction requires --opportunity-fees\n",
    )

    # The original report and review continue to be verified, not recreated.
    assessment_id = OpportunityAssessment.model_validate(authored).digest()
    record = {
        "assessment": authored,
        "review": {
            "assessment_sha256": assessment_id,
            "reviewer": "peer",
            "reviewed_at": "2026-12-26T00:00:00Z",
        },
    }
    path.write_text(json.dumps(record), encoding="utf-8")
    reviewed = path.read_bytes()
    assert workspace_cli.main([*comparison, *args]) == 0
    assert json.loads(capsys.readouterr().out)["assessment_id"] == assessment_id
    assert path.read_bytes() == reviewed
    record["assessment"]["quote_price"] = "101"
    path.write_text(json.dumps(record), encoding="utf-8")
    assert workspace_cli.main([*comparison, *args]) == 2
    assert capsys.readouterr() == (
        "",
        "error: Value error, review does not match the exact assessment\n",
    )

    # The local JPY assessment does not pretend to make a USD round trip.
    jp = {**authored, "market": "JP", "currency": "JPY", "ticker": "1234"}
    path.write_text(json.dumps(jp), encoding="utf-8")
    assert workspace_cli.main([*comparison, *args]) == 2
    assert capsys.readouterr() == (
        "",
        "error: yen cash FX comparison requires a US assessment in USD\n",
    )


def test_target_return_requires_opportunity_fees(tmp_path, capsys):
    assert (
        workspace_cli.main(
            ["calculate", str(tmp_path / "not-read"), "--target-d0-return-fraction", "0.1"]
        )
        == 2
    )
    assert capsys.readouterr() == (
        "",
        "error: --target-d0-return-fraction requires --opportunity-fees\n",
    )


def test_hypothetical_entry_price_requires_opportunity_fees(tmp_path, capsys):
    assert (
        workspace_cli.main(
            ["calculate", str(tmp_path / "not-read"), "--hypothetical-d0-entry-price", "10"]
        )
        == 2
    )
    assert capsys.readouterr() == (
        "",
        "error: --hypothetical-d0-entry-price requires --opportunity-fees\n",
    )


def test_waiting_paths_compare_same_cash_after_release_fees_and_eligible_distributions(
    tmp_path, capsys
):
    path = tmp_path / "wait.json"
    raw = _waiting_input()
    path.write_text(json.dumps(raw))
    before = path.read_bytes()
    paths_before = set(tmp_path.rglob("*"))
    assert workspace_cli.main(["calculate", str(path)]) == 0
    result = json.loads(capsys.readouterr().out)
    wait = result["waiting_paths"]
    assert wait["terminal_date"] == "2027-09-07"
    assert wait["terminal_date_basis"] == "assessment_month_approximation_months_over_12"
    assert Decimal(wait["whole_cash_required_terminal_wealth_yen"]) == 22110
    assert Decimal(wait["cash_outside_full_limit_set_aside_yen"]) == 1081
    assert Decimal(wait["buy_now_unspent_cash_yen"]) == 80
    for name, expected_now, expected_wait in (
        ("base", "22058.4", ["20100", "21479.7", "22859.4"]),
        ("downside", "16064.4", ["20100", "18382.7", "16665.4"]),
    ):
        case = wait["cases"][name]
        assert Decimal(case["buy_now_terminal_wealth_yen"]) == Decimal(expected_now)
        assert [p["filled_quantity"] for p in case["wait_paths"]] == [0, 100, 200]
        for row, wealth in zip(case["wait_paths"], expected_wait, strict=True):
            assert Decimal(row["terminal_wealth_yen"]) == Decimal(wealth)
            assert Decimal(row["cash_after_deadline_yen"]) == 20100 - row[
                "filled_quantity"
            ] * Decimal("95.095")
            assert Decimal(row["difference_vs_buy_now_yen"]) == Decimal(wealth) - Decimal(
                expected_now
            )
            assert Decimal(row["difference_vs_cash_yen"]) == Decimal(wealth) - 20100
    assert path.read_bytes() == before
    assert set(tmp_path.rglob("*")) == paths_before
    # Removing the opt-in keeps the existing full-fill output unchanged.
    del raw["price_comparison"]["waiting_terms"]
    assert {k: v for k, v in result.items() if k != "waiting_paths"} == calculate(
        CalculationInput.model_validate(raw)
    )


@pytest.mark.parametrize(
    ("post_deadline_return", "partial_difference", "full_difference"),
    [("0.006", "-18.0764", "-36.1528"), ("0.002", "21.2412", "42.4824")],
)
def test_waiting_cash_sensitivity_keeps_nominal_paths_and_compares_same_terminal_cash(
    tmp_path, capsys, post_deadline_return, partial_difference, full_difference
):
    raw = _waiting_input()
    raw["valuation"]["base"].update(
        terminal_value_per_share_yen=99, cash_distribution_per_share_yen=0
    )
    raw["price_comparison"]["price_yen"] = 98
    terms = raw["price_comparison"]["waiting_terms"]
    terms.update(
        initial_cash_yen=25000,
        entry_fee_bps=30,
        terminal_sale_fee_bps=30,
        base_missed_distribution_per_share_yen=0,
    )
    path = tmp_path / "wait.json"
    path.write_text(json.dumps(raw))
    assert workspace_cli.main(["calculate", str(path)]) == 0
    old_text = capsys.readouterr().out
    old = json.loads(old_text)
    assert Decimal(
        old["waiting_paths"]["cases"]["base"]["wait_paths"][-1]["difference_vs_cash_yen"]
    ) == Decimal("81.8")
    terms.update(
        cash_period_return_fraction="0.006",
        cash_post_deadline_return_fraction=post_deadline_return,
    )
    path.write_text(json.dumps(raw))
    before = path.read_bytes()
    assert workspace_cli.main(["calculate", str(path)]) == 0
    result = json.loads(capsys.readouterr().out)
    sensitivity = result["waiting_paths"].pop("cash_return_sensitivity")
    assert result == old
    assert path.read_bytes() == before
    assert list(tmp_path.iterdir()) == [path]
    assert sensitivity["hypothetical_fill_date"] == terms["deadline"]
    assert Decimal(sensitivity["cash_only_terminal_wealth_yen"]) == 25150
    cases = sensitivity["cases"]
    base_paths = cases["base"]["wait_paths"]
    assert [row["filled_quantity"] for row in base_paths] == [0, 100, 200]
    assert Decimal(base_paths[0]["terminal_wealth_yen"]) == 25150
    assert Decimal(base_paths[0]["difference_vs_cash_yen"]) == 0
    assert Decimal(base_paths[1]["difference_vs_cash_yen"]) == Decimal(partial_difference)
    assert Decimal(base_paths[2]["difference_vs_cash_yen"]) == Decimal(full_difference)
    assert Decimal(cases["base"]["buy_now_terminal_wealth_yen"]) == Decimal("24710.24")
    assert Decimal(base_paths[1]["difference_vs_buy_now_yen"]) == (
        Decimal(base_paths[1]["terminal_wealth_yen"]) - Decimal("24710.24")
    )
    # The downside investor misses both hypothetical distribution units at
    # the deadline; the now-purchase receives them.
    downside = cases["downside"]
    old_downside = old["waiting_paths"]["cases"]["downside"]
    assert Decimal(downside["buy_now_terminal_wealth_yen"]) == (
        Decimal(old_downside["buy_now_terminal_wealth_yen"]) + Decimal("4940") * Decimal("0.006")
    )
    assert Decimal(downside["wait_paths"][1]["difference_vs_cash_yen"]) == (
        Decimal("78") * Decimal("0.997") * 100
        - Decimal("98.294") * 100 * (1 + Decimal(post_deadline_return))
    )
    for name in ("cash_period_return_fraction", "cash_post_deadline_return_fraction"):
        del terms[name]
    path.write_text(json.dumps(raw))
    assert workspace_cli.main(["calculate", str(path)]) == 0
    assert capsys.readouterr().out == old_text


def test_waiting_cash_sensitivity_preserves_unfunded_full_fill_as_unavailable():
    raw = _waiting_input()
    raw["price_comparison"]["waiting_terms"].update(
        cash_period_return_fraction="-0.2",
        cash_post_deadline_return_fraction="0",
    )
    wait = calculate(CalculationInput.model_validate(raw))["waiting_paths"]
    assert wait["cases"]["base"]["wait_paths"][-1]["terminal_wealth_yen"] is not None
    sensitivity = wait["cash_return_sensitivity"]
    assert Decimal(sensitivity["cash_available_at_deadline_yen"]) == 16080
    paths = sensitivity["cases"]["base"]["wait_paths"]
    assert paths[0]["deadline_cash_status"] == paths[1]["deadline_cash_status"] == "sufficient"
    assert paths[-1] == {
        "filled_quantity": 200,
        "deadline_cash_status": "insufficient",
        "cash_after_deadline_yen": None,
        "terminal_wealth_yen": None,
        "difference_vs_buy_now_yen": None,
        "difference_vs_cash_yen": None,
    }


def test_waiting_cash_sensitivity_does_not_fund_an_unaffordable_buy_now():
    raw = _waiting_input()
    raw["price_comparison"]["waiting_terms"].update(
        initial_cash_yen=20000,
        cash_period_return_fraction="0.1",
        cash_post_deadline_return_fraction="0",
    )
    wait = calculate(CalculationInput.model_validate(raw))["waiting_paths"]
    assert wait["buy_now_cash_status"] == "insufficient"
    case = wait["cash_return_sensitivity"]["cases"]["base"]
    assert case["buy_now_terminal_wealth_yen"] is None
    assert all(row["difference_vs_buy_now_yen"] is None for row in case["wait_paths"])
    assert case["wait_paths"][-1]["deadline_cash_status"] == "sufficient"


@pytest.mark.parametrize(
    ("period", "post"),
    [("0.006", None), (None, "0.006"), ("NaN", "0"), ("0", "Infinity"), ("-1", "0"), ("0", "-1")],
)
def test_waiting_cash_sensitivity_requires_two_finite_nonzero_factors(period, post):
    raw = _waiting_input()
    raw["price_comparison"]["waiting_terms"].update(
        cash_period_return_fraction=period,
        cash_post_deadline_return_fraction=post,
    )
    with pytest.raises(
        ValueError,
        match=r"both period and post-deadline returns|finite decimal number|greater than -1",
    ):
        calculate(CalculationInput.model_validate(raw))


def test_waiting_cash_sensitivity_cannot_earn_return_after_terminal_deadline():
    raw = _waiting_input()
    terms = raw["price_comparison"]["waiting_terms"]
    terms.update(
        deadline="2027-09-07",
        cash_period_return_fraction="0.006",
        cash_post_deadline_return_fraction="0.001",
    )
    with pytest.raises(ValueError, match="terminal date must be zero"):
        calculate(CalculationInput.model_validate(raw))
    terms["cash_post_deadline_return_fraction"] = "0"
    wait = calculate(CalculationInput.model_validate(raw))["waiting_paths"]
    sensitivity = wait["cash_return_sensitivity"]
    assert (
        sensitivity["cash_available_at_deadline_yen"]
        == sensitivity["cash_only_terminal_wealth_yen"]
    )


@pytest.mark.parametrize(("end", "days"), [("2027-08-31", 358), ("2027-09-30", 388)])
def test_fixed_comparison_end_uses_actual_days_without_redating_assessment(end, days):
    raw = _waiting_input()
    legacy = calculate(CalculationInput.model_validate(raw))
    terms = raw["price_comparison"]["waiting_terms"]
    terms.update(fixed_terminal_date=end, deadline=end)
    result = calculate(CalculationInput.model_validate(raw))
    wait = result["waiting_paths"]
    assert wait["terminal_date_basis"] == "author_fixed_assumption_act_365"
    assert wait["terminal_date"] == end
    assert wait["elapsed_calendar_days"] == days
    target = Decimal(20100) * Decimal("1.10") ** (Decimal(days) / 365)
    assert abs(Decimal(wait["whole_cash_required_terminal_wealth_yen"]) - target) < Decimal("1e-22")
    # Holding proceeds/distributions is an unchanged author assumption, not a dated cash receipt.
    assert wait["cases"] == legacy["waiting_paths"]["cases"]
    assert {k: v for k, v in result.items() if k != "waiting_paths"} == {
        k: v for k, v in legacy.items() if k != "waiting_paths"
    }


@pytest.mark.parametrize(
    ("end", "deadline", "message"),
    [
        ("2027-08-31", "2027-09-03", "deadline"),  # within the nominal month, after fixed cash
        ("2027-08-07", "2027-08-07", "adjacent"),  # exactly 11 months, not a rounded 12
        ("2027-10-07", "2027-09-07", "adjacent"),  # exactly 13 months, not a rounded 12
        ("2026-09-07", "2027-09-07", "fixed terminal"),
    ],
)
def test_waiting_does_not_use_cash_beyond_the_fixed_end_or_extrapolate(end, deadline, message):
    raw = _waiting_input()
    raw["price_comparison"]["waiting_terms"].update(fixed_terminal_date=end, deadline=deadline)
    with pytest.raises(ValueError, match=message):
        calculate(CalculationInput.model_validate(raw))


def test_month_end_rounding_uses_leap_calendar_and_act_365_only_when_fixed():
    raw = _waiting_input()
    raw["input_snapshot"]["as_of"] = "2027-02-28"
    terms = raw["price_comparison"]["waiting_terms"]
    terms["deadline"] = "2028-02-29"
    monthly = calculate(CalculationInput.model_validate(raw))["waiting_paths"]
    terms["fixed_terminal_date"] = "2028-02-29"
    fixed = calculate(CalculationInput.model_validate(raw))["waiting_paths"]
    assert monthly["terminal_date"] == fixed["terminal_date"] == "2028-02-29"
    assert fixed["elapsed_calendar_days"] == 366
    assert (
        Decimal(fixed["whole_cash_required_terminal_wealth_yen"])
        > Decimal(monthly["whole_cash_required_terminal_wealth_yen"])
        == 22110
    )
    terms["fixed_terminal_date"] = "2028-03-30"
    assert calculate(CalculationInput.model_validate(raw))["waiting_paths"]["terminal_date"] == (
        "2028-03-30"
    )
    terms["fixed_terminal_date"] = "2028-03-31"
    with pytest.raises(ValueError, match="adjacent"):
        calculate(CalculationInput.model_validate(raw))


def test_one_lot_has_only_none_and_full_and_best_alternative_can_be_cash():
    raw = _waiting_input()
    raw["price_comparison"]["hypothetical_quantity"] = 100
    terms = raw["price_comparison"]["waiting_terms"]
    del terms["partial_fill_quantity"]
    terms.update(
        initial_cash_yen=10000,
        entry_fee_bps=0,
        terminal_sale_fee_bps=0,
        downside_missed_distribution_per_share_yen=0,
    )
    wait = calculate(CalculationInput.model_validate(raw))["waiting_paths"]
    downside = wait["cases"]["downside"]
    assert [p["filled_quantity"] for p in downside["wait_paths"]] == [0, 100]
    filled = downside["wait_paths"][1]
    assert Decimal(filled["difference_vs_buy_now_yen"]) == 500
    assert Decimal(filled["difference_vs_cash_yen"]) == -1500
    assert Decimal(downside["wait_paths"][0]["cash_after_deadline_yen"]) == 10000


def test_snapshot_projection_does_not_use_a_later_trading_day(tmp_path, capsys):
    raw = inputs_payload()
    raw["input_snapshot"]["facts"][0].update(
        as_of="2026-09-08", observed_at="2026-09-08T15:30:00+09:00"
    )
    path = tmp_path / "tomorrow.json"
    path.write_text(json.dumps(raw), encoding="utf-8")
    assert workspace_cli.main(["calculate", str(path)]) == 2
    output = capsys.readouterr()
    assert not output.out
    assert "reference price follows the valuation date" in output.err


@pytest.mark.parametrize(
    ("date_label", "observed", "message"),
    [
        ("2026-09-04", "2026-09-08T09:01:00+09:00", "contradicts"),
        ("2026-09-07", "2026-09-07T16:01:00+09:00", "contradicts"),
    ],
)
def test_waiting_checks_observation_receipts_when_requested(date_label, observed, message):
    raw = _waiting_input()
    raw["input_snapshot"]["facts"][0].update(as_of=date_label, observed_at=observed)
    with pytest.raises(ValueError, match=message):
        calculate(CalculationInput.model_validate(raw))
    del raw["price_comparison"]["waiting_terms"]
    assert "waiting_paths" not in calculate(CalculationInput.model_validate(raw))


@pytest.mark.parametrize(
    ("day", "retrieved_at", "also_cite_after_close", "expected"),
    [
        ("2026-09-07", "2026-09-07T06:29:59Z", False, 2),
        ("2026-09-07", "2026-09-07T15:30:00+09:00", False, 0),
        ("2026-09-07", "2026-09-07T06:29:59Z", True, 0),
        ("2026-09-04", "2026-09-07T06:29:59Z", False, 0),
    ],
)
def test_waiting_date_only_close_requires_a_timely_cited_retrieval(
    tmp_path, capsys, day, retrieved_at, also_cite_after_close, expected
):
    raw = _waiting_input()
    snapshot = raw["input_snapshot"]
    source = next(item for item in snapshot["sources"] if item["source_id"] == "price")
    source.update(as_of=day, retrieved_at=retrieved_at)
    snapshot["facts"][0].update(
        as_of=day,
        observed_at=None,
        source_ids=["price", "annual"] if also_cite_after_close else ["price"],
    )
    path = tmp_path / "inputs.json"
    path.write_text(json.dumps(raw), encoding="utf-8")

    assert workspace_cli.main(["calculate", str(path)]) == expected
    output = capsys.readouterr()
    if expected == 0:
        assert json.loads(output.out)["waiting_paths"]["reference_price_as_of"] == day
    else:
        assert not output.out
        assert "waiting reference close date postdates all cited source retrievals" in output.err
        del raw["price_comparison"]["waiting_terms"]
        path.write_text(json.dumps(raw), encoding="utf-8")
        assert workspace_cli.main(["calculate", str(path)]) == 0
        assert "waiting_paths" not in json.loads(capsys.readouterr().out)


@pytest.mark.parametrize(
    "observed_at", [None, "2026-09-07T06:30:00Z"], ids=["date-only", "timestamped"]
)
@pytest.mark.parametrize(
    ("source_ids", "duplicate_source", "message"),
    [
        ([], False, "unknown or missing source reference"),
        (["missing"], False, "unknown or missing source reference"),
        (["price", "missing"], False, "unknown or missing source reference"),
        (["price"], True, "source_id must be unique"),
    ],
    ids=["empty", "unknown-only", "mixed-known-unknown", "ambiguous-source"],
)
def test_waiting_requires_unique_resolved_price_evidence(
    tmp_path, capsys, observed_at, source_ids, duplicate_source, message
):
    raw = _waiting_input()
    snapshot = raw["input_snapshot"]
    source = next(item for item in snapshot["sources"] if item["source_id"] == "price")
    source.update(as_of="2026-09-07", retrieved_at="2026-09-07T06:29:59Z")
    if duplicate_source:
        # A duplicate source record must not overwrite the earlier receipt with a later one.
        snapshot["sources"].append({**source, "retrieved_at": "2026-09-07T06:30:00Z"})
    snapshot["facts"][0].update(as_of="2026-09-07", observed_at=observed_at, source_ids=source_ids)
    path = tmp_path / "invalid-reference.json"
    path.write_text(json.dumps(raw), encoding="utf-8")
    before = path.read_bytes()

    assert workspace_cli.main(["calculate", str(path)]) == 2
    captured = capsys.readouterr()
    assert not captured.out
    assert message in captured.err
    assert path.read_bytes() == before


@pytest.mark.parametrize(
    "observed_at", [None, "2026-09-07T06:30:00Z"], ids=["date-only", "timestamped"]
)
@pytest.mark.parametrize(("retrieved_at", "expected"), [("06:29:59", 2), ("06:30:00", 0)])
def test_waiting_repeated_resolved_reference_keeps_clock_result(
    tmp_path, capsys, observed_at, retrieved_at, expected
):
    raw = _waiting_input()
    snapshot = raw["input_snapshot"]
    source = next(item for item in snapshot["sources"] if item["source_id"] == "price")
    source.update(as_of="2026-09-07", retrieved_at=f"2026-09-07T{retrieved_at}Z")
    snapshot["facts"][0].update(as_of="2026-09-07", observed_at=observed_at)
    path = tmp_path / "inputs.json"
    outputs = []
    for refs in (["price"], ["price", "price"]):
        snapshot["facts"][0]["source_ids"] = refs
        path.write_text(json.dumps(raw), encoding="utf-8")
        before = path.read_bytes()
        assert workspace_cli.main(["calculate", str(path)]) == expected
        outputs.append(capsys.readouterr())
        assert path.read_bytes() == before
    assert outputs[0] == outputs[1]
    if expected == 0:
        assert "waiting_paths" in json.loads(outputs[0].out)
    else:
        assert not outputs[0].out
        assert "waiting reference" in outputs[0].err


def test_waiting_price_date_is_the_japanese_session_date_not_the_utc_date():
    raw = _waiting_input()
    raw["input_snapshot"]["facts"][0].update(
        as_of="2026-09-07", observed_at="2026-09-06T23:59:00Z", price_basis="realtime"
    )
    assert (
        calculate(CalculationInput.model_validate(raw))["waiting_paths"]["reference_price_as_of"]
        == "2026-09-07"
    )


def test_entry_cost_is_not_charged_again_on_terminal_proceeds_or_distribution():
    raw = _waiting_input()
    terms = raw["price_comparison"]["waiting_terms"]
    terms.update(entry_fee_bps=20, terminal_sale_fee_bps=0)
    wait = calculate(CalculationInput.model_validate(raw))["waiting_paths"]
    # 200 shares: today's 100 plus a 0.2% entry cost, terminal 108+2 no exit cost.
    assert Decimal(wait["cases"]["base"]["buy_now_terminal_wealth_yen"]) == 22060
    # A 100-share fill misses one of the two distribution yen per share.
    partial = wait["cases"]["base"]["wait_paths"][1]
    assert Decimal(partial["terminal_wealth_yen"]) == 21481


def test_lower_limit_can_fit_when_immediate_fee_makes_now_unaffordable():
    raw = _waiting_input()
    raw["price_comparison"]["waiting_terms"]["initial_cash_yen"] = 20000
    wait = calculate(CalculationInput.model_validate(raw))["waiting_paths"]
    assert wait["buy_now_cash_status"] == "insufficient"
    assert wait["buy_now_unspent_cash_yen"] is None
    case = wait["cases"]["downside"]
    assert case["buy_now_terminal_wealth_yen"] is None
    assert all(p["difference_vs_buy_now_yen"] is None for p in case["wait_paths"])
    assert Decimal(case["wait_paths"][0]["terminal_wealth_yen"]) == 20000
    assert Decimal(case["wait_paths"][-1]["difference_vs_cash_yen"]) == Decimal("-3434.60")


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("initial_cash_yen", 19000, "cannot cover"),  # full limit, including its fee
        ("partial_fill_quantity", 50, "whole-lot"),
        ("partial_fill_quantity", 200, "smaller"),
        ("deadline", "2026-09-07", "deadline"),
        ("deadline", "2027-09-08", "deadline"),
        ("downside_missed_distribution_per_share_yen", 3, "exceeds"),
        ("base_missed_distribution_per_share_yen", -1, "greater than or equal"),
        ("entry_fee_bps", True, "finite"),
        ("terminal_sale_fee_bps", 10000, "less than"),
    ],
)
def test_unusable_waiting_assumptions_are_rejected(field, value, message):
    raw = _waiting_input()
    raw["price_comparison"]["waiting_terms"][field] = value
    with pytest.raises(ValueError, match=message):
        calculate(CalculationInput.model_validate(raw))


@pytest.mark.parametrize(
    ("outer", "value", "message"),
    [
        ("price_yen", 100, "below the reference"),
        ("hypothetical_quantity", None, "whole-lot"),
        ("hypothetical_quantity", 150, "whole-lot"),
    ],
)
def test_waiting_comparison_does_not_invent_or_round_order_terms(outer, value, message):
    raw = _waiting_input()
    raw["price_comparison"][outer] = value
    with pytest.raises(ValueError, match=message):
        calculate(CalculationInput.model_validate(raw))


def test_cli_generates_ratio_compatible_with_existing_tolerance_without_writes(tmp_path, capsys):
    payload = inputs_payload()
    path = tmp_path / "inputs.json"
    path.write_text(json.dumps(payload))
    before = path.read_bytes()
    paths_before = set(tmp_path.rglob("*"))
    assert workspace_cli.main(["calculate", str(path)]) == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    result = json.loads(captured.out)
    metric = result["derived"]["metrics"][0]
    assert metric["value"] == 0.3333333333333333
    assert metric["formula"] == "ratio"
    assert metric["formula_version"] == "ratio-v1"
    assert path.read_bytes() == before
    assert set(tmp_path.rglob("*")) == paths_before


@pytest.mark.parametrize(
    ("price", "terminal", "cash", "months", "rate", "total", "annual", "pmax"),
    [
        (1000, 1204, 30, 12, 12, 23.4, 23.4, 1101.7857142857142),
        (1000, 1210, 0, 24, 10, 21, 10, 1000),
        (1000, 1210, 0, 6, 21, 21, 46.41, 1100),
        (1000, 0, 0, 12, 12, -100, -100, 0),
        (1000, 800, 200, 12, 12, 0, 0, 892.8571428571429),
        # Public study sensitivities: arithmetic, not validation of the business assumptions.
        # The 30-month case includes an unpaid right in terminal, not cash received.
        (
            2508,
            2673.6552366347546,
            240,
            30,
            6,
            16.174451221481445,
            6.18037427794863,
            2518.68292909091,
        ),
        (2539, 2544, 40, 36, 6, 1.7723513194170933, 0.5873274840467164, 2169.576227355468),
        (
            2539,
            3138.972900283149,
            40,
            36,
            6,
            25.20570698240052,
            7.780793084579649,
            2669.126947314855,
        ),
    ],
)
def test_projection_numbers_use_recorded_price_horizon_rate(
    price, terminal, cash, months, rate, total, annual, pmax
):
    payload = inputs_payload()
    payload["input_snapshot"]["facts"][0]["value"] = price
    payload["valuation"].update(horizon_months=months, required_annual_return_pct=rate)
    payload["valuation"]["base"].update(
        terminal_value_per_share_yen=terminal, cash_distribution_per_share_yen=cash
    )
    result = calculate(CalculationInput.model_validate(payload))
    numbers = result["projection_numbers"]
    assert numbers["price_yen"] == price
    assert numbers["valuation_as_of"] == "2026-09-07"
    assert numbers["price_as_of"] == "2026-09-04"
    assert numbers["horizon_months"] == months
    assert numbers["required_annual_return_pct"] == rate
    assert numbers["base"]["total_value_yen"] == terminal + cash
    assert numbers["base"]["total_return_pct"] == pytest.approx(total)
    assert numbers["base"]["annualized_return_pct"] == pytest.approx(annual)
    assert numbers["base"]["pmax_raw_yen"] == pytest.approx(pmax)


@pytest.mark.parametrize(
    ("basis", "observed_at"),
    [
        ("realtime", "2026-09-04T09:10:00+09:00"),
        ("realtime", "2026-09-04T00:10:00Z"),
        ("last_close_unadjusted", "2026-09-04T15:30:00+09:00"),
        ("last_close_unadjusted", None),
    ],
)
def test_projection_keeps_selected_price_clock_without_inventing_missing_time(basis, observed_at):
    payload = inputs_payload()
    fact = payload["input_snapshot"]["facts"][0]
    other = {**fact, "fact_id": "other-price", "value": 2000}
    payload["input_snapshot"]["facts"].insert(0, other)
    fact.update(price_basis=basis, observed_at=observed_at)
    payload["price_comparison"] = {"price_yen": 900}
    before = deepcopy(payload)
    result = calculate(CalculationInput.model_validate(payload))
    numbers = result["projection_numbers"]
    assert numbers["price_yen"] == 1000
    assert numbers["price_basis"] == basis
    assert numbers["price_observed_at"] == (
        datetime.fromisoformat(observed_at).isoformat() if observed_at is not None else None
    )
    assert "price_observed_at" not in result["price_comparison_numbers"]
    assert payload == before


def test_comparison_keeps_observation_and_review_materials_and_uses_hypothetical_quantity():
    payload = inputs_payload()
    payload["input_snapshot"]["facts"][0]["value"] = 8511
    payload["valuation"].update(horizon_months=24, required_annual_return_pct=12)
    payload["valuation"]["base"].update(
        terminal_value_per_share_yen="7439.5959595959595959595959595959595959595959595958",
        cash_distribution_per_share_yen=0,
    )
    payload["valuation"]["downside"].update(
        terminal_value_per_share_yen="2459.797979797979797979797979797979797979797979798",
        cash_distribution_per_share_yen=0,
    )
    before = deepcopy(payload)
    original = calculate(CalculationInput.model_validate(payload))
    payload["price_comparison"] = {"price_yen": 6000, "hypothetical_quantity": 100}
    result = calculate(CalculationInput.model_validate(payload))
    comparison = result.pop("price_comparison_numbers")
    assert result == original
    assert payload["input_snapshot"] == before["input_snapshot"]
    assert payload["valuation"] == before["valuation"]
    assert comparison["price_context"] == "hypothetical_entry"
    assert comparison["price_yen"] == 6000
    assert "price_as_of" not in comparison
    assert "price_basis" not in comparison
    assert comparison["hypothetical_quantity"] == 100
    assert comparison["hypothetical_outlay_yen"] == "600000"
    assert comparison["base"]["annualized_return_pct"] == pytest.approx(11.3522635573)
    assert comparison["downside"]["annualized_return_pct"] == pytest.approx(-35.9713868676)
    assert float(comparison["base"]["profit_loss_yen"]) == pytest.approx(143959.5959596)
    assert float(comparison["downside"]["profit_loss_yen"]) == pytest.approx(-354020.2020202)
    assert (
        comparison["base"]["pmax_raw_yen"] == original["projection_numbers"]["base"]["pmax_raw_yen"]
    )
    assert comparison["base"]["pmax_raw_yen"] < 6000
    assert comparison["execution_assumption"] == "full_fill_at_comparison_price"
    assert comparison["investor_taxes_and_fees_included"] is False
    assert comparison["return_basis"] == "conditional_pretax_without_reinvestment"
    assert comparison["order_readiness_assessed"] is False
    assert not {"available_cash_yen", "unspent_cash_yen", "maximum_quantity"} & comparison.keys()


def test_comparison_without_quantity_does_not_invent_capital_or_sizing():
    payload = inputs_payload()
    payload["price_comparison"] = {"price_yen": 1000}
    result = calculate(CalculationInput.model_validate(payload))
    comparison = result["price_comparison_numbers"]
    assert "hypothetical_quantity" not in comparison
    assert "hypothetical_outlay_yen" not in comparison
    for name in ("base", "downside"):
        assert comparison[name] == result["projection_numbers"][name]
        assert "profit_loss_yen" not in comparison[name]


def test_comparison_is_not_a_board_lot_rule_and_counts_distribution_once():
    payload = inputs_payload()
    payload["price_comparison"] = {"price_yen": "999.999", "hypothetical_quantity": 1}
    payload["valuation"]["base"].update(
        terminal_value_per_share_yen="1000.125", cash_distribution_per_share_yen="100.875"
    )
    payload["valuation"]["downside"].update(
        terminal_value_per_share_yen=0, cash_distribution_per_share_yen=0
    )
    comparison = calculate(CalculationInput.model_validate(payload))["price_comparison_numbers"]
    assert comparison["hypothetical_outlay_yen"] == "999.999"
    assert Decimal(comparison["base"]["investment_total_value_yen"]) == Decimal(1101)
    assert Decimal(comparison["base"]["profit_loss_yen"]) == Decimal("101.001")
    assert Decimal(comparison["downside"]["profit_loss_yen"]) == Decimal("-999.999")
    assert comparison["downside"]["annualized_return_pct"] == -100


@pytest.mark.parametrize("price", [0, -1, True, "bad", float("nan"), float("inf")])
def test_invalid_comparison_price_is_rejected(price):
    payload = inputs_payload()
    payload["price_comparison"] = {"price_yen": price}
    with pytest.raises(ValueError, match="price_yen"):
        calculate(CalculationInput.model_validate(payload))


@pytest.mark.parametrize("quantity", [0, -1, True, 1.5, "100", Decimal(100)])
def test_comparison_quantity_is_an_explicit_positive_integer(quantity):
    payload = inputs_payload()
    payload["price_comparison"] = {"price_yen": 1000, "hypothetical_quantity": quantity}
    with pytest.raises(ValueError, match="hypothetical_quantity"):
        calculate(CalculationInput.model_validate(payload))


@pytest.mark.parametrize("valuation", [None, "unresolved"])
def test_comparison_requires_projections_without_creating_or_adopting_them(valuation):
    payload = inputs_payload()
    payload["price_comparison"] = {"price_yen": 1000}
    payload["valuation"] = (
        None
        if valuation is None
        else {
            "status": "unresolved",
            "market_price_fact_id": None,
            "horizon_months": None,
            "required_annual_return_pct": None,
            "base": None,
            "downside": None,
            "unresolved_reason": "未採択",
        }
    )
    with pytest.raises(ValueError, match="price comparison requires a resolved valuation"):
        calculate(CalculationInput.model_validate(payload))


def test_comparison_does_not_replace_an_invalid_observed_price_basis():
    payload = inputs_payload()
    payload["input_snapshot"]["facts"][0]["price_basis"] = "last_close_adjusted"
    payload["price_comparison"] = {"price_yen": 1000}
    with pytest.raises(ValueError, match="numeric unadjusted market_price"):
        calculate(CalculationInput.model_validate(payload))


@pytest.mark.parametrize("with_waiting", [False, True], ids=["comparison", "waiting"])
def test_cli_comparison_does_not_change_input_or_create_files(tmp_path, capsys, with_waiting):
    payload = _waiting_input() if with_waiting else inputs_payload()
    if not with_waiting:
        payload["price_comparison"] = {"price_yen": 900, "hypothetical_quantity": 100}
    path = tmp_path / "inputs.json"
    path.write_text(json.dumps(payload))
    before = path.read_bytes()
    paths_before = set(tmp_path.rglob("*"))
    assert main([str(path)]) == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    result = json.loads(captured.out)
    assert result["projection_numbers"]["price_yen"] == (100 if with_waiting else 1000)
    assert result["price_comparison_numbers"]["hypothetical_outlay_yen"] == (
        "19000" if with_waiting else "90000"
    )
    assert ("waiting_paths" in result) == with_waiting
    assert path.read_bytes() == before
    assert set(tmp_path.rglob("*")) == paths_before

    price_source = next(
        source for source in payload["input_snapshot"]["sources"] if source["source_id"] == "price"
    )
    price_source["ticker"] = "9876"
    path.write_text(json.dumps(payload))
    mismatched = path.read_bytes()
    assert main([str(path)]) == 2
    rejected = capsys.readouterr()
    assert rejected.out == ""
    assert rejected.err == "error: valuation price source ticker mismatch\n"
    assert path.read_bytes() == mismatched
    assert set(tmp_path.rglob("*")) == paths_before


@pytest.mark.parametrize(
    ("numerator_unit", "denominator_unit", "unit", "value"),
    [
        ("JPY", "shares", "JPY_per_share", 1204),
        ("JPY", "JPY", "ratio", 1204),
        ("shares", "shares", "ratio", 1204),
    ],
)
def test_existing_ratio_units(numerator_unit, denominator_unit, unit, value):
    result = calculate(
        CalculationInput.model_validate(
            inputs_payload(
                numerator=1204000000,
                denominator=1000000,
                numerator_unit=numerator_unit,
                denominator_unit=denominator_unit,
            )
        )
    )
    assert result["derived"]["metrics"][0]["unit"] == unit
    assert result["derived"]["metrics"][0]["value"] == value


def test_ratio_uses_the_same_identifiers_as_its_facts():
    payload = inputs_payload(numerator=300, denominator=3, denominator_unit="shares")
    metric = payload["derived"]["metrics"][0]
    metric["input_fact_ids"] = [" numerator ", "denominator"]
    result = calculate(CalculationInput.model_validate(payload))["derived"]["metrics"][0]
    assert result["input_fact_ids"] == ["numerator", "denominator"]
    assert result["value"] == 100


@pytest.mark.parametrize("value", [True, "3", float("nan"), float("inf"), 10**31])
def test_invalid_ratio_fact_values(value):
    with pytest.raises(ValueError, match=r"numeric|validation error"):
        calculate(CalculationInput.model_validate(inputs_payload(numerator=value)))


@pytest.mark.parametrize(
    "fault",
    [
        "zero",
        "missing",
        "unit",
        "duplicate_fact",
        "duplicate_metric",
        "duplicate_normalized_metric",
        "value",
        "formula",
        "ratio_overflow",
    ],
)
def test_invalid_ratio_definition_does_not_emit_partial_output(tmp_path, capsys, fault):
    payload = inputs_payload()
    metric = payload["derived"]["metrics"][0]
    if fault == "zero":
        payload["input_snapshot"]["facts"][-1]["value"] = 0
    elif fault == "missing":
        metric["input_fact_ids"][1] = "missing"
    elif fault == "unit":
        metric["unit"] = "percent"
    elif fault == "duplicate_fact":
        payload["input_snapshot"]["facts"].append(deepcopy(payload["input_snapshot"]["facts"][0]))
    elif fault == "duplicate_metric":
        payload["derived"]["metrics"].append(deepcopy(metric))
    elif fault == "duplicate_normalized_metric":
        payload["derived"]["metrics"].append({**metric, "metric_id": " ratio "})
    elif fault == "ratio_overflow":
        payload["input_snapshot"]["facts"][-1]["value"] = 1e-310
    else:
        metric[fault] = 1 if fault == "value" else "eval"
    path = tmp_path / "inputs.json"
    path.write_text(json.dumps(payload))
    assert main([str(path)]) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.startswith("error: ")


@pytest.mark.parametrize(
    "fault", ["missing", "unit", "adjusted", "zero", "negative", "bool", "string", "non_price"]
)
def test_invalid_projection_price(fault):
    payload = inputs_payload()
    price = payload["input_snapshot"]["facts"][0]
    if fault == "missing":
        payload["valuation"]["market_price_fact_id"] = "missing"
    elif fault == "unit":
        price["unit"] = "JPY"
    elif fault == "adjusted":
        price["price_basis"] = "last_close_adjusted"
    elif fault == "non_price":
        payload["valuation"]["market_price_fact_id"] = "numerator"
    else:
        price["value"] = {"zero": 0, "negative": -1, "bool": True, "string": "1000"}[fault]
    with pytest.raises(ValueError, match=r"price|positive"):
        calculate(CalculationInput.model_validate(payload))


@pytest.mark.parametrize("unresolved", [False, True])
def test_missing_valuation_has_no_manufactured_projection(unresolved):
    payload = inputs_payload()
    payload["input_snapshot"]["facts"] = payload["input_snapshot"]["facts"][1:]
    payload["valuation"] = (
        dict(
            status="unresolved",
            market_price_fact_id=None,
            horizon_months=None,
            required_annual_return_pct=None,
            base=None,
            downside=None,
            unresolved_reason="期間・価値未確定",
        )
        if unresolved
        else None
    )
    result = calculate(CalculationInput.model_validate(payload))
    assert result["projection_numbers"] is None
    assert "recalculated_projections" not in result
    assert result["derived"]["metrics"][0]["value"] == 0.3333333333333333


def test_cli_rejects_ambiguous_ratio_document_without_output(tmp_path, capsys):
    raw = json.dumps(inputs_payload(numerator=120, denominator=3), ensure_ascii=False)
    original = '"fact_id": "numerator", "fact_kind": "other", "value": 120'
    assert raw.count(original) == 1
    contradictory = raw.replace(original, original + ', "value": 360')
    path = tmp_path / "ratio.yaml"
    path.write_text(contradictory, encoding="utf-8")
    before = path.read_bytes()
    assert workspace_cli.main(["calculate", str(path)]) == 2
    result = capsys.readouterr()
    assert result.out == ""
    assert "invalid calculation inputs YAML" in result.err
    assert "360" not in result.err
    assert path.read_bytes() == before

    path.write_text(raw, encoding="utf-8")
    assert workspace_cli.main(["calculate", str(path)]) == 0
    assert json.loads(capsys.readouterr().out)["derived"]["metrics"][0]["value"] == 40.0


def test_calculation_does_not_return_authored_inputs_as_independent_review():
    inputs = fixture_inputs(as_of="2026-09-07", quote_as_of="2026-09-04")
    result = calculate(CalculationInput.model_validate(inputs))
    assert "valuation" not in result
    assert "recalculated_projections" not in result
    assert result["projection_numbers"]["base"]["total_value_yen"] > 0
