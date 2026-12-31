import json
from dataclasses import asdict, replace
from datetime import UTC, date, datetime, timedelta

import pytest

from baibai_engine.machine_analysis.models.company_financials.earnings import (
    earnings_price,
    read_earnings_price,
)
from baibai_engine.machine_analysis.models.company_financials.metrics.financial_snapshot import (
    build_financial_snapshot,
)
from baibai_engine.machine_analysis.models.company_financials.metrics.models import TTMRules
from baibai_engine.machine_analysis.observations.financials.capital_action_pdf import (
    CapitalAction,
    CompletedOrdinaryIssueDelta,
    CompletedOrdinaryTreasuryPurchase,
)
from baibai_engine.machine_analysis.observations.financials.jquants_models import (
    JQuantsFinancialSummary,
)
from baibai_engine.machine_analysis.observations.prices.price_models import PriceBar
from baibai_engine.primitives.json import canonical_json

ASOF = date(2026, 8, 31)
RULES = TTMRules(
    full_year_min_days=330,
    full_year_max_days=370,
    period_length_tolerance_ratio=0.1,
    period_end_tolerance_days=45,
)


def annual(profit=100.0, basis="Consolidated"):
    return JQuantsFinancialSummary(
        ticker="1001",
        disclosed_at=date(2026, 5, 15),
        disclosed_time="15:30:00",
        fiscal_period="FY",
        fiscal_year_end=date(2026, 3, 31),
        period_start=date(2025, 4, 1),
        period_end=date(2026, 3, 31),
        document_type=f"FYFinancialStatements_{basis}_JP",
        disclosure_number="fy-2026",
        profit=profit,
        sales=1000.0,
        shares_outstanding=100.0,
        treasury_shares=20.0,
    )


def observation(rows):
    return earnings_price(
        rows,
        adjusted_price=PriceBar(ASOF, 10.0, None),
        adjustment_events=(),
        as_of=ASOF,
        ttm_rules=RULES,
    )


def test_completed_post_period_share_conversion_does_not_reuse_old_treasury():
    action = CapitalAction(
        ticker="1001",
        issued_shares=130,
        effective_date=date(2026, 7, 1),
        received_at=datetime(2026, 7, 2, tzinfo=UTC),
        source_url="https://example.invalid",
        source_sha256="a" * 64,
        disclosure_number="synthetic",
        description="completed",
    )
    result = earnings_price(
        [annual()],
        adjusted_price=PriceBar(ASOF, 10.0, None),
        adjustment_events=(),
        as_of=ASOF,
        ttm_rules=RULES,
        capital_actions=[action],
    )
    assert result.profit_ttm_yen == 100.0
    assert result.market_cap_yen is None
    assert result.earnings_yield is None
    assert result.unavailable_reason == "indeterminate_treasury_after_capital_action"
    snapshot = build_financial_snapshot(
        10.0,
        [annual()],
        None,
        RULES,
        adjustment_events=(),
        asof_date=ASOF,
        capital_actions=[action],
    )
    assert snapshot.shares_outstanding is None
    assert snapshot.shares_ex_treasury is None
    assert snapshot.market_cap is None


def test_late_completion_publication_cannot_be_reused_before_disclosure():
    action = CapitalAction(
        ticker="1001",
        issued_shares=130,
        effective_date=date(2026, 7, 1),
        received_at=datetime(2026, 11, 12, tzinfo=UTC),
        source_url="https://example.invalid",
        source_sha256="a" * 64,
        disclosure_number="synthetic",
        description="completed_post_period_common_share_conversion_total",
        published_on=date(2026, 9, 10),
    )
    with pytest.raises(ValueError, match="after the model as-of"):
        earnings_price(
            [annual()],
            adjusted_price=PriceBar(ASOF, 10.0, None),
            adjustment_events=(),
            as_of=ASOF,
            ttm_rules=RULES,
            capital_actions=[action],
        )
    with pytest.raises(ValueError, match="after the model as-of"):
        build_financial_snapshot(
            10.0,
            [annual()],
            None,
            RULES,
            adjustment_events=(),
            asof_date=ASOF,
            capital_actions=[action],
        )


def test_later_financial_period_with_complete_capital_resolves_event():
    action = CapitalAction(
        ticker="1001",
        issued_shares=130,
        effective_date=date(2026, 7, 1),
        received_at=datetime(2026, 7, 2, tzinfo=UTC),
        source_url="https://example.invalid",
        source_sha256="a" * 64,
        disclosure_number="synthetic",
        description="completed",
    )
    later = replace(
        annual(),
        period_end=date(2026, 7, 31),
        disclosed_at=date(2026, 8, 15),
        shares_outstanding=130,
        treasury_shares=22,
    )
    result = earnings_price(
        [later],
        adjusted_price=PriceBar(ASOF, 10.0, None),
        adjustment_events=(),
        as_of=ASOF,
        ttm_rules=RULES,
        capital_actions=[action],
    )
    assert result.market_cap_yen == 1080


def test_same_day_capital_event_must_match_reported_share_total():
    action = CapitalAction(
        ticker="1001",
        issued_shares=130,
        effective_date=date(2026, 3, 31),
        received_at=datetime(2026, 4, 1, tzinfo=UTC),
        source_url="https://example.invalid",
        source_sha256="a" * 64,
        disclosure_number="synthetic",
        description="completed",
    )
    result = earnings_price(
        [annual()],
        adjusted_price=PriceBar(ASOF, 10.0, None),
        adjustment_events=(),
        as_of=ASOF,
        ttm_rules=RULES,
        capital_actions=[action],
    )
    assert result.market_cap_yen is None
    assert result.unavailable_reason == "indeterminate_treasury_after_capital_action"


@pytest.mark.parametrize("profit", [-100.0, 0.0, 100.0])
@pytest.mark.parametrize("basis", ["Consolidated", "NonConsolidated"])
def test_signed_profit_and_standalone_companies_remain_representable(profit, basis):
    result = observation([annual(profit, basis)])
    assert result.profit_ttm_yen == profit
    assert result.market_cap_yen == 800.0
    assert result.earnings_yield == profit / 800.0
    assert result.unavailable_reason is None
    assert result.statement_basis == basis.lower()
    assert result.profit_components[0].disclosure_number == "fy-2026"
    assert result.profit_components[0].disclosed_time == "15:30:00"
    assert result.profit_period == (date(2025, 4, 1), date(2026, 3, 31))


def test_unknown_statement_basis_keeps_amount_without_claiming_comparable_yield():
    result = observation([replace(annual(), document_type=None)])
    assert result.profit_ttm_yen == 100.0
    assert result.earnings_yield is None
    assert result.unavailable_reason == "unknown_statement_basis"
    assert result.accounting_standard is None
    saved = json.loads(canonical_json(asdict(result)))
    assert read_earnings_price(saved) == result
    assert canonical_json(saved) == canonical_json(asdict(result))


def test_equal_profit_does_not_resolve_conflicting_statement_bases():
    group = annual()
    standalone = replace(annual(basis="NonConsolidated"), disclosure_number="standalone-same-time")
    first = observation([group, standalone])
    second = observation([standalone, group])
    assert first == second
    assert first.earnings_yield is second.earnings_yield is None
    assert first.unavailable_reason == second.unavailable_reason == "conflicting_statement_basis"


def test_forecast_only_document_does_not_invalidate_actual_statement_basis():
    forecast = replace(
        annual(),
        disclosed_at=date(2026, 8, 1),
        document_type="EarnForecastRevision",
        disclosure_number="forecast-only",
        profit=None,
        sales=None,
        shares_outstanding=None,
        treasury_shares=None,
        forecast_profit=900.0,
    )
    result = observation([annual(), forecast])
    assert result.profit_ttm_yen == 100.0
    assert result.earnings_yield == 0.125
    assert result.unavailable_reason is None


def test_same_time_actual_dividend_notice_keeps_statement_profit_and_yield():
    statement = annual()
    dividend = replace(
        statement,
        disclosure_number="same-time-dividend",
        document_type="DividendForecastRevision",
        profit=None,
        sales=None,
        shares_outstanding=None,
        treasury_shares=None,
        dps_actual_annual=5.0,
    )
    result = observation([statement, dividend])
    assert result.profit_ttm_yen == 100.0
    assert result.earnings_yield == 0.125


def test_latest_quarter_missing_profit_does_not_revive_old_full_year():
    current = replace(
        annual(),
        disclosed_at=date(2026, 8, 10),
        fiscal_period="1Q",
        fiscal_year_end=date(2027, 3, 31),
        period_start=date(2026, 4, 1),
        period_end=date(2026, 6, 30),
        profit=None,
        sales=300.0,
        disclosure_number="q1-2027",
    )
    result = observation([annual(), current])
    assert result.profit_ttm_yen is None
    assert result.earnings_yield is None
    assert result.unavailable_reason == "unavailable_annual_profit"


def test_ttm_keeps_actual_operands_instead_of_adding_reported_eps():
    prior = replace(
        annual(),
        disclosed_at=date(2025, 8, 10),
        fiscal_period="1Q",
        period_end=date(2025, 6, 30),
        profit=20.0,
        cumulative_eps=999.0,
        disclosure_number="q1-2026",
    )
    current = replace(
        prior,
        disclosed_at=date(2026, 8, 10),
        fiscal_year_end=date(2027, 3, 31),
        period_start=date(2026, 4, 1),
        period_end=date(2026, 6, 30),
        profit=40.0,
        cumulative_eps=-999.0,
        disclosure_number="q1-2027",
    )
    result = observation([prior, annual(), current])
    assert result.profit_ttm_yen == 120.0
    assert result.earnings_yield == 0.15
    assert [(part.coefficient, part.amount_yen) for part in result.profit_components] == [
        (1, 40.0),
        (1, 100.0),
        (-1, 20.0),
    ]
    assert result.profit_period == (date(2025, 7, 1), date(2026, 6, 30))
    saved = json.loads(canonical_json(asdict(result)))
    restored = read_earnings_price(saved)
    assert restored == result
    assert restored.profit_period == result.profit_period
    assert "profit_period" not in asdict(restored)
    assert canonical_json(asdict(restored)) == canonical_json(saved)


def test_accounting_transition_keeps_price_and_shares_without_a_false_ttm_yield():
    prior = replace(
        annual(20.0),
        fiscal_period="1Q",
        disclosed_at=date(2025, 8, 10),
        period_end=date(2025, 6, 30),
        disclosure_number="prior-q1",
    )
    current = replace(
        prior,
        disclosed_at=date(2026, 8, 10),
        fiscal_year_end=date(2027, 3, 31),
        period_start=date(2026, 4, 1),
        period_end=date(2026, 6, 30),
        document_type="1QFinancialStatements_Consolidated_IFRS",
        disclosure_number="current-q1",
        profit=40.0,
    )
    result = observation([prior, annual(), current])
    assert result.market_cap_yen == 800.0
    assert result.shares_ex_treasury == 80.0
    assert result.profit_ttm_yen is None
    assert result.earnings_yield is None


@pytest.mark.parametrize(
    ("shape", "expected"),
    [
        ("empty", (None, None)),
        ("missing_start", (None, date(2026, 3, 31))),
        ("two_positive", (None, None)),
        ("missing_positive_end", (None, None)),
        ("missing_negative_end", (None, None)),
    ],
)
def test_profit_period_does_not_invent_missing_component_dates(shape, expected):
    result = observation([annual()])
    part = result.profit_components[0]
    components = {
        "empty": (),
        "missing_start": (replace(part, period_start=None),),
        "two_positive": (part, part),
        "missing_positive_end": (
            part,
            replace(part, period_end=None),
            replace(part, coefficient=-1),
        ),
        "missing_negative_end": (part, part, replace(part, coefficient=-1, period_end=None)),
    }[shape]
    assert replace(result, profit_components=components).profit_period == expected


def test_missing_treasury_shares_is_not_assumed_zero():
    result = observation([replace(annual(), treasury_shares=None)])
    assert result.market_cap_yen is None
    assert result.earnings_yield is None
    assert result.profit_ttm_yen == 100.0


def test_future_disclosure_does_not_enter_fixed_asof():
    future = replace(annual(900.0), disclosed_at=date(2026, 9, 1))
    assert observation([annual(), future]) == observation([annual()])


def test_eleven_month_fiscal_year_is_not_an_annual_profit_observation():
    short_year = replace(annual(), period_end=date(2026, 2, 28), fiscal_year_end=date(2026, 2, 28))
    result = observation([short_year])
    assert result.profit_ttm_yen is None
    assert result.earnings_yield is None


def test_fiscal_year_change_cannot_make_eleven_months_into_ttm():
    prior_half = replace(
        annual(),
        period_end=date(2025, 9, 30),
        disclosed_at=date(2025, 11, 15),
        fiscal_period="2Q",
        profit=20.0,
    )
    short_year = replace(annual(), period_end=date(2026, 2, 28), fiscal_year_end=date(2026, 2, 28))
    current_half = replace(
        annual(),
        period_start=date(2026, 3, 1),
        period_end=date(2026, 8, 31),
        fiscal_year_end=date(2027, 2, 28),
        disclosed_at=date(2026, 10, 15),
        fiscal_period="2Q",
        profit=40.0,
    )
    result = earnings_price(
        [prior_half, short_year, current_half],
        adjusted_price=PriceBar(date(2026, 10, 23), 10.0, None),
        adjustment_events=(),
        as_of=date(2026, 10, 23),
        ttm_rules=RULES,
    )
    assert result.profit_ttm_yen is None
    assert result.earnings_yield is None


def test_unknown_disclosure_time_is_preserved():
    result = observation([replace(annual(), disclosed_time=None)])
    assert result.profit_components[0].disclosed_time is None
    assert result.earnings_yield == 0.125


def test_native_accounting_flags_preserve_false_blank_missing_and_known_change():
    from baibai_engine.machine_analysis.observations.financials.financial_documents import (
        normalize_financial_summary,
    )

    raw = {
        "Code": "10010",
        "DiscDate": "2026-05-15",
        "DiscTime": "15:30:00",
        "DiscNo": "20260515000001",
        "DocType": "FYFinancialStatements_Consolidated_JP",
        "CurPerType": "FY",
        "CurPerSt": "2025-04-01",
        "CurPerEn": "2026-03-31",
        "CurFYSt": "2025-04-01",
        "CurFYEn": "2026-03-31",
        "NP": "100",
        "Sales": "1000",
        "ShOutFY": "100",
        "TrShFY": "20",
        "ChgNoASRev": "true",
        "ChgByASRev": "",
        "RetroRst": "false",
        "SigChgInC": "true",
        "MatChgSub": "",
    }
    row = normalize_financial_summary(raw)
    assert row is not None
    result = observation([row])
    assert result.profit_ttm_yen == 100
    assert result.earnings_yield == 0.125
    (disclosure,) = result.accounting_disclosures
    assert disclosure["flags"] == {
        "ChgByASRev": "",
        "ChgNoASRev": "true",
        "ChgAcEst": None,
        "RetroRst": "false",
        "SigChgInC": "true",
        "MatChgSub": "",
    }
    assert disclosure["disclosure_number"] == raw["DiscNo"]
    assert len(disclosure["document_payload_sha256"]) == 64
    assert read_earnings_price(json.loads(canonical_json(asdict(result)))) == result
    future = replace(row, disclosed_at=date(2026, 9, 1))
    assert observation([future]).accounting_disclosures == ()

    # TTM uses three different reporting periods. A false current flag must
    # not override the preceding FY change or an unknown prior-quarter flag.
    current = {
        **raw,
        "DiscNo": "20260812000001",
        "DiscDate": "2026-08-12",
        "DocType": "1QFinancialStatements_Consolidated_JP",
        "CurPerType": "1Q",
        "CurPerSt": "2026-04-01",
        "CurPerEn": "2026-06-30",
        "CurFYSt": "2026-04-01",
        "CurFYEn": "2027-03-31",
        "NP": "30",
        "SigChgInC": "false",
    }
    current.pop("MatChgSub")
    prior = {
        **current,
        "DiscNo": "20250812000001",
        "DiscDate": "2025-08-12",
        "CurPerSt": "2025-04-01",
        "CurPerEn": "2025-06-30",
        "CurFYSt": "2025-04-01",
        "CurFYEn": "2026-03-31",
        "NP": "20",
        "SigChgInC": "",
        "MatChgSub": "true",
    }
    q1, old_q1 = normalize_financial_summary(current), normalize_financial_summary(prior)
    assert q1 is not None
    assert old_q1 is not None
    ttm = observation([row, q1, old_q1])
    assert ttm.profit_ttm_yen == 110
    notices = {item["disclosure_number"]: item for item in ttm.accounting_disclosures}
    for source, value, scope in ((raw, "true", ""), (current, "false", None), (prior, "", "true")):
        item = notices[source["DiscNo"]]
        assert (item["period_start"], item["period_end"]) == (
            source["CurPerSt"],
            source["CurPerEn"],
        )
        assert (item["flags"]["SigChgInC"], item["flags"]["MatChgSub"]) == (value, scope)


def test_conflicting_completed_totals_do_not_select_a_share_denominator():
    event = CapitalAction(
        ticker="1001",
        issued_shares=130,
        effective_date=date(2026, 7, 1),
        received_at=datetime(2026, 8, 1, tzinfo=UTC),
        source_url="https://example.invalid",
        source_sha256="a" * 64,
        disclosure_number="synthetic",
        description="completed",
        published_on=date(2026, 7, 15),
    )
    result = earnings_price(
        [annual()],
        adjusted_price=PriceBar(ASOF, 10.0, None),
        adjustment_events=(),
        as_of=ASOF,
        ttm_rules=RULES,
        capital_actions=[event, replace(event, issued_shares=140)],
    )
    assert result.unavailable_reason == "conflicting_capital_actions"
    assert result.market_cap_yen is None
    assert result.shares_ex_treasury is None


ISSUE_DELTA = CompletedOrdinaryIssueDelta(
    ticker="1001",
    issued_shares_delta=30,
    source_period_end=date(2026, 3, 31),
    paid_on=date(2026, 7, 1),
    published_on=date(2026, 7, 2),
    received_at=datetime(2026, 7, 3, tzinfo=UTC),
    source_url="https://example.invalid/issue.pdf",
    source_sha256="c" * 64,
    disclosure_number="synthetic-issue",
)


@pytest.mark.parametrize("period_end", [date(2026, 3, 31), date(2026, 7, 1), date(2026, 7, 31)])
def test_completed_issue_delta_blocks_only_strictly_older_capital_pair(period_end):
    row = replace(annual(), period_end=period_end)
    actions = [ISSUE_DELTA, replace(ISSUE_DELTA, source_sha256="d" * 64)]
    result = earnings_price(
        [row],
        adjusted_price=PriceBar(ASOF, 10.0, None),
        adjustment_events=(),
        as_of=ASOF,
        ttm_rules=RULES,
        capital_actions=actions,
    )
    snapshot = build_financial_snapshot(
        10.0, [row], None, RULES, adjustment_events=(), asof_date=ASOF, capital_actions=actions
    )
    control = observation([row])
    assert result.profit_ttm_yen == control.profit_ttm_yen
    if period_end < ISSUE_DELTA.paid_on:
        assert result.market_cap_yen is None
        assert snapshot.market_cap is None
        assert result.shares_ex_treasury is snapshot.shares_ex_treasury is None
        assert (
            result.unavailable_reason
            == snapshot.capital_basis_failure_reason
            == "indeterminate_treasury_after_capital_action"
        )
    else:
        assert result.market_cap_yen == snapshot.market_cap == control.market_cap_yen == 800
        assert result.shares_ex_treasury == snapshot.shares_ex_treasury == 80
        assert snapshot.capital_basis_failure_reason is None


def test_delta_never_participates_in_same_day_total_conflict():
    total = CapitalAction(
        ticker="1001",
        issued_shares=130,
        effective_date=ISSUE_DELTA.paid_on,
        received_at=ISSUE_DELTA.received_at,
        source_url="https://example.invalid/total.pdf",
        source_sha256="e" * 64,
        disclosure_number="other-total",
        description="completed",
    )
    for actions, reason in [
        ([total, ISSUE_DELTA], "indeterminate_treasury_after_capital_action"),
        ([total, ISSUE_DELTA, replace(total, issued_shares=140)], "conflicting_capital_actions"),
    ]:
        result = earnings_price(
            [annual()],
            adjusted_price=PriceBar(ASOF, 10.0, None),
            adjustment_events=(),
            as_of=ASOF,
            ttm_rules=RULES,
            capital_actions=actions,
        )
        assert result.market_cap_yen is None
        assert result.unavailable_reason == reason
    # The same-day measured pair must still match a separately reported total.
    row = replace(annual(), period_end=ISSUE_DELTA.paid_on, shares_outstanding=130)
    result = earnings_price(
        [row],
        adjusted_price=PriceBar(ASOF, 10.0, None),
        adjustment_events=(),
        as_of=ASOF,
        ttm_rules=RULES,
        capital_actions=[total, ISSUE_DELTA],
    )
    assert result.market_cap_yen == 1100


PURCHASE = CompletedOrdinaryTreasuryPurchase(
    ticker="1001",
    purchased_on=date(2026, 7, 1),
    documented_on=date(2026, 7, 1),
    ordinary_shares_purchased=5,
    reported_unit_price_yen=10,
    reported_consideration_amount=50,
    reported_consideration_unit="円",
    received_at=datetime(2026, 7, 3, tzinfo=UTC),
    source_url="https://example.invalid/buyback.pdf",
    source_sha256="c" * 64,
    disclosure_number="synthetic-purchase",
)


@pytest.mark.parametrize("period_end", [date(2026, 3, 31), date(2026, 7, 1), date(2026, 7, 31)])
def test_treasury_purchase_preserves_dated_book_and_only_blocks_old_denominator(period_end):
    row = replace(
        annual(),
        period_end=period_end,
        period_start=period_end.replace(year=period_end.year - 1) + timedelta(days=1),
        fiscal_year_end=period_end,
        disclosed_at=date(2026, 8, 15),
        treasury_shares=22.0,
        operating_profit=200.0,
        bps=10.0,
    )
    control = build_financial_snapshot(
        10.0, [row], None, RULES, adjustment_events=(), asof_date=ASOF
    )
    result = earnings_price(
        [row],
        adjusted_price=PriceBar(ASOF, 10.0, None),
        adjustment_events=(),
        as_of=ASOF,
        ttm_rules=RULES,
        capital_actions=[PURCHASE, replace(PURCHASE, source_sha256="d" * 64)],
    )
    snapshot = build_financial_snapshot(
        10.0, [row], None, RULES, adjustment_events=(), asof_date=ASOF, capital_actions=[PURCHASE]
    )
    assert result.profit_ttm_yen == observation([row]).profit_ttm_yen
    assert result.price_yen == 10
    assert result.stock_exchange_effective_on is None
    assert result.consolidation_scope_boundary_on is None
    assert snapshot.book_equity == control.book_equity
    assert snapshot.book_equity is not None
    assert snapshot.book_equity["amount_yen"] == 780
    assert snapshot.sales_ttm == control.sales_ttm
    assert snapshot.operating_profit_ttm == control.operating_profit_ttm
    if period_end < PURCHASE.purchased_on:
        assert result.market_cap_yen is snapshot.market_cap is None
        assert snapshot.shares_ex_treasury is result.shares_ex_treasury is None
        assert snapshot.pbr is snapshot.per_trailing is None
        assert result.unavailable_reason == "indeterminate_treasury_after_capital_action"
    else:
        # The reported pair, not purchase delta + earlier treasury, is the basis.
        assert result.shares_ex_treasury == snapshot.shares_ex_treasury == 78
        assert snapshot.market_cap == result.market_cap_yen == 780
        assert result.unavailable_reason is None
