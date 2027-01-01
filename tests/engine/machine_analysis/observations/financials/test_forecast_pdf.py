"""The company forecast is an explicit evidence state, not a numeric fill."""

from __future__ import annotations

from datetime import UTC, date, datetime
from types import SimpleNamespace

import pytest
from tests.helpers.financial_documents import canonical_financial_document, document

from baibai_engine.machine_analysis.models.company_financials.metrics.financial_snapshot import (
    build_financial_snapshot,
)
from baibai_engine.machine_analysis.models.company_financials.metrics.models import (
    DEFAULT_TTM_RULES,
)
from baibai_engine.machine_analysis.observations.financials.edinet_models import (
    EdinetPaidPairCorrectionBarrier,
)
from baibai_engine.machine_analysis.observations.financials.financial_documents import (
    FinancialDocumentsAt,
    latest_forecast_source,
    project_financial_documents,
)
from baibai_engine.machine_analysis.observations.financials.forecast_pdf import (
    ForecastBound,
    ForecastPdfEvidence,
    extract_forecast_pages,
    extract_forecast_pdf,
)

ASOF = date(2026, 12, 24)
START = date(2026, 7, 1)
END = date(2027, 6, 30)


def evidence(number="latest", **updates):
    return ForecastPdfEvidence(
        ticker="9999",
        disclosure_number=number,
        source_url="https://example.test/source.pdf",
        source_sha256="1" * 64,
        bundle_id="bundle",
        resource_name="forecast:source",
        received_at=datetime(2026, 12, 24, tzinfo=UTC),
    ).model_copy(
        update={
            "published_on": date(2026, 11, 13),
            "period_start": START,
            "period_end": END,
            "statement_basis": "consolidated",
            "accounting_standard": "JP",
            **updates,
        }
    )


def statement(number, day, **updates):
    return document(
        number,
        day=day,
        **{
            "DocType": "1QFinancialStatements_Consolidated_JP",
            "CurPerType": "1Q",
            "CurPerEn": "2026-09-30",
            "EPS": "25",
            "NP": "250000000",
            "FDivAnn": "15",
            **updates,
        },
    )


def rows(*records):
    result = [canonical_financial_document(record) for record in records]
    assert all(result)
    return result


def snapshot(raw, pdf):
    projection = FinancialDocumentsAt(raw, ASOF, forecast_pdfs=pdf)
    return build_financial_snapshot(
        1275, projection, None, DEFAULT_TTM_RULES, adjustment_events=(), asof_date=ASOF
    )


JP_HEADER = (
    "2026年11月13日\nコード番号 9999\n"
    "2Q決算短信〔日本基準〕(連結)\n百万円未満切捨て\n"
    "3.2027年6月期の連結業績予想(2026年7月1日〜2027年6月30日)\n"
)
JP_TABLE = (
    "売上高 営業利益 経常利益 親会社株主に帰属する当期純利益 1株当たり当期純利益\n"
    "百万円 % 百万円 % 百万円 % 百万円 % 円 銭\n"
    "通期 3,000〜3,100 4.4 1,200〜1,300 4.0 1,000〜1,100 2.3 "
    "935〜1000 1.1 212.77〜227.56\n"
)


def test_issuer_range_retained_without_midpoint_or_actual_dividend_changes():
    actual = rows(
        statement("old", "2026-08-10", FEPS="238.47", FNP="1050000000", FOdP="1200000000"),
        statement("latest", "2026-11-13", FEPS="", FNP="", FOdP=""),
    )
    item = extract_forecast_pages(evidence(), [JP_HEADER + JP_TABLE])
    assert item.kind == "range"
    assert len(item.bounds) == 5
    assert item.bounds[-1] == ForecastBound(
        metric="eps", lower=212.77, upper=227.56, unit="JPY_per_share"
    )
    old = snapshot(actual, ())
    new = snapshot(actual, [item])
    assert old.per_forward == pytest.approx(1275 / 238.47)
    assert new.per_forward is None
    assert new.earnings_forecast_ranges["profit_yen"] == [935_000_000, 1_000_000_000]
    assert new.earnings_forecast_ranges["per_forward"] == pytest.approx(
        [1275 / 227.56, 1275 / 212.77]
    )
    assert new.dps_forecast_annual == old.dps_forecast_annual
    assert new.per_trailing == old.per_trailing
    assert new.earnings_forecast_source["status"] == "range"
    assert new.earnings_forecast_source["pdf_source_sha256"] == item.source_sha256
    assert snapshot(actual, [item.model_copy(update={"disclosure_number": "other"})]) == old


@pytest.mark.parametrize("kind", ["withdrawn", "not_disclosed"])
def test_explicit_nonpoint_state_prevents_stale_scalar(kind):
    raw = rows(
        statement("old", "2026-08-10", FEPS="50", FNP="600000000"),
        statement("latest", "2026-11-13"),
    )
    item = evidence(kind=kind)
    new = snapshot(raw, [item])
    assert new.per_forward is None
    assert new.earnings_forecast_ranges is None
    assert new.earnings_forecast_source["status"] == kind
    assert new.dps_forecast_annual == 15


def test_ambiguous_unknown_and_silent_pdf_never_revoke_an_annual_point():
    raw = rows(
        statement("old", "2026-08-10", FEPS="50", FNP="600000000"),
        document("latest", day="2026-11-13", DocType="DividendForecastRevision", FDivAnn="25"),
    )
    assert snapshot(raw, [evidence(kind="reaffirmed")]).per_forward == 1275 / 50
    assert snapshot(raw, [evidence(kind="reaffirmed")]).dps_forecast_annual == 25
    unknown = extract_forecast_pages(evidence(), [JP_HEADER])
    assert unknown.kind is None
    assert snapshot(raw, [unknown]).per_forward == 1275 / 50


def test_preliminary_results_cannot_become_annual_forecast():
    raw = rows(
        statement("old", "2026-08-10", FEPS="50", FNP="600000000"),
        document("latest", day="2026-11-13", FEPS="15", FNP="300000000"),
    )
    item = evidence(kind="short_result", period_end=date(2026, 9, 30))
    projected = project_financial_documents(raw, ASOF, forecast_pdfs=[item])
    source = latest_forecast_source(projected)
    assert source.disclosure_number == "old"
    blocked = next(row for row in projected if row.disclosure_number == "latest")
    assert blocked.forecast_eps is None
    assert blocked.forecast_status == "missing"


def test_explicit_scope_transition_retains_new_nonconsolidated_point():
    raw = rows(
        statement("old", "2026-08-10", FEPS="194.51", FNP="470000000"),
        document("transition", day="2026-09-14", FNCEPS="198.47", FNCNP="480000000"),
        statement("latest", "2026-11-13"),
    )
    transition = evidence(
        "transition",
        published_on=date(2026, 9, 14),
        statement_basis="nonconsolidated",
        kind="scope_transition",
        bounds=(
            ForecastBound(metric="eps", lower=198.47, upper=198.47, unit="JPY_per_share"),
            ForecastBound(metric="profit", lower=480, upper=480, unit="JPY_million"),
        ),
    )
    reference = evidence(
        kind="scope_reference", statement_basis="nonconsolidated", reference_on=date(2026, 9, 14)
    )
    projected = project_financial_documents(raw, ASOF, forecast_pdfs=[transition, reference])
    source = latest_forecast_source(projected)
    assert source.disclosure_number == "transition"
    assert source.forecast_eps == 198.47
    assert source.forecast_profit == 480_000_000
    assert source.forecast_basis == "nonconsolidated"
    assert next(row for row in projected if row.disclosure_number == "latest").cumulative_eps == 25
    old_scope = evidence(
        "old",
        published_on=date(2026, 8, 10),
        kind="point",
        bounds=(ForecastBound(metric="eps", lower=194.51, upper=194.51, unit="JPY_per_share"),),
    )
    assert (
        latest_forecast_source(
            project_financial_documents(raw, ASOF, forecast_pdfs=[transition, reference, old_scope])
        )
        == source
    )


def test_unsupported_pdf_same_day_or_same_number_is_not_invented():
    text = JP_HEADER + JP_TABLE
    assert extract_forecast_pages(evidence(), [text.replace("9999", "8888")]).kind is None
    assert (
        extract_forecast_pages(
            evidence(), [JP_HEADER + JP_TABLE.replace("935〜1000", "1000〜935")]
        ).kind
        is None
    )
    assert extract_forecast_pages(evidence(), [text.replace("6月30日", "6月31日")]).kind is None
    raw = rows(statement("latest", "2026-11-13", FEPS="50"))
    item = evidence(kind="withdrawn")
    duplicate = item.model_copy(update={"source_sha256": "2" * 64, "kind": "not_disclosed"})
    source = latest_forecast_source(
        project_financial_documents(raw, ASOF, forecast_pdfs=[item, duplicate])
    )
    assert source.forecast_status == "unresolved"
    assert source.forecast_eps is None
    assert source.forecast_pdf_conflict


def test_old_annual_reprint_cannot_restore_a_revoked_forecast():
    prior = dict(
        DocType="FYFinancialStatements_Consolidated_JP",
        CurFYSt="2025-07-01",
        CurFYEn="2026-06-30",
        CurPerSt="2025-07-01",
        CurPerEn="2026-06-30",
        NxtFYSt="2026-07-01",
        NxtFYEn="2027-06-30",
        NxFEPS="50",
        NxFNp="600000000",
    )
    raw = rows(
        document("old", day="2026-08-10", **prior),
        statement("latest", "2026-11-13"),
        document("republished", day="2026-12-20", **prior),
    )
    source = latest_forecast_source(
        project_financial_documents(raw, ASOF, forecast_pdfs=[evidence(kind="withdrawn")])
    )
    assert source.forecast_status == "withdrawn"
    assert source.disclosure_number == "latest"


def test_range_from_primary_does_not_inherit_an_individual_sources_basis():
    raw = rows(statement("latest", "2026-11-13", FNCEPS="80", FNCNP="800000000"))
    item = extract_forecast_pages(evidence(), [JP_HEADER + JP_TABLE])
    result = snapshot(raw, [item])
    assert result.earnings_forecast_source["basis"] == "consolidated"
    assert result.earnings_forecast_ranges["eps_yen_reported"] == [212.77, 227.56]


def test_range_earns_no_ratio_if_current_share_units_are_not_established():
    from tests.engine.machine_analysis.models.company_financials.test_forecast_capital_basis import (
        ACTION,
    )

    raw = rows(statement("latest", "2026-11-13"))
    item = extract_forecast_pages(evidence(), [JP_HEADER + JP_TABLE])
    result = build_financial_snapshot(
        1275,
        FinancialDocumentsAt(raw, ASOF, forecast_pdfs=[item]),
        None,
        DEFAULT_TTM_RULES,
        adjustment_events=(),
        asof_date=ASOF,
        capital_actions=[ACTION],
    )
    assert result.earnings_forecast_ranges["eps_yen_reported"] == [212.77, 227.56]
    assert result.earnings_forecast_ranges["per_forward"] is None


def test_post_event_range_keeps_reported_eps_but_not_ratio_on_unresolved_paid_pair():
    raw = rows(statement("latest", "2026-11-13"))
    item = extract_forecast_pages(evidence(), [JP_HEADER + JP_TABLE])
    baseline = snapshot(raw, [item])
    assert baseline.earnings_forecast_ranges["per_forward"] is not None
    # The correction predates the forecast period. The old in-period event check
    # does not suppress the ratio; the unresolved current basis must do so.
    barrier = EdinetPaidPairCorrectionBarrier(
        ticker="9999",
        edinet_code="E12345",
        doc_id="STEST180",
        original_submitted_at=datetime(2026, 6, 29, 7, tzinfo=UTC),
        original_completed_on=date(2026, 6, 29),
        original_list_receipt_id="synthetic-original",
        original_list_received_at=datetime(2026, 6, 29, 8, tzinfo=UTC),
        original_list_sha256="a" * 64,
        original_archive_sha256="b" * 64,
        original_archive_received_at=datetime(2026, 6, 29, 9, tzinfo=UTC),
        correction_doc_id="STEST190",
        correction_submitted_at=datetime(2026, 6, 30, 7, tzinfo=UTC),
        correction_list_receipt_id="synthetic-correction",
        correction_list_received_at=datetime(2026, 6, 30, 8, tzinfo=UTC),
        correction_list_sha256="c" * 64,
    )
    result = build_financial_snapshot(
        1275,
        FinancialDocumentsAt(raw, ASOF, forecast_pdfs=[item]),
        None,
        DEFAULT_TTM_RULES,
        adjustment_events=(),
        asof_date=ASOF,
        capital_actions=[barrier],
    )
    assert result.shares_ex_treasury is None
    assert result.earnings_forecast_ranges == {
        **baseline.earnings_forecast_ranges,
        "per_forward": None,
    }
    assert result.earnings_forecast_source["status"] == "range"
    assert result.earnings_forecast_source["pdf_source_sha256"] == item.source_sha256


def test_reaffirmed_dividend_with_earnings_copy_does_not_override_current_range():
    raw = rows(
        statement("latest", "2026-11-13"),
        document(
            "dividend",
            day="2026-12-18",
            DocType="DividendForecastRevision",
            FEPS="238.47",
            FNP="1050000000",
            FDivAnn="25",
        ),
    )
    item = extract_forecast_pages(evidence(), [JP_HEADER + JP_TABLE])
    repeated = evidence("dividend", published_on=date(2026, 12, 18), kind="reaffirmed")
    result = snapshot(raw, [item, repeated])
    assert result.earnings_forecast_source["status"] == "range"
    assert result.dps_forecast_annual == 25


def test_company_model_keeps_forecast_scope_and_unchanged_growth_technical():
    from baibai_engine.machine_analysis.generation.financial_models import (
        generate_financial_and_price_models,
    )
    from baibai_engine.machine_analysis.models.company_growth.models import InputRelease
    from baibai_engine.machine_analysis.observations.prices.price_models import PriceBar

    raw = rows(
        statement("old", "2026-08-10", FEPS="238.47", FNP="1050000000"),
        statement("latest", "2026-11-13"),
    )
    item = extract_forecast_pages(evidence(), [JP_HEADER + JP_TABLE])

    def generate(pdfs):
        return {
            model.model_id: model
            for model in generate_financial_and_price_models(
                ticker="9999",
                documents=raw,
                adjusted_bars=(PriceBar(ASOF, 1275, None),),
                adjustment_events=(),
                trading_dates=(ASOF,),
                expected_price_date=ASOF,
                sector=None,
                as_of=ASOF,
                input_release=InputRelease(release_id="synthetic", manifest_sha256="a" * 64),
                ttm_rules=DEFAULT_TTM_RULES,
                forecast_pdfs=pdfs,
            )
        }

    old, new = generate(()), generate((item,))
    assert new["company_growth"] == old["company_growth"]
    assert new["technical_analysis"] == old["technical_analysis"]
    assert (
        new["company_financials"].payload["earnings_price"]
        == old["company_financials"].payload["earnings_price"]
    )
    payload = new["company_financials"].payload["financial"]
    assert payload["forecast_pdf_evidence"] == [item.model_dump(mode="json")]
    assert payload["earnings_forecast_source"]["status"] == "range"
    assert payload["per_forward"] is None
    assert "issuer-forecast-pdf-v4" in new["company_financials"].calculation_revision
    future = item.model_copy(update={"published_on": date(2026, 12, 25)})
    assert generate([future]) == old
    with pytest.raises(ValueError, match="different ticker"):
        generate([item.model_copy(update={"ticker": "8888"})])


def test_later_reprints_of_older_period_do_not_end_scope_but_new_period_can():
    raw = rows(
        statement("old", "2026-08-10", FEPS="194.51", FNP="470000000"),
        document("transition", day="2026-09-14", FNCEPS="198.47", FNCNP="480000000"),
        statement("reference", "2026-11-13"),
        statement("later_reprint", "2026-12-01", FEPS="194.51", FNP="470000000"),
        statement(
            "new_consolidation",
            "2027-01-20",
            CurPerType="2Q",
            CurPerEn="2026-12-31",
            DocType="2QFinancialStatements_Consolidated_JP",
            FEPS="210",
            FNP="500000000",
        ),
    )
    old_native = evidence(
        "later_reprint",
        published_on=date(2026, 12, 1),
        kind="point",
        bounds=(ForecastBound(metric="eps", lower=194.51, upper=194.51, unit="JPY_per_share"),),
    )
    transition = evidence(
        "transition",
        published_on=date(2026, 9, 14),
        kind="scope_transition",
        statement_basis="nonconsolidated",
        bounds=(ForecastBound(metric="eps", lower=198.47, upper=198.47, unit="JPY_per_share"),),
    )
    reference = evidence(
        "reference",
        kind="scope_reference",
        statement_basis="nonconsolidated",
        reference_on=date(2026, 9, 14),
    )
    new = evidence(
        "new_consolidation",
        published_on=date(2027, 1, 20),
        received_at=datetime(2027, 1, 20, tzinfo=UTC),
        kind="point",
        bounds=(ForecastBound(metric="eps", lower=210, upper=210, unit="JPY_per_share"),),
    )
    pdfs = [old_native, transition, reference, new]
    before = latest_forecast_source(project_financial_documents(raw, ASOF, forecast_pdfs=pdfs))
    assert before.forecast_eps == 198.47
    assert before.forecast_basis == "nonconsolidated"
    after = latest_forecast_source(
        project_financial_documents(raw, date(2027, 1, 22), forecast_pdfs=pdfs)
    )
    assert after.disclosure_number == "new_consolidation"
    assert after.forecast_eps == 210
    assert after.forecast_basis == "consolidated"


# Ordinary-share issuer note; the dividend note elsewhere on the page is not an EPS.
_EPS_PLAN = (
    "当社は、2027年１月１日を効力発生日として、普通株式１株につき２株の割合で"
    "株式分割を実施する予定です。"
)
_EPS_NOTE = (
    "2027年６月期の連結業績予想における１株当たり当期純利益については、"
    "株式分割の影響を考慮しております。なお、株式分割の影響を考慮しない場合の"
    "１株当たり当期純利益は314円77銭となります。"
)
_POINT_TABLE = (
    JP_TABLE.replace("3,000〜3,100", "3,100")
    .replace("1,200〜1,300", "1,200")
    .replace("1,000〜1,100", "1,100")
    .replace("935〜1000", "933")
    .replace("212.77〜227.56", "157.39")
)


def test_forecast_eps_keeps_the_two_issuer_disclosed_units_without_recalculation():
    item = extract_forecast_pages(
        evidence(), [_EPS_PLAN + "\n" + JP_HEADER + _POINT_TABLE + _EPS_PLAN + _EPS_NOTE]
    )
    assert item.kind == "point"
    assert item.eps_split_basis is not None
    assert item.eps_split_basis.model_dump(mode="json") == {
        "before_eps_yen": 314.77,
        "after_eps_yen": 157.39,
        "effective_on": "2027-01-01",
        "before_units": 1,
        "after_units": 2,
    }
    assert item.bounds[-1].lower == 157.39


@pytest.mark.parametrize(
    ("plan", "note", "table"),
    [
        ("", _EPS_NOTE, _POINT_TABLE),
        (_EPS_PLAN + _EPS_PLAN, _EPS_NOTE, _POINT_TABLE),
        (_EPS_PLAN, _EPS_NOTE + _EPS_NOTE, _POINT_TABLE),
        (_EPS_PLAN, _EPS_NOTE.replace("当期純利益", "期末配当金"), _POINT_TABLE),
        (_EPS_PLAN, _EPS_NOTE.replace("連結業績", "個別業績"), _POINT_TABLE),
        (_EPS_PLAN, _EPS_NOTE.replace("2027年", "2028年"), _POINT_TABLE),
        (_EPS_PLAN, _EPS_NOTE.replace("314円77銭", "350円00銭"), _POINT_TABLE),
        (_EPS_PLAN.replace("2027年１月１日", "2025年１月１日"), _EPS_NOTE, _POINT_TABLE),
        (_EPS_PLAN.replace("2027年１月１日", "2027年２月31日"), _EPS_NOTE, _POINT_TABLE),
        (_EPS_PLAN, _EPS_NOTE, JP_TABLE),
    ],
)
def test_no_split_pair_from_other_units_ambiguous_plans_or_forecast_ranges(plan, note, table):
    item = extract_forecast_pages(evidence(), [JP_HEADER + table + plan + note])
    assert item.eps_split_basis is None
    assert item.bounds  # unrelated valid observations survive an unsupported note


def _point_with_eps(eps, *, header=JP_HEADER):
    return header + _POINT_TABLE.replace("157.39", eps).replace("933 1.1", "935 1.1")


@pytest.mark.parametrize(
    ("malformed", "replacement"),
    [
        ("157.39", "212,77"),
        ("157.39", "2,12.77"),
        ("157.39", "212,,770"),
        ("157.39", "212,"),
        ("3,100", "3,,100"),
        ("4.4", "4,4"),
    ],
)
def test_invalid_grouping_cannot_supply_forecast_eps(malformed, replacement):
    raw = rows(statement("latest", "2026-11-13", FEPS="", FNP="", FOdP=""))
    item = extract_forecast_pages(
        evidence(), [JP_HEADER + _POINT_TABLE.replace(malformed, replacement)]
    )
    assert item.kind is None
    assert item.bounds == ()
    assert snapshot(raw, [item]).per_forward is None


@pytest.mark.parametrize(
    ("raw_eps", "expected"),
    [("1,212.77", 1212.77), ("1212.77", 1212.77), ("△212.77", -212.77), ("0.00", 0.0)],
)
def test_valid_grouping_sign_and_explicit_zero_preserved(raw_eps, expected):
    item = extract_forecast_pages(evidence(), [_point_with_eps(raw_eps)])
    assert item.kind == "point"
    assert item.bounds[-1].lower == item.bounds[-1].upper == expected


def test_unreadable_latest_annual_cell_does_not_claim_new_confirmation():
    older = statement("old", "2026-08-10", FEPS="238.47", FNP="1050000000")
    item = extract_forecast_pages(evidence(), [_point_with_eps("212,77")])
    raw = rows(older, statement("latest", "2026-11-13", FEPS="", FNP="", FOdP=""))
    got = snapshot(raw, [item])
    assert got.per_forward == pytest.approx(1275 / 238.47)
    assert got.earnings_forecast_source["disclosure_number"] == "old"
    assert got.earnings_forecast_source["disclosed_at"] == "2026-08-10"
    native = snapshot(rows(older, statement("latest", "2026-11-13", FEPS="212.77")), [item])
    assert native.per_forward == pytest.approx(1275 / 212.77)
    assert native.earnings_forecast_source["disclosure_number"] == "latest"


def test_malformed_competing_row_does_not_disappear_to_make_one_valid_row():
    table = (
        _POINT_TABLE
        + "(注) 予想表の別記載\n"
        + "通期 "
        + _POINT_TABLE.split("通期 ", 1)[1].replace("157.39", "15,7.39")
    )
    item = extract_forecast_pages(evidence(), [JP_HEADER + table])
    assert item.kind is None


def test_invalid_split_prose_never_manufactures_a_pre_split_value():
    item = extract_forecast_pages(
        evidence(),
        [JP_HEADER + _POINT_TABLE + _EPS_PLAN + _EPS_NOTE.replace("314円77銭", "3,14円77銭")],
    )
    assert item.kind == "point"
    assert item.bounds[-1].lower == 157.39
    assert item.eps_split_basis is None


@pytest.mark.parametrize(
    ("shown", "native", "rounding", "confirmed"),
    [
        ("100.01", "100.02", "truncate_below_unit", False),
        ("100.02", "100.03", "truncate_below_unit", False),
        ("-100.01", "-100.02", "truncate_below_unit", False),
        ("100.01", "100.019", "truncate_below_unit", True),
        ("100.01", "100.009", "truncate_below_unit", False),
        ("0.00", "0.01", "truncate_below_unit", False),
        ("100.01", "100.015", "round_to_unit", True),
        ("100.02", "100.025", "round_to_unit", True),
        ("100.02", "100.0251", "round_to_unit", False),
    ],
)
def test_forecast_pdf_comparison_uses_exact_display_boundary(shown, native, rounding, confirmed):
    header = (
        JP_HEADER if rounding == "truncate_below_unit" else JP_HEADER.replace("切捨て", "四捨五入")
    )
    item = extract_forecast_pages(evidence(), [_point_with_eps(shown, header=header)])
    raw = rows(statement("latest", "2026-11-13", FEPS=native, FNP="935000000", FOdP="1100000000"))
    got = snapshot(raw, [item])
    assert got.earnings_forecast_source["status"] == ("confirmed" if confirmed else "unresolved")
    assert got.forecast_eps_yen == (float(native) if confirmed else None)
    assert got.forecast_profit_yen == (935_000_000 if confirmed else None)
    assert got.forecast_ordinary_profit_yen == (1_100_000_000 if confirmed else None)
    assert got.earnings_forecast_source["pdf_source_sha256"] == item.source_sha256
    assert got.dps_forecast_annual == 15


@pytest.mark.parametrize(
    ("pdf_a", "pdf_b", "sha"), [(None, "b", "b"), ("a", "b", None), ("a", "a", "a")]
)
def test_simultaneous_point_filings_keep_only_unambiguous_pdf_provenance(pdf_a, pdf_b, sha):
    raw = rows(
        statement("a", "2026-11-13", FEPS="212.77", FNP="935000000", FOdP="1100000000"),
        statement("b", "2026-11-13", FEPS="212.77", FNP="935000000", FOdP="1100000000"),
    )
    pdfs = [
        extract_forecast_pages(
            evidence(number, source_sha256=digest * 64), [_point_with_eps("212.77")]
        )
        for number, digest in (("a", pdf_a), ("b", pdf_b))
        if digest is not None
    ]
    # Two distinct disclosures can cite identical PDF content.
    results = [snapshot(raw, pdfs), snapshot(raw[::-1], pdfs[::-1])]
    for got in results:
        trace = got.earnings_forecast_source
        assert trace["status"] == "confirmed"
        assert trace["candidate_disclosure_numbers"] == "a,b"
        assert trace["pdf_evidence_kind"] == "point"
        assert trace["pdf_source_sha256"] == (sha * 64 if sha is not None else None)
        assert got.per_forward == pytest.approx(1275 / 212.77)
    assert results[0].earnings_forecast_source == results[1].earnings_forecast_source


def test_pdf_conflict_reason_survives_a_more_complete_simultaneous_row():
    raw = rows(
        statement("a", "2026-11-13", FEPS="212.77", FNP="935000000", FOdP="1100000000"),
        statement("b", "2026-11-13", FEPS="212.77", FNP="935000000", FOdP="1100000000"),
    )
    item = extract_forecast_pages(evidence("b"), [_point_with_eps("212.78")])
    for order in (raw, raw[::-1]):
        got = snapshot(order, [item])
        trace = got.earnings_forecast_source
        assert trace["status"] == "unresolved"
        assert trace["reason"] == "forecast_pdf_source_conflict"
        assert trace["candidate_disclosure_numbers"] == "a,b"
        assert trace["pdf_source_sha256"] == item.source_sha256
        assert got.per_forward is None


def test_invalid_grouping_in_one_range_endpoint_does_not_open_a_range():
    item = extract_forecast_pages(evidence(), [JP_HEADER + JP_TABLE.replace("227.56", "227,56")])
    assert item.kind is None
    assert item.bounds == ()


@pytest.mark.parametrize(("eps", "valid"), [("198.47", True), ("1,98.47", False)])
def test_scope_transition_uses_the_same_numeric_grouping_contract(eps, valid):
    text = (
        "2026年11月13日\nコード番号 9999\n"
        "非連結決算への移行及び通期個別業績予想の修正\n"
        "連結子会社が存在しなくなるため、当社は非連結決算へ移行します。\n"
        "通期個別業績予想数値の修正(2026年7月1日～2027年6月30日)\n"
        "(単位:百万円)売上高 営業利益 経常利益 当期純利益 1株当たり当期純利益\n"
        f"今回修正予想 B 1,200 250 240 200 {eps}\n"
    )
    item = extract_forecast_pages(evidence(), [text])
    assert item.kind == ("scope_transition" if valid else None)
    if valid:
        assert item.bounds[-1].lower == 198.47
    else:
        assert item.bounds == ()


@pytest.mark.parametrize("placement", ["before_annual_heading", "after_row", "valid", "spaced"])
def test_annual_forecast_requires_header_between_period_and_row(placement):
    cover, heading = JP_HEADER.split("3.", 1)
    headers, row = _POINT_TABLE.split("通期 ", 1)
    if placement == "before_annual_heading":
        text = cover + _POINT_TABLE + "3." + heading + "予想は次頁。\n"
    elif placement == "after_row":
        text = JP_HEADER + "通期 " + row + "(注) 参考\n" + headers
    elif placement == "spaced":
        text = JP_HEADER.replace("連結業績予想", "連結 業績 予想") + _POINT_TABLE
    else:
        text = JP_HEADER + _POINT_TABLE
    item = extract_forecast_pages(evidence(), [text])
    got = snapshot(rows(statement("latest", "2026-11-13", FEPS="", FNP="", FOdP="")), [item])
    if placement in {"valid", "spaced"}:
        assert item.kind == "point"
        assert got.per_forward == pytest.approx(1275 / 157.39)
    else:
        assert item.kind is None
        assert got.per_forward is None


@pytest.mark.parametrize(
    ("heading", "valid", "end", "basis"),
    [
        (JP_HEADER.replace("2027年6月期", "2026年6月期"), False, END, "consolidated"),
        (JP_HEADER.replace("2027年6月期", "2027年7月期"), False, END, "consolidated"),
        (JP_HEADER, True, END, "consolidated"),
        (
            JP_HEADER.replace("2027年6月30日", "2027年6月15日"),
            True,
            date(2027, 6, 15),
            "consolidated",
        ),
        (JP_HEADER.replace("連結", "個別"), True, END, "nonconsolidated"),
    ],
)
def test_annual_label_agrees_with_period_end(heading, valid, end, basis):
    item = extract_forecast_pages(evidence(), [heading + _POINT_TABLE])
    assert item.kind == ("point" if valid else None)
    if valid:
        assert item.period_end == end
        assert item.statement_basis == basis
    else:
        assert item.reason == "forecast_period_invalid"
        assert item.bounds == ()


@pytest.mark.parametrize(
    ("note", "state"),
    [
        ("通期業績予想を取り下げることといたします。", "withdrawn"),
        ("連結業績予想は開示しておりません。", "not_disclosed"),
        (
            (
                "非連結決算へ移行するため、連結業績予想は記載しておりません。"
                "連結決算から非連結決算へ移行することによる業績予想の修正については、"
                "2026年9月14日公表"
            ),
            "scope_reference",
        ),
    ],
)
def test_valid_title_preserves_explicit_nonpoint_annual_evidence(note, state):
    item = extract_forecast_pages(evidence(), [JP_HEADER + note])
    assert item.kind == state
    assert item.period_end == END


# 7812 20261112576678 SHA47cbf52d921638608b756b427a7a4d0d3cc2d2444e9932c63e311a576d4b9854.
# The real first page is stored table-first, title-last, with this spatial order.
# A compact visitor fixture avoids bundling an entire issuer PDF with the tests.
class _ReorderedPage:
    rotation = 0
    cropbox = (0, 0, 595, 842)

    def __init__(self, case):
        self.visits = 0
        cover, title = JP_HEADER.split("3.", 1)
        cover += (
            "2.配当の状況\n直近に公表されている配当予想からの修正の有無:有\n"
            + _EPS_PLAN
            + "2027年6月期(予想)の1株当たり期末配当金については、"
            "株式分割の影響を考慮した金額を記載し、年間配当金合計は「－」として記載しております。"
            "なお、株式分割の影響を考慮しない場合の期末配当金の金額は48円00銭、"
            "年間配当金合計の金額は96円00銭となります。\n"
        )
        self.heading = ("3." + title, 54, 184)
        labels = (
            ("売上高", 171, 151),
            (" 営業利益", 248, 151),
            (" 経常利益", 328, 151),
            (" 親会社株主に帰属する当期純利益", 391, 156),
            (" 1株当たり当期純利益\n", 481, 156),
        )
        unit_x = (157, 211, 238, 292, 319, 373, 400, 453, 512)
        units = tuple(
            (label, x, 134)
            for label, x in zip(
                ("百万円", " %", " 百万円", " %", " 百万円", " %", " 百万円", " %", " 円 銭\n"),
                unit_x,
                strict=True,
            )
        )
        row = tuple(
            (label, x, 124)
            for label, x in zip(
                (
                    "通期",
                    " 19,304",
                    " 5.6",
                    " 1,509",
                    " 12.4",
                    " 1,469",
                    " △3.6",
                    " 933",
                    " △5.0",
                    " 157.39\n",
                ),
                (91, 157, 207, 243, 283, 323, 359, 413, 440, 507),
                strict=True,
            )
        )
        table = [*labels, *units, *row]
        if case == "foreign_above_title":
            table = [(text, x, y + 100) for text, x, y in table]
        elif case == "misaligned_units":
            table[5] = (table[5][0], 260, 134)
        elif case == "malformed_cell":
            table[-1] = (" 1,57.39\n", 507, 124)
        elif case == "duplicate_row":
            table.extend(row)
        self.fragments = [(cover, 54, 720), ("(%表示は、対前期増減率)\n", 422, 171)]
        self.fragments.extend(table)
        if case == "foreign_section":
            self.fragments.append(("2.別の予想表\n", 54, 160))
        elif case == "moved_withdrawal":
            self.fragments.append(("通期業績予想を取り下げることといたします。\n", 54, 105))
        elif case == "second_header":
            self.fragments.extend((*labels, *units))
        heading = self.heading
        if case == "wrong_year":
            heading = (heading[0].replace("2027年6月期", "2026年6月期"), *heading[1:])
        self.fragments.append(heading)
        note = "(注)直近に公表されている業績予想からの修正の有無:無\n"
        if case == "next_page":
            note += "予想は次頁。\n"
        elif case == "wrong_note":
            note = "(注)別の参考値\n"
        elif case == "withdrawn":
            note += "通期業績予想を取り下げることといたします。\n"
        elif case == "not_disclosed":
            note += "連結業績予想は開示しておりません。\n"
        self.fragments.extend(((note, 54, 111), (_EPS_PLAN + _EPS_NOTE, 68, 96)))
        if case == "rotated":
            self.rotation = 90
        if case == "malformed_cropbox":
            self.cropbox = None
        if case == "wrong_issuer":
            self.fragments[0] = (cover.replace("9999", "9998"), 54, 720)
        self.case = case

    def extract_text(self, *, visitor_text=None):
        if visitor_text is not None:
            self.visits += 1
            if self.case == "missing_positions":
                return "".join(text for text, _, _ in self.fragments)
            if self.case == "visitor_error":
                raise ValueError("position unavailable")
            if self.case == "visitor_type_error":
                raise TypeError("position unavailable")
            for i, (text, x, y) in enumerate(self.fragments):
                cm = [1, 0, 0, -1, 54, 200] if 2 <= i <= 25 else [1, 0, 0, 1, 0, 0]
                if i == 2 and self.case == "nonfinite":
                    x = float("nan")
                if i == 2 and self.case == "sheared":
                    cm[1] = 1
                if i == 2 and self.case == "mismatched_stream":
                    text = "異なる文字"
                tm = [1, 0, 0, -1, x - 54, 200 - y] if 2 <= i <= 25 else [1, 0, 0, 1, x, y]
                visitor_text(text, cm, tm, None, 9)
        return "".join(text for text, _, _ in self.fragments)


@pytest.mark.parametrize(
    ("case", "state", "visits"),
    [
        ("actual_geometry", "point", 1),
        ("foreign_above_title", None, 1),
        ("foreign_section", None, 1),
        ("misaligned_units", None, 1),
        ("moved_withdrawal", None, 1),
        ("second_header", None, 0),
        ("malformed_cell", None, 0),
        ("duplicate_row", None, 0),
        ("wrong_year", None, 0),
        ("wrong_issuer", None, 0),
        ("next_page", None, 0),
        ("wrong_note", None, 1),
        ("rotated", None, 0),
        ("nonfinite", None, 1),
        ("sheared", None, 1),
        ("mismatched_stream", None, 1),
        ("missing_positions", None, 1),
        ("visitor_error", None, 1),
        ("visitor_type_error", None, 1),
        ("malformed_cropbox", None, 0),
        ("withdrawn", "withdrawn", 0),
        ("not_disclosed", "not_disclosed", 0),
    ],
)
def test_annual_pdf_reordered_table_requires_native_physical_evidence(
    monkeypatch, case, state, visits
):
    page = _ReorderedPage(case)
    monkeypatch.setattr("pypdf.PdfReader", lambda _: SimpleNamespace(pages=[page]))
    item = extract_forecast_pdf(
        content=b"%PDF-fixture",
        source_url="https://www2.jpx.co.jp/disc/99990/140120261112576678.pdf",
        received_at=datetime(2026, 12, 24, tzinfo=UTC),
        bundle_id="bundle",
        resource_name="forecast:20261112576678",
    )
    assert item.kind == state
    assert page.visits == visits
    if case in {
        "actual_geometry",
        "visitor_error",
        "visitor_type_error",
        "malformed_cropbox",
        "missing_positions",
        "mismatched_stream",
    }:
        assert item.dividend_split_basis
        assert item.dividend_split_basis.annual_before_split_yen == 96
    if state == "point":
        assert [bound.lower for bound in item.bounds] == [19304, 1509, 1469, 933, 157.39]
        assert item.eps_split_basis
        assert item.eps_split_basis.before_eps_yen == 314.77
        assert item.eps_split_basis.after_eps_yen == 157.39
        # The identical text alone is not proof of a table belonging to that heading.
        assert extract_forecast_pages(evidence(), [page.extract_text()]).kind is None
    else:
        assert not item.bounds


def test_native_correctly_ordered_annual_table_does_not_read_positions(monkeypatch):
    page = _ReorderedPage("actual_geometry")
    page.fragments.insert(1, page.fragments.pop(page.fragments.index(page.heading)))
    monkeypatch.setattr("pypdf.PdfReader", lambda _: SimpleNamespace(pages=[page]))
    item = extract_forecast_pdf(
        content=b"%PDF-fixture",
        source_url="https://www2.jpx.co.jp/disc/99990/140120261112576678.pdf",
        received_at=datetime(2026, 12, 24, tzinfo=UTC),
        bundle_id="bundle",
        resource_name="forecast:20261112576678",
    )
    assert item.kind == "point"
    assert page.visits == 0
