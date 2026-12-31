"""低PBRの資本と低収益を、別時点・別帰属の額で説明しないための出典。"""

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta

import pytest
from tests.helpers.model_generation import fixture_plan

from baibai_engine.machine_analysis.generation.contracts import (
    GeneratedModel,
    GenerationMetadata,
    InputSnapshot,
)
from baibai_engine.machine_analysis.generation.financial_models import (
    generate_financial_and_price_models,
)
from baibai_engine.machine_analysis.models.company_financials.metrics.financial_snapshot import (
    build_financial_snapshot,
)
from baibai_engine.machine_analysis.models.company_financials.metrics.models import (
    DEFAULT_TTM_RULES,
)
from baibai_engine.machine_analysis.models.company_growth.models import InputRelease
from baibai_engine.machine_analysis.observations.financials.capital_action_pdf import CapitalAction
from baibai_engine.machine_analysis.observations.financials.edinet_models import EdinetMetricRecord
from baibai_engine.machine_analysis.observations.financials.financial_documents import (
    normalize_financial_summary,
)
from baibai_engine.machine_analysis.observations.financials.jquants_models import (
    JQuantsFinancialSummary,
)
from baibai_engine.machine_analysis.observations.prices.price_models import (
    JQuantsAdjustmentFactorEvent,
    PriceBar,
)
from baibai_engine.machine_analysis.screening.policies.discovery import project_discovery_row

AS_OF = date(2026, 11, 10)


def row(**changes):
    return replace(
        JQuantsFinancialSummary(
            ticker="1001",
            disclosed_at=date(2026, 8, 12),
            disclosed_time="15:30:00",
            disclosure_number="q1",
            document_type="1QFinancialStatements_Consolidated_JP",
            period_start=date(2026, 4, 1),
            period_end=date(2026, 6, 30),
            fiscal_year_end=date(2027, 3, 31),
            fiscal_period="1Q",
            shares_outstanding=100.0,
            treasury_shares=20.0,
            total_assets=4000.0,
            equity_to_asset_ratio=0.6,
            bps=30.0,
            equity=3500.0,
        ),
        **changes,
    )


def snapshot(*rows, edinet=None, capital_actions=(), adjustment_events=(), price=10.0, as_of=AS_OF):
    return build_financial_snapshot(
        price,
        rows,
        edinet,
        DEFAULT_TTM_RULES,
        adjustment_events=adjustment_events,
        asof_date=as_of,
        capital_actions=capital_actions,
    )


def test_book_records_the_selected_denominator_not_net_assets_or_edinet_scope():
    result = snapshot(
        row(), edinet=EdinetMetricRecord(ticker="1001", consolidation_basis="standalone")
    )
    assert result.pbr == pytest.approx(800.0 / 2400.0)
    assert result.book_equity == {
        "amount_yen": 2400.0,
        "method": "assets_times_equity_ratio",
        "measurement_date": date(2026, 6, 30),
        "statement_basis": "consolidated",
        "accounting_standard": "JP",
        "disclosure_number": "q1",
        "disclosed_at": date(2026, 8, 12),
        "disclosed_time": "15:30:00",
        "document_type": "1QFinancialStatements_Consolidated_JP",
        "operands": {"total_assets_yen": 4000.0, "equity_to_asset_ratio": 0.6},
    }
    assert result.consolidation_basis == "standalone"
    assert result.same_state_equity_source is None


@pytest.mark.parametrize(
    ("assets", "ratio", "retained"),
    [(2000.0, None, False), (None, 0.0, False), (None, 0.6, True), (None, None, True)],
)
def test_partial_correction_cannot_leave_a_superseded_book_pair(assets, ratio, retained):
    initial = row(bps=None)
    revised = replace(
        initial,
        disclosed_at=AS_OF,
        disclosure_number="q1-correction",
        total_assets=assets,
        equity_to_asset_ratio=ratio,
        cash_eq=120.0,
    )
    result = snapshot(revised, initial)
    assert result.cash_to_market_cap == 120 / 800
    if retained:
        assert result.book_equity["disclosure_number"] == "q1"
        assert result.pbr == pytest.approx(800 / 2400)
    else:
        assert result.same_state_equity_yen is None
        assert result.same_state_equity_source is None
        assert result.book_equity is None
        assert result.pbr is None
        direct = snapshot(initial, replace(revised, bps=25.0))
        assert direct.book_equity["method"] == "bps_times_reported_period_shares"
        assert direct.book_equity["disclosure_number"] == "q1-correction"
        assert direct.pbr == pytest.approx(800 / 2000)


def test_newer_forecast_does_not_redate_retained_book():
    forecast = JQuantsFinancialSummary(
        ticker="1001",
        disclosed_at=date(2026, 11, 10),
        disclosure_number="guidance",
        document_type="EarnForecastRevision",
        forecast_profit=50.0,
    )
    result = snapshot(row(), forecast)
    assert result.latest_financial_disclosure_date == date(2026, 11, 10)
    assert result.book_equity["disclosure_number"] == "q1"
    assert result.book_equity["measurement_date"] == date(2026, 6, 30)
    assert result.book_equity["disclosed_at"] == date(2026, 8, 12)


@pytest.mark.parametrize("total_assets", [None, 5000.0])
def test_missing_or_disagreeing_yen_route_exposes_bps_and_same_statement_shares(total_assets):
    result = snapshot(row(total_assets=total_assets))
    assert result.book_equity["amount_yen"] == 2400.0
    assert result.book_equity["method"] == "bps_times_reported_period_shares"
    assert result.book_equity["operands"] == {
        "bps_yen": 30.0,
        "shares_ex_treasury": 80.0,
        "share_measurement_date": date(2026, 6, 30),
        "share_unit_basis_as_of": AS_OF,
    }
    assert result.pbr == pytest.approx(800.0 / 2400.0)


def test_newer_bps_keeps_its_own_source_instead_of_old_same_state_equity():
    newer = row(
        disclosed_at=date(2026, 11, 10),
        disclosure_number="h1",
        period_end=date(2026, 9, 30),
        fiscal_period="2Q",
        bps=35.0,
        total_assets=None,
        equity_to_asset_ratio=None,
    )
    result = snapshot(row(), newer)
    assert result.same_state_equity_yen == 2400.0
    assert result.book_equity["amount_yen"] == 2800.0
    assert result.book_equity["method"] == "bps_times_reported_period_shares"
    assert result.book_equity["disclosure_number"] == "h1"
    assert result.book_equity["measurement_date"] == date(2026, 9, 30)
    assert result.same_state_equity_source["measurement_date"] == date(2026, 6, 30)
    assert result.same_state_equity_source["disclosure_number"] == "q1"


def test_missing_dates_are_not_inferred_from_disclosure_or_model_date():
    result = snapshot(row(period_start=None, period_end=None, document_type=None, bps=None))
    assert result.book_equity["measurement_date"] is None
    assert result.book_equity["statement_basis"] == "primary_unknown"
    assert result.book_equity["accounting_standard"] is None


def test_undated_bps_cannot_supply_a_dated_book():
    result = snapshot(row(period_start=None, period_end=None))
    assert result.market_cap == 800
    assert result.book_equity is None
    assert result.pbr is None
    assert result.same_state_equity_source["measurement_date"] is None


@pytest.mark.parametrize("bps", [None, -30.0, 0.0])
def test_missing_or_nonpositive_book_does_not_become_a_positive_asset_value(bps):
    result = snapshot(row(bps=bps, total_assets=None, equity_to_asset_ratio=None))
    assert result.pbr is None
    if bps is None:
        assert result.book_equity is None
    else:
        assert result.book_equity["amount_yen"] == bps * 80


COMPLETED_ISSUANCE = CapitalAction(
    ticker="1001",
    issued_shares=150,
    effective_date=date(2026, 9, 1),
    published_on=date(2026, 9, 1),
    received_at=datetime(2026, 9, 2, tzinfo=UTC),
    source_url="https://example.invalid/completed.pdf",
    source_sha256="a" * 64,
    disclosure_number="completed-issuance",
    description="completed",
)


def later_capital(**changes):
    return replace(
        row(
            disclosed_at=AS_OF,
            disclosure_number="h1-capital",
            period_end=date(2026, 9, 30),
            fiscal_period="2Q",
            shares_outstanding=150.0,
            treasury_shares=20.0,
            bps=None,
            total_assets=None,
            equity_to_asset_ratio=None,
        ),
        **changes,
    )


@pytest.mark.parametrize("bps", [0.0, -5.0])
def test_nonpositive_common_book_is_not_overruled_by_an_earlier_agreement(bps):
    current = later_capital(
        document_type="2QFinancialStatements_Consolidated_JP",
        bps=bps,
        total_assets=6000.0,
        equity_to_asset_ratio=0.3,
    )
    for result in (snapshot(current), snapshot(row(), current)):
        assert result.market_cap == 1300
        assert result.same_state_equity_yen == 1800
        assert result.book_equity["amount_yen"] == bps * 130
        assert result.book_equity["disclosure_number"] == "h1-capital"
        assert result.pbr is None


@pytest.mark.parametrize("disclosed_at", [date(2026, 8, 12), date(2026, 10, 10)])
def test_old_bps_cannot_create_new_book_after_completed_issuance(disclosed_at):
    old = row(total_assets=None, equity_to_asset_ratio=None, disclosed_at=disclosed_at)
    current = later_capital()
    result = snapshot(old, current, capital_actions=[COMPLETED_ISSUANCE])
    assert result.shares_ex_treasury == 130
    assert result.market_cap == 1300
    assert result.capital_basis_failure_reason is None
    assert result.book_equity is None
    assert result.pbr is None
    assert old.bps == 30
    assert old.period_end == date(2026, 6, 30)
    assert current.bps is None


@pytest.mark.parametrize("period_end", [date(2026, 9, 1), date(2026, 9, 30)])
def test_new_bps_on_or_after_completed_issuance_restores_book(period_end):
    result = snapshot(
        row(total_assets=None, equity_to_asset_ratio=None),
        later_capital(bps=40.0, period_end=period_end),
        capital_actions=[COMPLETED_ISSUANCE],
    )
    assert result.market_cap == 1300
    assert result.book_equity["amount_yen"] == 5200
    assert result.book_equity["measurement_date"] == period_end
    assert result.book_equity["disclosure_number"] == "h1-capital"
    assert result.pbr == 0.25


@pytest.mark.parametrize(
    ("kind", "factor", "event_shares", "expected"),
    [
        ("1", 0.5, 100, 1600),  # Split after the event: double current shares, not source shares.
        ("1", 0.5, 200, None),  # Same numeral as current gross, different units.
        ("2", 2.0, 100, 400),
        ("2", 2.0, 50, None),
        ("3", 0.8, 100, 800),  # A rights price adjustment is not a share conversion.
        (None, 0.5, 100, None),
    ],
)
def test_effective_day_capital_reconciles_before_adjusting_for_later_splits(
    kind, factor, event_shares, expected
):
    source = row(total_assets=None, equity_to_asset_ratio=None)
    action = replace(
        COMPLETED_ISSUANCE,
        effective_date=source.period_end,
        published_on=source.disclosed_at,
        issued_shares=event_shares,
    )
    models = generate_financial_and_price_models(
        ticker="1001",
        documents=(source,),
        adjusted_bars=(PriceBar(AS_OF, 10.0, None),),
        adjustment_events=(JQuantsAdjustmentFactorEvent("1001", date(2026, 9, 1), factor, kind),),
        trading_dates=tuple(AS_OF - timedelta(days=252 - index) for index in range(253)),
        expected_price_date=AS_OF,
        sector=None,
        as_of=AS_OF,
        input_release=InputRelease(release_id="synthetic", manifest_sha256="b" * 64),
        ttm_rules=DEFAULT_TTM_RULES,
        capital_actions=(action,),
    )
    payload = next(model.payload for model in models if model.model_id == "company_financials")
    financial = payload["financial"]
    assert financial["market_cap"] == expected
    assert payload["earnings_price"]["market_cap_yen"] == expected
    assert payload["capital_action_evidence"][0]["issued_shares"] == event_shares
    if expected is None:
        assert financial["book_equity"] is None
        assert financial["pbr"] is None
    else:
        assert financial["book_equity"]["amount_yen"] == 2400
        assert financial["pbr"] == pytest.approx(expected / 2400)


@pytest.mark.parametrize(("price", "bps"), [(10, 8), (15, 20), (10, 0), (10, -5)])
def test_bps_correction_replaces_an_old_agreement_even_if_yen_pair_is_repeated(price, bps):
    initial = later_capital(bps=13.85, total_assets=6000, equity_to_asset_ratio=0.3)
    corrected = replace(
        initial,
        disclosure_number="bps-correction",
        disclosed_time="16:00:00",
        bps=bps,
        total_assets=None,
        equity_to_asset_ratio=None,
    )
    repeated = replace(initial, disclosure_number="yen-repeat", disclosed_time="16:30:00", bps=None)
    for result in (
        snapshot(initial, corrected, repeated, price=price),
        snapshot(repeated, corrected, initial, price=price),
        snapshot(replace(initial, bps=None), corrected, repeated, price=price),
    ):
        assert result.market_cap == 130 * price
        assert result.same_state_equity_yen == 1800
        assert result.same_state_equity_source["disclosure_number"] == "yen-repeat"
        assert result.book_equity["amount_yen"] == 130 * bps
        assert result.book_equity["disclosure_number"] == "bps-correction"
        assert result.book_equity["method"] == "bps_times_reported_period_shares"
        if bps > 0:
            assert result.pbr == pytest.approx(price / bps)
        else:
            assert result.pbr is None


def test_earlier_period_does_not_certify_a_newer_bps_with_incomplete_equity_route():
    current = later_capital(bps=8)
    repeated = replace(
        current,
        disclosure_number="yen-only",
        disclosed_time="16:00:00",
        bps=None,
        total_assets=6000,
        equity_to_asset_ratio=0.3,
    )
    result = snapshot(row(), current, repeated)
    assert result.book_equity["disclosure_number"] == "h1-capital"
    assert result.book_equity["amount_yen"] == 1040
    assert result.pbr == 1.25
    assert result.same_state_equity_source["disclosure_number"] == "yen-only"


def test_stale_agreement_does_not_certify_changed_equity_until_complete_reconciliation():
    initial = later_capital(bps=13.85, total_assets=6000, equity_to_asset_ratio=0.3)
    changed = replace(
        initial,
        disclosure_number="assets-correction",
        disclosed_time="16:00:00",
        total_assets=5000,
        bps=None,
    )
    result = snapshot(initial, changed)
    assert result.same_state_equity_yen == 1500
    assert result.book_equity["disclosure_number"] == "h1-capital"
    assert result.book_equity["amount_yen"] == pytest.approx(13.85 * 130)
    reconciled = replace(
        changed,
        disclosure_number="complete-correction",
        disclosed_time="17:00:00",
        equity_to_asset_ratio=0.52,
        bps=20,
    )
    result = snapshot(initial, changed, reconciled)
    assert result.book_equity["method"] == "assets_times_equity_ratio"
    assert result.book_equity["disclosure_number"] == "complete-correction"
    assert result.book_equity["amount_yen"] == 2600
    assert result.pbr == 0.5


@pytest.mark.parametrize("correction_time", ["16:00:00", None])
def test_unresolved_same_day_bps_conflict_cannot_be_treated_as_an_omission(correction_time):
    original = row()
    correction = replace(
        original,
        disclosure_number="correction-a",
        disclosed_time="16:00:00",
        total_assets=None,
        equity_to_asset_ratio=None,
        bps=5,
    )
    conflict = replace(
        correction, disclosure_number="correction-b", disclosed_time=correction_time, bps=50
    )
    for result in (
        snapshot(original, correction, conflict),
        snapshot(conflict, correction, original),
    ):
        assert result.same_state_equity_yen == 2400
        assert result.same_state_equity_source["disclosure_number"] == "q1"
        assert result.market_cap == 800
        assert result.book_equity is None
        assert result.pbr is None


@pytest.mark.parametrize(
    "document_type",
    ["2QFinancialStatements_NonConsolidated_JP", "2QFinancialStatements_Consolidated_IFRS"],
)
def test_independent_newer_book_survives_a_different_older_reporting_basis(document_type):
    current = later_capital(
        document_type=document_type, total_assets=6000, equity_to_asset_ratio=0.6
    )
    result = snapshot(row(), current)
    assert result.same_state_equity_source is None
    assert result.book_equity["disclosure_number"] == "h1-capital"
    assert result.book_equity["amount_yen"] == 3600
    assert result.pbr == pytest.approx(1300 / 3600)


@pytest.mark.parametrize(
    ("ticker", "prior", "current", "price", "expected_book"),
    [
        # Reconstructed issuer iXBRL and saved selected operands, not stored vendor bytes.
        # 3719: TDnet 20260326590383 / 20261118583049.
        (
            "3719",
            row(
                document_type="FYFinancialStatements_NonConsolidated_JP",
                disclosed_at=date(2026, 3, 27),
                disclosed_time="16:00:00",
                disclosure_number="20260326590383",
                fiscal_period="FY",
                period_start=date(2025, 1, 1),
                period_end=date(2025, 12, 31),
                fiscal_year_end=date(2025, 12, 31),
                total_assets=5_059_000_000,
                equity_to_asset_ratio=0.403,
                bps=74.59,
                shares_outstanding=27_871_232,
                treasury_shares=518_037,
            ),
            row(
                document_type="3QFinancialStatements_Consolidated_JP",
                disclosed_at=date(2026, 11, 19),
                disclosed_time="08:30:00",
                disclosure_number="20261118583049",
                fiscal_period="3Q",
                period_start=date(2026, 1, 1),
                period_end=date(2026, 9, 30),
                fiscal_year_end=date(2026, 12, 31),
                total_assets=5_414_000_000,
                equity_to_asset_ratio=0.286,
                bps=None,
                shares_outstanding=37_621_232,
                treasury_shares=518_037,
            ),
            51,
            1_548_404_000,
        ),
        # 7603: TDnet 20260420506891 / 20261009548704; new consolidation.
        (
            "7603",
            row(
                document_type="FYFinancialStatements_NonConsolidated_JP",
                disclosed_at=date(2026, 4, 20),
                disclosed_time="17:00:00",
                disclosure_number="20260420506891",
                fiscal_period="FY",
                period_start=date(2025, 3, 1),
                period_end=date(2026, 2, 28),
                fiscal_year_end=date(2026, 2, 28),
                total_assets=7_093_000_000,
                equity_to_asset_ratio=0.253,
                bps=70.19,
                shares_outstanding=25_747_638,
                treasury_shares=136_355,
            ),
            row(
                document_type="2QFinancialStatements_Consolidated_JP",
                disclosed_at=date(2026, 10, 9),
                disclosed_time="17:00:00",
                disclosure_number="20261009548704",
                fiscal_period="2Q",
                period_start=date(2026, 3, 1),
                period_end=date(2026, 8, 31),
                fiscal_year_end=date(2027, 2, 28),
                total_assets=9_684_000_000,
                equity_to_asset_ratio=0.324,
                bps=None,
                shares_outstanding=89_107_638,
                treasury_shares=136_355,
            ),
            22,
            3_137_616_000,
        ),
        # 5851: TDnet 20260211555223 / 20261103563347; old treasury is dash, not zero.
        (
            "5851",
            row(
                document_type="FYFinancialStatements_Consolidated_JP",
                disclosed_at=date(2026, 2, 12),
                disclosed_time="15:30:00",
                disclosure_number="20260211555223",
                fiscal_period="FY",
                period_start=date(2025, 1, 1),
                period_end=date(2025, 12, 31),
                fiscal_year_end=date(2025, 12, 31),
                total_assets=343_734_000_000,
                equity_to_asset_ratio=0.522,
                bps=5642.00,
                shares_outstanding=31_809_471,
                treasury_shares=None,
            ),
            row(
                document_type="3QFinancialStatements_Consolidated_JP",
                disclosed_at=date(2026, 11, 5),
                disclosed_time="15:30:00",
                disclosure_number="20261103563347",
                fiscal_period="3Q",
                period_start=date(2026, 1, 1),
                period_end=date(2026, 9, 30),
                fiscal_year_end=date(2026, 12, 31),
                total_assets=338_902_000_000,
                equity_to_asset_ratio=0.543,
                bps=None,
                shares_outstanding=31_809_471,
                treasury_shares=414_361,
            ),
            2613,
            184_023_786_000,
        ),
    ],
)
def test_newest_independent_book_after_older_bps_reproduces_saved_regression(
    ticker,
    prior,
    current,
    price,
    expected_book,
):
    result = snapshot(
        replace(prior, ticker=ticker),
        replace(current, ticker=ticker),
        price=price,
        as_of=date(2026, 12, 31),
    )
    assert result.book_equity["disclosure_number"] == current.disclosure_number
    assert result.book_equity["measurement_date"] == current.period_end
    assert result.book_equity["statement_basis"] == "consolidated"
    assert result.book_equity["amount_yen"] == pytest.approx(expected_book)
    assert result.same_state_equity_source is None
    assert result.pbr == pytest.approx(result.market_cap / expected_book)


def test_previous_period_bps_conflict_does_not_discard_newer_independent_book():
    older = row()
    conflict = replace(older, disclosure_number="uncertain", disclosed_time=None, bps=55)
    current = later_capital(total_assets=6000, equity_to_asset_ratio=0.6)
    result = snapshot(older, conflict, current)
    assert result.book_equity["disclosure_number"] == "h1-capital"
    assert result.pbr == pytest.approx(1300 / 3600)


def test_newer_period_bps_conflict_does_not_revive_older_equity():
    latest = later_capital(bps=30)
    conflict = replace(latest, disclosure_number="uncertain", disclosed_time=None, bps=55)
    result = snapshot(row(), latest, conflict)
    assert result.book_equity is None
    assert result.pbr is None
    assert result.same_state_equity_yen == 2400


def test_masked_reported_bps_is_not_an_omitted_bps():
    events = (JQuantsAdjustmentFactorEvent("1001", date(2026, 9, 1), 0.5, None),)
    reported = snapshot(row(), adjustment_events=events)
    omitted = snapshot(row(bps=None), adjustment_events=events)
    assert reported.same_state_equity_yen == omitted.same_state_equity_yen == 2400
    assert reported.same_state_equity_source["disclosure_number"] == "q1"
    assert reported.book_equity is None
    assert omitted.book_equity["amount_yen"] == 2400
    assert reported.pbr is omitted.pbr is None


@pytest.mark.parametrize(
    ("ticker", "prior", "current", "price", "expected_amount", "expected_method"),
    [
        # TDnet 20260622575925 / 20261030560791, Japan Display.
        # The annual BPS note explicitly deducts ¥55.4bn preferred liquidation claims
        # and uses 6,188,721,284 shares incl. preferred ordinary share equivalents.
        # The summary pair below is NOT the original BPS denominator or exact residual.
        (
            "6740",
            row(
                document_type="FYFinancialStatements_Consolidated_JP",
                disclosed_at=date(2026, 6, 23),
                disclosed_time="16:30:00",
                disclosure_number="20260622575925",
                fiscal_period="FY",
                period_start=date(2025, 4, 1),
                period_end=date(2026, 3, 31),
                fiscal_year_end=date(2026, 3, 31),
                total_assets=124_248_000_000,
                equity_to_asset_ratio=-0.061,
                bps=-10.17,
                shares_outstanding=3_880_393_562,
                treasury_shares=67,
            ),
            row(
                document_type="2QFinancialStatements_Consolidated_JP",
                disclosed_at=date(2026, 11, 12),
                disclosed_time="15:30:00",
                disclosure_number="20261030560791",
                fiscal_period="2Q",
                period_start=date(2026, 4, 1),
                period_end=date(2026, 9, 30),
                fiscal_year_end=date(2027, 3, 31),
                total_assets=112_313_000_000,
                equity_to_asset_ratio=0.044,
                bps=None,
                shares_outstanding=4_689_406_886,
                treasury_shares=107,
            ),
            32,
            -39_463_601_844.15,
            "bps_times_reported_period_shares",
        ),
        # TDnet 20260514532530 / 20261111574388, Bplats. Both old routes
        # agree within their reported precision; the new balance truly recovered.
        (
            "4381",
            row(
                document_type="FYFinancialStatements_Consolidated_JP",
                disclosed_at=date(2026, 5, 14),
                disclosed_time="15:30:00",
                disclosure_number="20260514532530",
                fiscal_period="FY",
                period_start=date(2025, 4, 1),
                period_end=date(2026, 3, 31),
                fiscal_year_end=date(2026, 3, 31),
                total_assets=410_000_000,
                equity_to_asset_ratio=-1.091,
                bps=-154.11,
                shares_outstanding=2_911_799,
                treasury_shares=3_329,
            ),
            row(
                document_type="2QFinancialStatements_Consolidated_JP",
                disclosed_at=date(2026, 11, 12),
                disclosed_time="15:30:00",
                disclosure_number="20261111574388",
                fiscal_period="2Q",
                period_start=date(2026, 4, 1),
                period_end=date(2026, 9, 30),
                fiscal_year_end=date(2027, 3, 31),
                total_assets=808_000_000,
                equity_to_asset_ratio=0.093,
                bps=None,
                shares_outstanding=4_634_098,
                treasury_shares=3_329,
            ),
            168,
            75_144_000,
            "assets_times_equity_ratio",
        ),
    ],
)
def test_a_negative_older_bps_is_not_an_unknown_equity_comparison(
    ticker,
    prior,
    current,
    price,
    expected_amount,
    expected_method,
):
    result = snapshot(
        replace(prior, ticker=ticker),
        replace(current, ticker=ticker),
        price=price,
        as_of=date(2026, 12, 31),
    )
    assert result.same_state_equity_yen == pytest.approx(
        current.total_assets * current.equity_to_asset_ratio
    )
    assert result.book_equity["amount_yen"] == pytest.approx(expected_amount)
    assert result.book_equity["method"] == expected_method
    if expected_amount > 0:
        assert result.book_equity["measurement_date"] == current.period_end
        assert result.same_state_equity_source is None
        assert result.pbr == pytest.approx(result.market_cap / expected_amount)
    else:
        assert result.book_equity["measurement_date"] == prior.period_end
        assert result.same_state_equity_source["disclosure_number"] == current.disclosure_number
        assert result.pbr is None


def test_negative_precision_overlap_supports_a_newer_independent_balance():
    old = row(total_assets=1_000_000, equity_to_asset_ratio=-0.001, bps=-7.5)
    current = later_capital(total_assets=6000, equity_to_asset_ratio=0.6)
    result = snapshot(old, current)
    assert result.book_equity["disclosure_number"] == "h1-capital"
    assert result.pbr == pytest.approx(1300 / 3600)
    # The same period uses the explicitly reported non-positive BPS, not the
    # rounded negative ratio, despite the overlap.
    same_period = snapshot(old)
    assert same_period.book_equity["method"] == "bps_times_reported_period_shares"
    assert same_period.book_equity["amount_yen"] == -600
    assert same_period.pbr is None


@pytest.mark.parametrize(("prior_ratio", "expected_current"), [(0.0, True), (0.6, False)])
def test_zero_bps_is_a_reported_value_not_missing(prior_ratio, expected_current):
    older = row(bps=0, equity_to_asset_ratio=prior_ratio)
    current = later_capital(total_assets=6000, equity_to_asset_ratio=0.6)
    result = snapshot(older, current)
    if expected_current:
        assert result.book_equity["measurement_date"] == current.period_end
        assert result.pbr == pytest.approx(1300 / 3600)
    else:
        assert result.book_equity["measurement_date"] == older.period_end
        assert result.book_equity["amount_yen"] == 0
        assert result.pbr is None


def test_reported_precision_can_reconcile_small_equity_ratios():
    result = snapshot(row(total_assets=1_000_000, equity_to_asset_ratio=0.001, bps=7.5))
    assert result.book_equity["method"] == "assets_times_equity_ratio"
    assert result.book_equity["amount_yen"] == 1000
    assert result.pbr == 0.8


def test_same_effective_day_issued_mismatch_prevents_bps_book_despite_later_valid_cap():
    old = row(
        total_assets=None,
        equity_to_asset_ratio=None,
        period_end=COMPLETED_ISSUANCE.effective_date,
        disclosed_at=date(2026, 10, 10),
    )
    result = snapshot(old, later_capital(), capital_actions=[COMPLETED_ISSUANCE])
    assert result.market_cap == 1300
    assert result.book_equity is None
    assert result.pbr is None


@pytest.mark.parametrize("new_yen_book", [False, True])
def test_independently_selected_yen_book_is_not_disabled(new_yen_book):
    current = later_capital(
        total_assets=6000.0 if new_yen_book else None,
        equity_to_asset_ratio=0.6 if new_yen_book else None,
    )
    result = snapshot(row(), current, capital_actions=[COMPLETED_ISSUANCE])
    assert result.market_cap == 1300
    assert result.book_equity["method"] == "assets_times_equity_ratio"
    assert result.book_equity["amount_yen"] == (3600 if new_yen_book else 2400)
    assert result.book_equity["measurement_date"] == (
        date(2026, 9, 30) if new_yen_book else date(2026, 6, 30)
    )


def test_unusable_bps_does_not_revive_a_disagreeing_yen_route():
    result = snapshot(
        row(total_assets=5000.0), later_capital(), capital_actions=[COMPLETED_ISSUANCE]
    )
    assert result.market_cap == 1300
    assert result.same_state_equity_yen == 3000
    assert result.book_equity is None
    assert result.pbr is None


def test_current_shares_do_not_remeasure_book_without_a_completed_event_record():
    result = snapshot(row(total_assets=None, equity_to_asset_ratio=None), later_capital())
    assert result.market_cap == 1300
    assert result.book_equity["amount_yen"] == 2400
    assert result.book_equity["method"] == "bps_times_reported_period_shares"
    assert result.pbr == pytest.approx(1300 / 2400)


@pytest.mark.parametrize("invalid", [{"treasury_shares": None}, {"treasury_shares": 120.0}])
def test_current_shares_cannot_supply_a_missing_or_invalid_book_share_pair(invalid):
    old = row(total_assets=None, equity_to_asset_ratio=None, **invalid)
    result = snapshot(old, later_capital())
    assert result.market_cap == 1300
    assert result.book_equity is None
    assert result.pbr is None


def test_missing_book_shares_do_not_revive_a_disagreeing_ratio():
    earlier = row(total_assets=5000.0)
    current = later_capital(
        bps=50.0, treasury_shares=None, total_assets=6000.0, equity_to_asset_ratio=0.6
    )
    result = snapshot(earlier, current)
    assert result.same_state_equity_yen == 3600
    assert result.same_state_equity_source["disclosure_number"] == "h1-capital"
    assert result.same_state_equity_source["operands"] == {
        "total_assets_yen": 6000.0,
        "equity_to_asset_ratio": 0.6,
    }
    assert result.book_equity is None
    assert result.pbr is None


def test_same_day_capital_correction_is_not_grafted_onto_a_bps_document():
    old = row(total_assets=None, equity_to_asset_ratio=None)
    correction = replace(
        old,
        disclosure_number="q1-correction",
        disclosed_time="18:00:00",
        bps=None,
        shares_outstanding=150.0,
    )
    result = snapshot(old, correction)
    assert result.market_cap == 1300
    assert result.book_equity is None
    assert result.pbr is None


def test_issuer_bps_given_on_same_day_controls_over_inconsistent_parent_ratio():
    # JAL TDnet 20261102562314 expressly excludes non-common capital from its BPS.
    reported = row(
        disclosed_at=date(2026, 11, 2),
        disclosure_number="20261102562314",
        document_type="2QFinancialStatements_Consolidated_IFRS",
        fiscal_period="2Q",
        period_end=date(2026, 9, 30),
        shares_outstanding=437_143_500,
        treasury_shares=7_191_588,
        bps=2609.12,
        total_assets=3_317_613_000_000,
        equity_to_asset_ratio=0.451,
        equity=1_543_196_000_000,
    )
    result = snapshot(reported)
    assert result.book_equity["method"] == "bps_times_reported_period_shares"
    assert result.book_equity["amount_yen"] == pytest.approx(1_121_796_132_637.44)
    assert result.same_state_equity_yen == 1_496_243_463_000.0
    assert result.pbr == pytest.approx(10.0 / 2609.12)


def test_dated_book_reaches_candidate_with_current_cap_and_its_original_measurement():
    # Reconstruction of reviewed TDnet 20260511521711 / 20261109568673 / 20251105587868
    # and the saved 9434 route. These are test inputs, not archived provider bytes.
    # The 9/30 ordinary BPS (58.87) is in issuer supplemental data, not the TDnet summary.
    trading_day = date(2026, 11, 20)
    evaluation_day = date(2026, 11, 23)
    rows = tuple(
        normalize_financial_summary(
            {
                "Code": "94340",
                "DiscTime": "15:30:00",
                **record,
            }
        )
        for record in (
            {
                "DiscNo": "20251105587868",
                "DiscDate": "2025-11-05",
                "DocType": "2QFinancialStatements_Consolidated_IFRS",
                "CurPerType": "2Q",
                "CurFYEn": "2026-03-31",
                "CurPerSt": "2025-04-01",
                "CurPerEn": "2025-09-30",
                "NP": "348755000000",
            },
            {
                "DiscNo": "20260511521711",
                "DiscDate": "2026-05-11",
                "DocType": "FYFinancialStatements_Consolidated_IFRS",
                "CurPerType": "FY",
                "CurFYEn": "2026-03-31",
                "CurPerSt": "2025-04-01",
                "CurPerEn": "2026-03-31",
                "NP": "550759000000",
                "TA": "18502175000000",
                "EqAR": "0.160",
                "BPS": "55.13",
                "ShOutFY": "47971989700",
                "TrShFY": "170724817",
            },
            {
                "DiscNo": "20261109568673",
                "DiscDate": "2026-11-09",
                "DocType": "2QFinancialStatements_Consolidated_IFRS",
                "CurPerType": "2Q",
                "CurFYEn": "2027-03-31",
                "CurPerSt": "2026-04-01",
                "CurPerEn": "2026-09-30",
                "NP": "364547000000",
                "TA": "20047515000000",
                "EqAR": "0.156",
                "BPS": "",
                "ShOutFY": "48071501700",
                "TrShFY": "163374056",
            },
        )
    )
    assert all(row is not None for row in rows)
    models = generate_financial_and_price_models(
        ticker="9434",
        documents=rows,
        adjusted_bars=[PriceBar(trading_day, 244.1, None)],
        adjustment_events=(),
        trading_dates=(trading_day,),
        expected_price_date=trading_day,
        sector="情報・通信業",
        as_of=evaluation_day,
        input_release=InputRelease(release_id="source-case", manifest_sha256="b" * 64),
        ttm_rules=DEFAULT_TTM_RULES,
    )
    financial = next(
        model.payload["financial"] for model in models if model.model_id == "company_financials"
    )
    assert financial["market_cap"] == pytest.approx(11_694_373_957_900.4)
    assert financial["pbr"] == pytest.approx(4.437614747687334)
    assert financial["same_state_equity_yen"] == pytest.approx(3_127_412_340_000.0)
    assert financial["same_state_equity_source"] == {
        "method": "assets_times_equity_ratio",
        "measurement_date": "2026-09-30",
        "statement_basis": "consolidated",
        "accounting_standard": "IFRS",
        "disclosure_number": "20261109568673",
        "disclosed_at": "2026-11-09",
        "disclosed_time": "15:30:00",
        "document_type": "2QFinancialStatements_Consolidated_IFRS",
        "operands": {"total_assets_yen": 20_047_515_000_000.0, "equity_to_asset_ratio": 0.156},
    }
    assert financial["book_equity"]["disclosure_number"] == "20260511521711"
    assert financial["book_equity"]["operands"]["shares_ex_treasury"] == 47_801_264_883

    discovery = project_discovery_row(
        "9434",
        models=(
            *models,
            GeneratedModel(
                model_id="market_context",
                subject="9434",
                calculation_revision="test-market",
                payload={"master": {"sector_33": "情報・通信業"}},
            ),
        ),
        metadata=GenerationMetadata(
            schema_version=2,
            subject_plan=fixture_plan(stocks=("9434",)),
            generation_id="test-generation",
            as_of=evaluation_day,
            evaluation_time=datetime(2026, 11, 24, tzinfo=UTC),
            inputs={
                "market": InputSnapshot(kind="lake_release", reference="test", sha256="a" * 64)
            },
        ),
    )
    assert "same_state_equity_source" not in discovery
    assert discovery["book_equity"]["measurement_date"] == "2026-03-31"
    assert discovery["book_equity"]["method"] == "bps_times_reported_period_shares"
    capital = next(p for p in discovery["coordinates"] if p["path_id"] == "capital_productivity")
    assert capital["price_value"] == pytest.approx(1 / 4.437614747687334)
    # This remains reported TTM profit / measured book, not time-averaged ordinary ROE.
    assert capital["business_value"] == pytest.approx(566_551_000_000 / 2_635_283_732_999.79)


def test_post_issue_newer_equity_estimate_retains_source_without_remeasuring_book():
    # 3547 TDnet 20260114534073 / 20261015551083, reconstructed summary figures.
    # The previous equity ratio includes a subscription deposit excluded by BPS.
    # The reported Q3 share pair is current, while the selected ordinary-share book is FY.
    fiscal = row(
        ticker="3547",
        disclosed_at=date(2026, 1, 14),
        disclosed_time="18:00:00",
        disclosure_number="20260114534073",
        document_type="FYFinancialStatements_Consolidated_JP",
        fiscal_period="FY",
        fiscal_year_end=date(2025, 11, 30),
        period_start=date(2024, 12, 1),
        period_end=date(2025, 11, 30),
        total_assets=9_686_000_000.0,
        equity_to_asset_ratio=0.423,
        bps=336.53,
        shares_outstanding=9_428_280.0,
        treasury_shares=238_263.0,
    )
    current = replace(
        fiscal,
        disclosed_at=date(2026, 10, 15),
        disclosed_time=None,
        disclosure_number="20261015551083",
        document_type="3QFinancialStatements_Consolidated_JP",
        fiscal_period="3Q",
        fiscal_year_end=date(2026, 11, 30),
        period_start=date(2025, 12, 1),
        period_end=date(2026, 8, 31),
        total_assets=27_343_000_000.0,
        equity_to_asset_ratio=0.275,
        bps=None,
        shares_outstanding=11_061_399.0,
        treasury_shares=218_282.0,
    )
    guidance = JQuantsFinancialSummary(
        ticker="3547",
        disclosed_at=date(2026, 11, 16),
        disclosure_number="synthetic-guidance",
        document_type="EarnForecastRevision",
        forecast_profit=500_000_000.0,
    )
    result = build_financial_snapshot(
        1870.0,
        (fiscal, current, guidance),
        None,
        DEFAULT_TTM_RULES,
        adjustment_events=(),
        asof_date=date(2026, 12, 28),
    )
    assert result.market_cap == 20_276_628_790
    assert result.pbr == pytest.approx(6.556252184084238)
    assert result.book_equity["amount_yen"] == pytest.approx(3_092_716_421.01)
    assert result.book_equity["measurement_date"] == date(2025, 11, 30)
    assert result.same_state_equity_yen == pytest.approx(7_519_325_000.0)
    assert result.latest_financial_disclosure_date == date(2026, 11, 16)
    assert result.same_state_equity_source == {
        "method": "assets_times_equity_ratio",
        "measurement_date": date(2026, 8, 31),
        "statement_basis": "consolidated",
        "accounting_standard": "JP",
        "disclosure_number": "20261015551083",
        "disclosed_at": date(2026, 10, 15),
        "disclosed_time": None,
        "document_type": "3QFinancialStatements_Consolidated_JP",
        "operands": {"total_assets_yen": 27_343_000_000.0, "equity_to_asset_ratio": 0.275},
    }


def test_valid_split_adjustment_preserves_book_amount():
    from baibai_engine.machine_analysis.observations.prices.price_models import (
        JQuantsAdjustmentFactorEvent,
    )

    result = snapshot(
        row(total_assets=None, equity_to_asset_ratio=None),
        adjustment_events=[JQuantsAdjustmentFactorEvent("1001", date(2026, 9, 1), 0.5, "1")],
    )
    assert result.shares_ex_treasury == 160
    assert result.book_equity["amount_yen"] == 2400
    assert result.book_equity["operands"]["bps_yen"] == 15
    assert result.pbr == pytest.approx(1600 / 2400)


def test_generation_keeps_the_event_and_current_price_without_synthetic_book():
    models = generate_financial_and_price_models(
        ticker="1001",
        documents=[row(total_assets=None, equity_to_asset_ratio=None), later_capital()],
        adjusted_bars=[PriceBar(AS_OF, 10.0, None)],
        adjustment_events=(),
        trading_dates=tuple(AS_OF - timedelta(days=252 - index) for index in range(253)),
        expected_price_date=AS_OF,
        sector=None,
        as_of=AS_OF,
        input_release=InputRelease(release_id="synthetic", manifest_sha256="b" * 64),
        ttm_rules=DEFAULT_TTM_RULES,
        capital_actions=[COMPLETED_ISSUANCE],
    )
    payload = next(model.payload for model in models if model.model_id == "company_financials")
    assert payload["financial"]["market_cap"] == 1300
    assert payload["financial"]["book_equity"] is None
    assert payload["financial"]["pbr"] is None
    assert (
        payload["capital_action_evidence"][0]["source_sha256"] == COMPLETED_ISSUANCE.source_sha256
    )
