"""薄い全社観測に使う入力と、個社を選んでから読む事実を区別する。"""

from copy import deepcopy

import pytest
from tests.engine.machine_analysis.screening.test_economic_path_inputs import (
    metadata,
    models,
    payloads,
)
from tests.helpers.discovery_source_examples import BOOK, CASH_FLOW, FORECAST, NOTICE

from baibai_engine.machine_analysis.screening.policies.discovery import project_discovery_row


def read(data):
    return project_discovery_row("1234", models=models(data), metadata=metadata())


def test_book_source_and_path_value_remain_distinct_from_raw_balance_and_forecast():
    data = payloads()
    financial = data["company_financials"]["financial"]
    financial.update(
        book_equity=deepcopy(BOOK),
        same_state_equity_yen=1000.0,
        edinet_reported_balances={"net_assets": 2000.0},
    )
    row = read(data)
    assert row["book_equity"] == {
        "amount_yen": 20000.0,
        "method": "bps_times_current_shares",
        "measurement_date": "2025-06-30",
        "statement_basis": "consolidated",
        "disclosed_at": "2025-08-12",
    }
    capital = next(p for p in row["coordinates"] if p["path_id"] == "capital_productivity")
    assert (capital["price_value"], capital["business_value"]) == (2.0, 0.05)
    # Unequal source amounts and later cash/profit/notice must not replace that coordinate.
    financial.update(**CASH_FLOW, **FORECAST, accounting_change_context=NOTICE)
    before = deepcopy(data)
    assert read(data) == row
    assert data == before
    for amount in (None, 0, -20):
        financial["book_equity"]["amount_yen"] = amount
        assert read(data)["book_equity"] == {**row["book_equity"], "amount_yen": amount}
    del financial["book_equity"]
    assert read(data)["book_equity"] is None


@pytest.mark.parametrize("profit_basis", ["consolidated", "nonconsolidated"])
def test_capital_productivity_does_not_mix_known_profit_and_book_scopes(profit_basis):
    data = payloads()
    company = data["company_financials"]
    company["earnings_price"]["statement_basis"] = profit_basis
    book = company["financial"]["book_equity"] = {**BOOK, "statement_basis": profit_basis}
    aligned = read(data)
    path_id = "capital_productivity"
    other_paths = [p for p in aligned["coordinates"] if p["path_id"] != path_id]
    capital = next(p for p in aligned["coordinates"] if p["path_id"] == path_id)
    assert (capital["price_value"], capital["business_value"]) == (2.0, 0.05)

    other_basis = "nonconsolidated" if profit_basis == "consolidated" else "consolidated"
    book["statement_basis"] = other_basis
    mixed = read(data)
    assert mixed["coordinates"] == other_paths
    assert path_id not in mixed["matched_paths"]["financial"]
    assert mixed["book_equity"]["statement_basis"] == book["statement_basis"]
    assert (company["financial"]["pbr"], company["earnings_price"]["earnings_yield"]) == (0.5, 0.1)

    book["statement_basis"] = "primary_unknown"
    assert read(data)["coordinates"] == aligned["coordinates"]


@pytest.mark.parametrize(
    ("fields", "adjustments", "expected"),
    [
        ({}, {}, None),
        ({"capital_action_evidence": None}, {}, (None, None)),
        ({"capital_action_evidence": []}, {}, (0, None)),
        ({}, {"share_basis_adjustments": []}, (None, 0)),
        (
            {
                "capital_action_evidence": [{"issued_shares": 80, "effective_date": "2026-11-20"}]
                * 2
            },
            {"share_basis_adjustments": []},
            (2, 0),
        ),
    ],
)
def test_action_observation_counts_are_not_inferred_share_or_right_evidence(
    fields, adjustments, expected
):
    data = payloads()
    financial = data["company_financials"]
    financial["earnings_price"].pop("share_basis_adjustments", None)
    baseline = read(data)
    financial.update(fields)
    financial["earnings_price"].update(adjustments)
    result = read(data)
    assert result == {
        **baseline,
        "capital_action": (
            None
            if expected is None
            else {"observations": expected[0], "share_basis_adjustments": expected[1]}
        ),
    }


@pytest.mark.parametrize(
    ("basis", "price_day", "ready"),
    [
        ("price_adjusted_close", "2026-11-13", True),
        ("raw_close", "2026-11-13", False),
        (None, "2026-11-13", False),
        ("price_adjusted_close", "2026-11-12", False),
    ],
)
def test_index_requires_the_market_price_own_basis_and_session(basis, price_day, ready):
    from tests.helpers.technical_discovery import _metadata, _models

    from baibai_engine.machine_analysis.screening.policies.discovery import evaluate_discovery_rows

    meta, source = _metadata(), _models()
    market = next(model for model in source if model.model_id == "market_context")
    market.payload["price"].update(close=110.0, resolved_date=price_day, price_basis=basis)
    row = project_discovery_row("1234", models=source, metadata=meta)
    # Keep the observed value and its stated basis even when unusable as an adjusted close.
    assert (row["price"], row["price_date"], row["basis"]) == (110.0, price_day, basis)
    assert row["price_ready"] is ready
    report = evaluate_discovery_rows(
        meta, tickers=("1234", "5678"), rows={"1234": row}
    ).price_inputs
    assert (report["universe_count"], report["valid_count"], report["invalid_count"]) == (
        2,
        int(ready),
        2 - int(ready),
    )


@pytest.mark.parametrize(
    ("price_day", "usable"),
    [("2025-12-30", True), ("2026-01-05", True), ("2026-01-06", False)],
)
def test_financial_paths_need_a_price_session_no_later_than_the_generation(price_day, usable):
    data = payloads()
    assert metadata().as_of.isoformat() == "2026-01-05"
    baseline = read(data)
    assert {c["path_id"] for c in baseline["coordinates"]} == {
        "earning_power",
        "business_expansion",
        "operating_recovery",
        "capital_productivity",
    }
    financials = data["company_financials"]
    financials["expected_price_date"] = financials["earnings_price"]["price_date"] = price_day
    row = read(data)
    assert row["coordinates"] == (baseline["coordinates"] if usable else [])
    assert row["matched_paths"]["financial"] == (
        baseline["matched_paths"]["financial"] if usable else []
    )
    assert row["financial_state"] == baseline["financial_state"]
    assert row["matched_paths"]["growth"] == baseline["matched_paths"]["growth"]
