"""The same forecast is expressed in two issuer-declared ordinary-share units."""

from datetime import UTC, date, datetime

import pytest
from tests.helpers.financial_documents import document

from baibai_engine.machine_analysis.models.company_financials.metrics.financial_snapshot import (
    build_financial_snapshot,
)
from baibai_engine.machine_analysis.models.company_financials.metrics.models import (
    DEFAULT_TTM_RULES,
)
from baibai_engine.machine_analysis.observations.financials.financial_documents import (
    FinancialDocumentsAt,
    normalize_financial_summary,
)
from baibai_engine.machine_analysis.observations.financials.forecast_pdf import (
    ForecastBound,
    ForecastEpsSplitBasis,
    ForecastPdfEvidence,
)
from baibai_engine.machine_analysis.observations.prices.price_models import (
    JQuantsAdjustmentFactorEvent,
)

DISC = "20261112576678"
PUBLICATION = date(2026, 11, 13)
EXAMPLE_EX_DATE = date(2026, 12, 29)  # test observation, not a forecast of the exchange session
EFFECTIVE = date(2027, 1, 1)


def quarter(code="78120", **changes):
    fields = dict(
        Code=code,
        DocType="1QFinancialStatements_Consolidated_JP",
        CurPerType="1Q",
        CurPerEn="2026-09-30",
        ShOutFY="3248900",
        TrShFY="280807",
        AvgSh="2966785",
        Sales="5268000000",
        OP="729000000",
        NP="525000000",
        EPS="177.06",
        FNP="933000000",
        FOdP="1469000000",
        FEPS="157.39",
        FDiv2Q="48",
        FDivFY="24",
    )
    fields.update(changes)
    row = normalize_financial_summary(document(DISC, day=PUBLICATION.isoformat(), **fields))
    assert row is not None
    return row


def proof():
    return ForecastPdfEvidence(
        ticker="7812",
        disclosure_number=DISC,
        resource_name=f"forecast:{DISC}",
        source_url="https://www2.jpx.co.jp/disc/78120/140120261112576678.pdf",
        source_sha256="47cbf52d921638608b756b427a7a4d0d3cc2d2444e9932c63e311a576d4b9854",
        bundle_id="fixture",
        received_at=datetime(2026, 12, 27, tzinfo=UTC),
        published_on=PUBLICATION,
        period_start=date(2026, 7, 1),
        period_end=date(2027, 6, 30),
        statement_basis="consolidated",
        accounting_standard="JP",
        kind="point",
        bounds=(
            ForecastBound(metric="eps", lower=157.39, upper=157.39, unit="JPY_per_share"),
            ForecastBound(metric="profit", lower=933, upper=933, unit="JPY_million"),
            ForecastBound(metric="ordinary_profit", lower=1469, upper=1469, unit="JPY_million"),
        ),
        eps_split_basis=ForecastEpsSplitBasis(
            before_eps_yen=314.77,
            after_eps_yen=157.39,
            before_units=1,
            after_units=2,
            effective_on=EFFECTIVE,
        ),
    )


def event(day=EXAMPLE_EX_DATE, factor=0.5, kind="1"):
    return JQuantsAdjustmentFactorEvent("7812", day, factor, kind)


def observed(rows, proofs, price, as_of, events=()):
    inputs = FinancialDocumentsAt(rows, as_of, forecast_pdfs=proofs)
    return build_financial_snapshot(
        price, inputs, None, DEFAULT_TTM_RULES, adjustment_events=events, asof_date=as_of
    )


@pytest.mark.parametrize(
    ("day", "price", "events", "eps", "basis"),
    [
        (date(2026, 12, 27), 2705, [event()], 314.77, "issuer_before_split_unit"),
        (EXAMPLE_EX_DATE, 1352.5, [event()], 157.39, "issuer_after_split_unit"),
        (EFFECTIVE, 1352.5, [event()], 157.39, "issuer_after_split_unit"),
        (EFFECTIVE, 2705, [], None, "unresolved_split_basis"),
        (EXAMPLE_EX_DATE, 1352.5, [event(factor=None)], None, "unresolved_split_basis"),
        (EXAMPLE_EX_DATE, 1352.5, [event(factor=0.25)], None, "unresolved_split_basis"),
    ],
)
def test_price_basis_uses_issuer_eps_and_observed_ex_rights(day, price, events, eps, basis):
    value = observed([quarter()], [proof()], price, day, events)
    assert value.forecast_profit_yen == 933_000_000
    assert value.forecast_ordinary_profit_yen == 1_469_000_000
    assert value.forecast_eps_yen == eps
    assert value.earnings_forecast_source["eps_price_basis"] == basis
    assert value.per_forward == (pytest.approx(price / eps) if eps else None)
    assert value.dps_forecast_annual is None


def test_unrelated_issuer_remains_reported_on_its_own_basis():
    control = quarter("41980", FNP="80000000", FEPS="12.05")
    value = observed([control], [proof()], 378, date(2026, 12, 27))
    assert value.forecast_eps_yen == 12.05
    assert value.per_forward == pytest.approx(31.369294605809127)
    assert "eps_price_basis" not in value.earnings_forecast_source


def test_previous_filing_cannot_restate_newer_point_forecast():
    new = normalize_financial_summary(
        document(
            "new", Code="78120", day="2026-12-28", FNP="950000000", FEPS="160.00", FOdP="1500000000"
        )
    )
    assert new
    v = observed([quarter(), new], [proof()], 2705, date(2026, 12, 28))
    assert v.forecast_eps_yen == 160
    assert v.per_forward == pytest.approx(2705 / 160)
    assert "eps_price_basis" not in v.earnings_forecast_source


def test_distinct_unknown_actions_cannot_be_collapsed_to_expected_net_factor():
    v = observed(
        [quarter()],
        [proof()],
        1352.5,
        EFFECTIVE,
        [
            event(day=date(2026, 12, 28), factor=0.25),
            event(day=EXAMPLE_EX_DATE, factor=2.0, kind="2"),
        ],
    )
    assert v.forecast_eps_yen is None
    assert v.per_forward is None
    assert v.forecast_profit_yen == 933_000_000


def test_unreceived_pdf_keeps_existing_native_observation_unchanged():
    v = observed([quarter()], [], 2705, date(2026, 12, 27))
    assert v.forecast_eps_yen == 157.39
    assert v.per_forward == pytest.approx(2705 / 157.39)
    assert "eps_price_basis" not in v.earnings_forecast_source


def test_explicit_before_value_in_native_feed_is_the_same_forecast_not_source_conflict():
    v = observed([quarter(FEPS="314.77")], [proof()], 2705, date(2026, 12, 27))
    assert v.forecast_profit_yen == 933_000_000
    assert v.forecast_ordinary_profit_yen == 1_469_000_000
    assert v.forecast_eps_yen == 314.77
    assert v.per_forward == pytest.approx(8.593576262)
    assert v.earnings_forecast_source["pdf_source_sha256"] == proof().source_sha256


def test_unit_match_is_not_evidence_named_action_has_completed():
    day = date(2026, 11, 20)
    # An independently observed 2-for-1 doubles the old price unit even though
    # the named 1 January legal action has not happened. Make no identity assertion.
    v = observed([quarter()], [proof()], 1352.5, date(2026, 12, 27), [event(day)])
    assert v.forecast_eps_yen == 157.39
    assert v.earnings_forecast_source["eps_price_basis"] == "issuer_after_split_unit"
    assert v.earnings_forecast_source["pdf_source_sha256"] == proof().source_sha256
