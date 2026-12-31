"""Explicitly disclosed pre-split annual dividends are independent of earnings."""

from dataclasses import asdict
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
    ForecastPdfEvidence,
    extract_forecast_pages,
)
from baibai_engine.machine_analysis.observations.prices.price_models import (
    JQuantsAdjustmentFactorEvent,
)

ASOF = date(2026, 12, 27)
EFFECTIVE = date(2027, 1, 1)
YEAR = "2027年3月期(予想)"
PLAN = "2027年1月1日付で普通株式1株につき3株の割合で株式分割を行います。"
PILLAR = (
    f"{YEAR}の1株当たり期末配当金については、当該株式分割の影響を考慮した金額を記載し、"
    f"年間配当金合計は「－」と記載しています。当該株式分割を考慮しない場合の{YEAR}の"
    "期末配当金は144円00銭、年間配当金は287円00銭となります。"
)


def pdf(note: str, *, plan: str = PLAN, eps: str = "239.05") -> ForecastPdfEvidence:
    base = ForecastPdfEvidence(
        ticker="9999",
        disclosure_number="latest",
        source_url="https://example.test/latest.pdf",
        source_sha256="1" * 64,
        bundle_id="test",
        resource_name="forecast:latest",
        received_at=datetime(2026, 12, 27, tzinfo=UTC),
    )
    first = (
        "2026年11月12日\nコード番号 9999\n"
        "2Q決算短信〔日本基準〕(連結)\n百万円未満切捨て\n"
        "2.配当の状況\n直近に公表されている配当予想からの修正の有無：有\n"
        + plan
        + note
        + "\n3.2027年3月期の連結業績予想(2026年4月1日～2027年3月31日)\n"
        "売上高 営業利益 経常利益 親会社株主に帰属する当期純利益 1株当たり当期純利益\n"
        "百万円 % 百万円 % 百万円 % 百万円 % 円 銭\n"
        f"通期 90,000 51.3 23,500 94.1 23,500 81.5 16,400 83.4 {eps}\n"
    )
    return extract_forecast_pages(base, [first])


@pytest.mark.parametrize(
    ("note", "amount"),
    [
        (PILLAR, 287.0),
        (
            (
                f"{YEAR}の1株当たり期末配当金については、株式分割の影響を考慮した金額を記載し、"
                "年間配当金合計は「－」として記載しております。なお、株式分割の影響を考慮しない場合の"
                "期末配当金の金額は48円00銭、年間配当金合計の金額は96円00銭となります。"
            ),
            96.0,
        ),
        (
            (
                f"{YEAR}の1株当たり期末配当金については、当該株式分割を考慮した金額を記載し、"
                f"年間配当金合計は「－」と記載しております。なお、当該株式分割を考慮しない場合の"
                f"{YEAR}の1株当たり年間配当金は43円00銭となります。"
            ),
            43.0,
        ),
        (
            PILLAR.replace("144円00銭、年間配当金は287円00銭", "105円、年間配当金は205円").replace(
                "。当該株式分割を", "。株式分割を"
            ),
            205.0,
        ),
    ],
)
def test_disclosed_annual_note_not_derived_from_payments(note, amount):
    item = pdf(note)
    assert item.kind == "point"
    assert item.bounds[-1].lower == 239.05
    assert item.eps_split_basis is None
    assert item.dividend_split_basis is not None
    assert item.dividend_split_basis.model_dump() == {
        "annual_before_split_yen": amount,
        "effective_on": EFFECTIVE,
        "before_units": 1,
        "after_units": 3,
    }


@pytest.mark.parametrize(
    "note",
    [
        PILLAR.replace("、年間配当金は287円00銭", ""),
        PILLAR.replace("2027年3月期", "2026年3月期"),
        PILLAR + PILLAR.replace("287円00銭", "290円00銭"),
    ],
)
def test_missing_wrong_period_or_competing_annual_note_has_no_new_observation(note):
    item = pdf(note)
    assert item.kind == "point"
    assert item.dividend_split_basis is None


def stmt(number, day, *, annual):
    return normalize_financial_summary(
        document(
            number,
            day=day,
            DocType="2QFinancialStatements_Consolidated_JP",
            CurPerType="2Q",
            CurFYSt="2026-04-01",
            CurFYEn="2027-03-31",
            CurPerSt="2026-04-01",
            CurPerEn="2026-09-30",
            FEPS="239.05",
            FNP="16400000000",
            FOdP="23500000000",
            FDivAnn=annual,
            FDivFY="48.0",
            Div2Q="143.0",
            ShOutFY="25042406",
            TrShFY="2174379",
            AvgSh="22864221",
        )
    )


def snapshot(rows, pdfs, day=ASOF):
    assert all(rows)
    return build_financial_snapshot(
        9630,
        FinancialDocumentsAt(rows, day, forecast_pdfs=pdfs),
        None,
        DEFAULT_TTM_RULES,
        adjustment_events=(),
        asof_date=day,
    )


def test_same_document_annual_dividend_source_replaces_only_dividend_fields():
    item = pdf(PILLAR)
    raw = [stmt("old", "2026-08-06", annual="245"), stmt("latest", "2026-11-12", annual="")]
    baseline = snapshot(raw, [item.model_copy(update={"dividend_split_basis": None})])
    result = snapshot(raw, [item])
    assert baseline.dps_forecast_annual == 245
    assert result.dps_forecast_annual == 287
    assert result.dividend_forecast_source["disclosure_number"] == "latest"
    assert result.dividend_forecast_source["pdf_source_sha256"] == item.source_sha256
    assert result.dividend_forecast_source["dps_share_basis"] == "issuer_before_split_unit"
    old, current = asdict(baseline), asdict(result)
    assert {key for key in old if old[key] != current[key]} == {
        "dps_forecast_annual",
        "dividend_forecast_source",
    }
    # The issuer did not disclose an annual amount on the new share unit.
    after = snapshot(raw, [item], EFFECTIVE)
    assert after.dps_forecast_annual is None
    assert after.dividend_forecast_source["status"] == "unresolved"
    assert after.dividend_forecast_source["pdf_source_sha256"] == item.source_sha256


def test_unbound_or_missing_explicit_annual_keeps_native_carry():
    raw = [stmt("old", "2026-08-06", annual="245"), stmt("latest", "2026-11-12", annual="")]
    item = pdf(PILLAR)
    for proof in (
        item.model_copy(update={"disclosure_number": "other"}),
        item.model_copy(update={"period_end": date(2027, 6, 30)}),
        pdf(PILLAR.replace("、年間配当金は287円00銭", "")),
    ):
        result = snapshot(raw, [proof])
        assert result.dps_forecast_annual == 245
        assert result.dividend_forecast_source["disclosure_number"] == "old"


def test_native_annual_conflict_does_not_invent_agreement():
    raw = [stmt("old", "2026-08-06", annual="245"), stmt("latest", "2026-11-12", annual="286")]
    item = pdf(PILLAR)
    result = snapshot(raw, [item])
    assert result.dps_forecast_annual is None
    assert result.dividend_forecast_source["status"] == "unresolved"
    assert result.dividend_forecast_source["disclosure_number"] == "latest"
    assert result.forecast_profit_yen == 16_400_000_000


@pytest.mark.parametrize(("other_amount", "expected"), [("287", 287), ("290", None)])
@pytest.mark.parametrize("reverse", [False, True])
def test_simultaneous_native_dividend_values_do_not_hide_the_pdf_source(
    other_amount, expected, reverse
):
    item = pdf(PILLAR)
    raw = [
        stmt("latest", "2026-11-12", annual=""),
        stmt("same-time", "2026-11-12", annual=other_amount),
    ]
    if reverse:
        raw.reverse()
    result = snapshot(raw, [item])
    assert result.dps_forecast_annual == expected
    assert result.dividend_forecast_source["status"] == (
        "confirmed" if expected is not None else "unresolved"
    )
    assert result.dividend_forecast_source["pdf_source_sha256"] == item.source_sha256


def test_same_document_conflicting_pdf_annuals_remain_unresolved():
    item = pdf(PILLAR)
    assert item.dividend_split_basis is not None
    other = item.model_copy(
        update={
            "source_sha256": "2" * 64,
            "dividend_split_basis": item.dividend_split_basis.model_copy(
                update={"annual_before_split_yen": 290.0}
            ),
        }
    )
    result = snapshot([stmt("latest", "2026-11-12", annual="")], [item, other])
    assert result.dps_forecast_annual is None
    assert result.dividend_forecast_source["status"] == "unresolved"


def test_new_fiscal_period_does_not_revive_old_explicit_pdf_dividend():
    old = stmt("latest", "2026-11-12", annual="")
    new = normalize_financial_summary(
        document(
            "new-year",
            day="2027-05-15",
            DocType="1QFinancialStatements_Consolidated_JP",
            CurFYSt="2027-04-01",
            CurFYEn="2028-03-31",
            CurPerSt="2027-04-01",
            CurPerEn="2027-06-30",
            FDivAnn="",
        )
    )
    result = snapshot([old, new], [pdf(PILLAR)], date(2027, 6, 30))
    assert result.dps_forecast_annual is None
    assert result.dividend_forecast_source["period_end"] == "2028-03-31"


def test_unknown_ex_rights_factor_before_legal_date_does_not_create_new_unit_dividend():
    item = pdf(PILLAR)
    doc = stmt("latest", "2026-11-12", annual="")
    assert doc is not None
    day = date(2026, 12, 29)
    result = build_financial_snapshot(
        3210,
        FinancialDocumentsAt([doc], day, forecast_pdfs=[item]),
        None,
        DEFAULT_TTM_RULES,
        adjustment_events=[JQuantsAdjustmentFactorEvent("9999", day, None, "1")],
        asof_date=day,
    )
    assert result.dps_forecast_annual is None
    assert result.dividend_forecast_source["status"] == "unresolved"


def test_malformed_annual_dividend_note_does_not_suppress_sound_earnings():
    item = pdf(PILLAR.replace("287円00銭", "2,87円00銭"))
    assert item.kind == "point"
    assert item.bounds[-1].lower == 239.05
    assert item.dividend_split_basis is None


def test_malformed_earnings_cell_does_not_discard_independent_dividend_note():
    item = pdf(PILLAR, eps="2,39.05")
    assert item.kind is None
    assert item.dividend_split_basis is not None
    raw = [stmt("old", "2026-08-06", annual="245"), stmt("latest", "2026-11-12", annual="")]
    result = snapshot(raw, [item])
    baseline = snapshot(raw, ())
    assert result.dps_forecast_annual == 287
    assert result.dividend_forecast_source["pdf_source_sha256"] == item.source_sha256
    assert result.earnings_forecast_source == baseline.earnings_forecast_source
    assert result.per_forward == baseline.per_forward
