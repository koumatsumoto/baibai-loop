"""Ordinary share evidence is a period-end observation, not a blank-to-zero rule."""

import json
from dataclasses import asdict, replace
from datetime import UTC, date, datetime
from hashlib import sha256
from pathlib import Path

import pytest
from tests.helpers.edinet_csv_zip import csv_archive

from baibai_engine.machine_analysis.models.company_financials.earnings import earnings_price
from baibai_engine.machine_analysis.models.company_financials.metrics.financial_snapshot import (
    build_financial_snapshot,
)
from baibai_engine.machine_analysis.models.company_financials.metrics.models import (
    DEFAULT_TTM_RULES,
)
from baibai_engine.machine_analysis.observations.financials.capital_action_pdf import CapitalAction
from baibai_engine.machine_analysis.observations.financials.edinet_decode import (
    decode_ordinary_share_basis,
    encode_ordinary_share_basis,
)
from baibai_engine.machine_analysis.observations.financials.edinet_metrics.csv import (
    parse_csv_zip_metric_record,
    read_csv_zip_rows,
)
from baibai_engine.machine_analysis.observations.financials.edinet_metrics.revision import (
    EDINET_METRIC_REVISION,
)
from baibai_engine.machine_analysis.observations.financials.edinet_metrics.service import (
    _metric_record_payload,
)
from baibai_engine.machine_analysis.observations.financials.edinet_metrics.share_basis import (
    ordinary_share_voting_bounds,
)
from baibai_engine.machine_analysis.observations.financials.edinet_metrics.store import (
    read_edinet_metric_baseline,
)
from baibai_engine.machine_analysis.observations.financials.edinet_metrics.write import (
    store_edinet_metrics,
)
from baibai_engine.machine_analysis.observations.financials.financial_documents import (
    normalize_financial_summary,
)
from baibai_engine.machine_analysis.observations.prices.price_models import (
    JQuantsAdjustmentFactorEvent,
    PriceBar,
)

AS_OF = date(2026, 12, 25)
PERIOD = date(2026, 9, 30)
START = date(2025, 10, 1)
FIXTURES = Path(__file__).parents[4] / "fixtures" / "edinet"

_CASES = [
    ("S100ZJGN", "373A", "120", "2025-09-01", "2026-08-31", "2026-11-25 16:00", 2587500),
    ("S100ZOJP", "621A", "120", "2025-10-01", "2026-09-30", "2026-12-23 14:39", 4159000),
    ("S100ZQHS", "622A", "120", "2025-10-01", "2026-09-30", "2026-12-24 15:30", 4686000),
    ("S100ZITA", "589A", "120", "2025-09-01", "2026-08-31", "2026-11-27 15:30", None),
    ("S100ZOJY", "625A", "120", "2025-10-01", "2026-09-30", "2026-12-17 15:46", None),
    ("S100ZK98", "414A", "120", "2025-09-01", "2026-08-31", "2026-11-26 15:00", None),
    ("S100ZHOQ", "5870", "160", "2026-04-01", "2027-03-31", "2026-11-13 15:35", None),
    ("S100YWD3", "149A", "160", "2026-01-01", "2026-12-31", "2026-08-13 16:00", None),
]
# S100ZK71 retains the observed header, counts and two independent notes;
# the body of the major shareholder table is synthetic (no names/addresses).
_MAJOR_CASE = ("S100ZK71", "369A", "120", "2025-09-01", "2026-08-31", "2026-11-26 15:33", 4246500)


def _parse(case, content=None):
    doc, ticker, kind, start, end, submitted, _ = case
    if content is None:
        content = csv_archive((FIXTURES / f"{doc}.tsv").read_text(), encoding="utf-16-le")
    return parse_csv_zip_metric_record(
        ticker=ticker,
        doc_id=doc,
        doc_type_code=kind,
        content=content,
        period_start=date.fromisoformat(start),
        period_end=date.fromisoformat(end),
        submit_datetime=submitted,
    )


@pytest.mark.parametrize("case", _CASES)
def test_native_annual_ordinary_share_proof(case):
    record = _parse(case)
    count = case[-1]
    basis = record.reported_ordinary_share_basis
    if count is None:
        assert basis is None
    else:
        assert basis is not None
        assert basis.issued_shares == basis.reported_filing_date_shares == count
        assert basis.treasury_shares == 0
        assert basis.method == "annual_note_no_treasury"
        assert encode_ordinary_share_basis(basis) == asdict(basis)


@pytest.mark.parametrize(
    ("doc", "period", "filed", "lower", "upper", "filed_shares", "odd", "votes"),
    [
        ("S100ZHOQ", "2026-09-30", "2026-11-13", 5_329_200, 5_332_100, 5_332_100, 2900, 53292),
        ("S100YWD3", "2026-06-30", "2026-08-13", 3_271_800, 3_274_620, 3_414_620, 2820, 32718),
    ],
)
def test_native_interim_voting_ordinary_share_bounds(
    doc, period, filed, lower, upper, filed_shares, odd, votes
):
    raw = (FIXTURES / f"{doc}.tsv").read_text(encoding="utf-8-sig")
    rows = read_csv_zip_rows(csv_archive(raw, encoding="utf-16-le"))
    result = ordinary_share_voting_bounds(
        rows, period_end=date.fromisoformat(period), filed_on=date.fromisoformat(filed)
    )
    assert result is not None
    assert (
        result.ordinary_shares_ex_treasury_lower_bound,
        result.ordinary_shares_ex_treasury_upper_bound,
    ) == (lower, upper)
    assert result.reported_filing_date_ordinary_shares == filed_shares
    assert (
        result.reported_odd_lot_ordinary_shares,
        result.reported_other_voting_rights,
        result.unit_shares,
    ) == (odd, votes, 100)
    assert (result.measurement_date, result.filing_date) == (
        date.fromisoformat(period),
        date.fromisoformat(filed),
    )
    # Explicit upper/lower bounds are not an observed treasury balance.
    assert "treasury_shares" not in result.model_dump()
    case = next(c for c in _CASES if c[0] == doc)
    assert _parse(case).reported_ordinary_share_basis is None


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("2026年９月30日現在", "2026年９月29日現在"),
        ("5,329,200", "5,329,100"),
        ("単元株式数は100株", "単元株式数は10株"),
        ("普通株式53,292", "優先株式53,292"),
        ("発行済株式総数5,332,100", "発行済株式総数5,332,200"),
        ("Japan GAAP", "IFRS"),
        ('"false"', '"true"'),
    ],
)
def test_voting_bounds_reject_an_unmatched_period_amount_class_or_basis(old, new):
    raw = (FIXTURES / "S100ZHOQ.tsv").read_text(encoding="utf-8-sig")
    assert old in raw
    assert (
        ordinary_share_voting_bounds(
            read_csv_zip_rows(csv_archive(raw.replace(old, new), encoding="utf-16-le")),
            period_end=PERIOD,
            filed_on=date(2026, 11, 13),
        )
        is None
    )


def test_voting_bounds_reject_conflicting_native_text_or_another_share_class():
    raw = (FIXTURES / "S100ZHOQ.tsv").read_text(encoding="utf-8-sig")
    rows = read_csv_zip_rows(csv_archive(raw, encoding="utf-16-le"))
    other_class = next(
        r
        for r in rows
        if "NumberOfIssuedSharesAsOfFiscalYearEnd" in r["要素ID"]
        and r["コンテキストID"] == "FilingDateInstant_OrdinaryShareMember"
    )
    conflicting = next(
        r for r in rows if r["要素ID"] == "jpcrp_cor:IssuedSharesVotingRightsTextBlock"
    )
    for additional in (
        {**other_class, "コンテキストID": "FilingDateInstant_ClassAMember", "値": "1"},
        {**conflicting, "値": conflicting["値"].replace("5,329,200", "5,329,000")},
    ):
        assert (
            ordinary_share_voting_bounds(
                [*rows, additional], period_end=PERIOD, filed_on=date(2026, 11, 13)
            )
            is None
        )


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("２．自己株式に関する事項該当事項はありません。", "２．自己株式に関する事項不明。"),
        ("CurrentYearDuration_NonConsolidatedMember", "Prior1YearDuration_NonConsolidatedMember"),
        ("FilingDateInstant_OrdinaryShareMember", "FilingDateInstant_ClassAMember"),
        ('"2026-09-30"', '"2026-09-29"'),
        ('"Japan GAAP"', '"IFRS"'),
    ],
)
def test_unsupported_note_or_basis_never_proves_zero(old, new):
    raw = (FIXTURES / "S100ZQHS.tsv").read_text()
    assert old in raw
    content = csv_archive(raw.replace(old, new), encoding="utf-16-le")
    assert _parse(_CASES[2], content).reported_ordinary_share_basis is None


def test_nonzero_other_share_class_contradicts_totals():
    raw = (FIXTURES / "S100ZQHS.tsv").read_text()
    extra = next(
        line
        for line in raw.splitlines()
        if "NumberOfIssuedSharesAsOfFiscalYearEndIssuedSharesTotalNumberOfSharesEtc" in line
        and "FilingDateInstant_OrdinaryShareMember" in line
    )
    extra = extra.replace("FilingDateInstant_OrdinaryShareMember", "FilingDateInstant_ClassAMember")
    extra = extra.replace('"4686000"', '"200"')
    assert (
        _parse(
            _CASES[2], csv_archive(raw + extra + "\n", encoding="utf-16-le")
        ).reported_ordinary_share_basis
        is None
    )


def test_native_annual_dated_major_shareholders_proof():
    record = _parse(_MAJOR_CASE)
    basis = record.reported_ordinary_share_basis
    assert basis is not None
    assert basis.issued_shares == basis.reported_filing_date_shares == 4246500
    assert basis.treasury_shares == 0
    assert basis.method == "annual_major_shareholders_no_treasury"
    assert basis.source_context == "FilingDateInstant"
    assert decode_ordinary_share_basis(encode_ordinary_share_basis(basis)) == basis


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("2026年８月31日現在", "2026年８月30日現在"),
        ("株主例", "2026年11月26日現在株主例"),
        (
            "当社は、自己株式を保有しておりません。",
            "当社の親会社は、自己株式を保有しておりません。",
        ),
        ("当社は、自己株式を保有しておりません。", "前期は、自己株式を保有しておりません。"),
        (
            "当社は、自己株式を保有しておりません。",
            "当社は、自己株式を保有しておりません。が、今期は保有。",
        ),
        (
            "小数点第３位を四捨五入しております。",
            "小数点第３位を四捨五入しております。３．自己株式を保有。",
        ),
        ("自己株式    普通株式－－－－", "自己株式    普通株式－－－100"),
        ("合計4,231,00015,500－4,246,500", "合計4,231,00014,500－4,246,500"),
        ("合計4,231,00015,500－4,246,500", "合計4,231,00015,500－4,246,400"),
        ("4,231,00015,500－4,246,500", "423100015500－4,246,500"),
        ("新株予約権の行使による増加15,500株", "新株予約権の行使による増加14,500株"),
        ("CurrentYearDuration_NonConsolidatedMember", "Prior1YearDuration_NonConsolidatedMember"),
        ("FilingDateInstant_OrdinaryShareMember", "FilingDateInstant_ClassAMember"),
        ('"Japan GAAP"', '"IFRS"'),
        ('"false"', '"true"'),
    ],
)
def test_major_shareholders_proof_requires_both_unambiguous_current_notes(old, new):
    raw = (FIXTURES / "S100ZK71.tsv").read_text()
    assert old in raw
    content = csv_archive(raw.replace(old, new), encoding="utf-16-le")
    assert _parse(_MAJOR_CASE, content).reported_ordinary_share_basis is None


def test_major_shareholders_proof_rejects_missing_or_conflicting_rows():
    raw = (FIXTURES / "S100ZK71.tsv").read_text()
    major = next(
        line for line in raw.splitlines() if "jpcrp_cor:MajorShareholdersTextBlock" in line
    )
    ordinary = next(
        line
        for line in raw.splitlines()
        if "NumberOfIssuedSharesAsOfFiscalYearEndIssuedSharesTotalNumberOfSharesEtc" in line
        and "FilingDateInstant_OrdinaryShareMember" in line
    )
    for variant in (
        raw.replace(major + "\n", ""),
        raw + major.replace("保有しておりません。", "保有しております。") + "\n",
        raw + ordinary.replace("OrdinaryShareMember", "ClassAMember") + "\n",
        raw + ordinary.replace('"4246500"', '"4246501"') + "\n",
    ):
        content = csv_archive(variant, encoding="utf-16-le")
        assert _parse(_MAJOR_CASE, content).reported_ordinary_share_basis is None


def test_original_annual_note_still_takes_precedence():
    raw = (FIXTURES / "S100ZK71.tsv").read_text()
    note = next(
        line
        for line in raw.splitlines()
        if "NotesRegardingIssuedSharesAndTreasurySharesTextBlock" in line
    )
    old_shape = "１．発行済株式に関する事項 普通株式4,246,500株。２．自己株式に関する事項該当事項はありません。"
    replacement = note.rsplit("\t", 1)[0] + f'\t"{old_shape}"'
    content = csv_archive(raw.replace(note, replacement), encoding="utf-16-le")
    basis = _parse(_MAJOR_CASE, content).reported_ordinary_share_basis
    assert basis is not None
    assert basis.method == "annual_note_no_treasury"
    assert basis.source_context == "CurrentYearDuration_NonConsolidatedMember"


def test_major_shareholders_method_and_context_have_to_match():
    previous = _parse(_CASES[2]).reported_ordinary_share_basis
    current = _parse(_MAJOR_CASE).reported_ordinary_share_basis
    assert previous is not None
    assert current is not None
    for basis, wrong in ((previous, current), (current, previous)):
        payload = encode_ordinary_share_basis(basis)
        payload["source_context"] = wrong.source_context
        with pytest.raises(ValueError, match="method and context differ"):
            decode_ordinary_share_basis(payload)


def _jq(**overrides):
    raw = {
        "Code": "622A0",
        "DiscDate": "2026-11-13",
        "DiscTime": "15:30:00",
        "DiscNo": "20261111574410",
        "DocType": "FYFinancialStatements_NonConsolidated_JP",
        "CurPerType": "FY",
        "CurPerSt": "2025-10-01",
        "CurPerEn": "2026-09-30",
        "CurFYEn": "2026-09-30",
        "ShOutFY": "4686000",
        "TrShFY": "",
        "NP": "204000000",
    }
    raw.update(overrides)
    row = normalize_financial_summary(raw)
    assert row is not None
    return row


def _pair(rows, record, adjustments=(), actions=()):
    price = PriceBar(date(2026, 12, 24), 423.0, None)
    earnings = earnings_price(
        rows,
        adjusted_price=price,
        adjustment_events=adjustments,
        as_of=AS_OF,
        ttm_rules=DEFAULT_TTM_RULES,
        edinet=record,
        capital_actions=actions,
    )
    financial = build_financial_snapshot(
        423.0,
        rows,
        record,
        DEFAULT_TTM_RULES,
        adjustment_events=adjustments,
        asof_date=AS_OF,
        capital_actions=actions,
    )
    assert earnings.shares_ex_treasury == financial.shares_ex_treasury
    assert earnings.market_cap_yen == financial.market_cap
    assert earnings.capital_basis_source == financial.capital_basis_source
    return earnings, financial


def _major_jq(**overrides):
    source = {
        "Code": "369A0",
        "DiscDate": "2026-10-15",
        "DiscNo": "20261015551313",
        "CurPerSt": "2025-09-01",
        "CurPerEn": "2026-08-31",
        "CurFYEn": "2026-08-31",
        "ShOutFY": "4246500",
        "NP": "574893000",
    }
    return _jq(**(source | overrides))


def test_dated_major_shareholder_evidence_completes_exact_same_period_price_pair():
    content = csv_archive((FIXTURES / "S100ZK71.tsv").read_text(), encoding="utf-16-le")
    record = _parse(_MAJOR_CASE, content)
    assert record.reported_ordinary_share_basis is not None
    row = _major_jq()
    before, _ = _pair([row], replace(record, reported_ordinary_share_basis=None))
    after, _ = _pair([row], record)
    assert before.market_cap_yen is None
    assert after.market_cap_yen == 4246500 * 423
    assert after.shares_ex_treasury == 4246500
    assert after.capital_basis_source is not None
    assert after.capital_basis_source["period_end"] == "2026-08-31"
    assert after.capital_basis_source["source_element"] == "jpcrp_cor:MajorShareholdersTextBlock"
    assert after.capital_basis_source["source_context"] == "FilingDateInstant"
    assert after.capital_basis_source["source_archive_sha256"] == sha256(content).hexdigest()
    assert after.capital_basis_source["method"] == "annual_major_shareholders_no_treasury"
    assert after.profit_ttm_yen == before.profit_ttm_yen
    assert row.treasury_shares is None


@pytest.mark.parametrize(
    "rows",
    [
        [_major_jq(ShOutFY="4246501")],
        [_major_jq(TrShFY="0")],
        [_major_jq(TrShFY="10")],
        [replace(_major_jq(), unresolved_actual_fields=("treasury_shares",))],
        [_major_jq(DocType="FYFinancialStatements_Consolidated_JP")],
        [
            _major_jq(),
            _major_jq(
                DiscDate="2026-12-20",
                DiscNo="20261220570001",
                CurPerSt="2026-09-01",
                CurPerEn="2026-11-30",
                CurPerType="1Q",
                CurFYEn="2027-08-31",
                ShOutFY="4246500",
            ),
        ],
    ],
)
def test_major_shareholders_evidence_preserves_jq_source_barriers(rows):
    earnings, _ = _pair(rows, _parse(_MAJOR_CASE))
    assert earnings.capital_basis_source is None


def test_evidence_completes_only_the_same_period_current_price_pair(tmp_path):
    content = csv_archive((FIXTURES / "S100ZQHS.tsv").read_text(), encoding="utf-16-le")
    source = _parse(_CASES[2], content)
    assert source.reported_ordinary_share_basis is not None
    assert source.reported_ordinary_share_basis.archive_sha256 == sha256(content).hexdigest()
    path = tmp_path / "market.sqlite"
    payload = _metric_record_payload(
        source, extractor_revision=EDINET_METRIC_REVISION, source_document_revision="a" * 64
    )
    store_edinet_metrics(path, AS_OF, [payload])
    baseline = read_edinet_metric_baseline(path, AS_OF)
    assert baseline is not None
    persisted = baseline.rows["622A"].record
    assert persisted.reported_ordinary_share_basis == source.reported_ordinary_share_basis
    row = _jq()
    before, original = _pair([row], replace(persisted, reported_ordinary_share_basis=None))
    after, financial = _pair([row], persisted)
    assert before.market_cap_yen is None
    assert after.market_cap_yen == 4686000 * 423
    assert after.earnings_yield == pytest.approx(204000000 / after.market_cap_yen)
    assert after.profit_ttm_yen == before.profit_ttm_yen
    assert after.profit_components == before.profit_components
    assert after.capital_basis_source is not None
    assert after.capital_basis_source["source_doc_id"] == "S100ZQHS"
    assert after.capital_basis_source["source_archive_sha256"] == sha256(content).hexdigest()
    assert financial.per_trailing == pytest.approx(after.market_cap_yen / 204000000)
    assert financial.pbr == original.pbr
    assert row.treasury_shares is None
    assert row.document_payload is not None
    assert json.loads(row.document_payload)["TrShFY"] == ""


@pytest.mark.parametrize(
    "rows",
    [
        [_jq(ShOutFY="4686001")],
        [_jq(TrShFY="invalid")],
        [_jq(CurPerSt="2025-09-01")],
        [_jq(DocType="FYFinancialStatements_Consolidated_JP")],
        [
            _jq(),
            _jq(
                DiscDate="2026-12-20",
                DiscNo="20261220570001",
                CurPerSt="2026-10-01",
                CurPerEn="2026-12-15",
                CurPerType="1Q",
                CurFYEn="2027-09-30",
                ShOutFY="",
            ),
        ],
        [
            _jq(),
            replace(_jq(DiscNo="20261111574411"), unresolved_actual_fields=("treasury_shares",)),
        ],
    ],
)
def test_missing_or_conflicting_current_capital_cannot_be_reconstructed(rows):
    earnings, _ = _pair(rows, _parse(_CASES[2]))
    assert earnings.capital_basis_source is None


def test_old_treasury_is_not_reused_but_new_exact_pair_can_be_completed():
    old = _jq(
        DiscDate="2025-11-13",
        DiscNo="20251113570001",
        CurPerSt="2024-10-01",
        CurPerEn="2025-09-30",
        CurFYEn="2025-09-30",
        TrShFY="100",
    )
    current = _jq()
    earnings, _ = _pair([old, current], _parse(_CASES[2]))
    assert earnings.shares_ex_treasury == 4686000
    assert earnings.capital_basis_source is not None
    earnings, _ = _pair([_jq(TrShFY="100")], _parse(_CASES[2]))
    assert earnings.shares_ex_treasury == 4685900
    assert earnings.capital_basis_source is None


def test_later_split_or_future_filing_cannot_use_period_ordinary_pair():
    row = _jq()
    record = _parse(_CASES[2])
    after, _ = _pair([row], record, [JQuantsAdjustmentFactorEvent("622A", date(2026, 12, 1), 0.5)])
    assert after.capital_basis_source is None
    future, _ = _pair([row], replace(record, source_submit_datetime="2026-12-26 15:30"))
    assert future.capital_basis_source is None


@pytest.mark.parametrize("field", ["treasury_shares", "source_context", "method"])
def test_partial_persisted_evidence_is_not_an_implicit_zero(field):
    basis = _parse(_CASES[2]).reported_ordinary_share_basis
    assert basis is not None
    payload = asdict(basis)
    payload.pop(field)
    with pytest.raises(ValueError, match=r"Field required|Unable to extract tag"):
        decode_ordinary_share_basis(payload)


def test_later_issued_share_action_remains_a_capital_basis_barrier():
    action = CapitalAction(
        ticker="622A",
        issued_shares=4700000,
        effective_date=date(2026, 12, 1),
        received_at=datetime(2026, 12, 1, tzinfo=UTC),
        source_url="https://example.test/source.pdf",
        source_sha256="a" * 64,
        disclosure_number="20261201570000",
        description="test action",
    )
    after, _ = _pair([_jq()], _parse(_CASES[2]), actions=[action])
    assert after.capital_basis_source is None
    assert after.shares_ex_treasury is None
    assert after.unavailable_reason == "indeterminate_treasury_after_capital_action"


@pytest.mark.parametrize("value", [1, False, "0"])
def test_persisted_zero_has_to_be_an_explicit_valid_number(value):
    basis = _parse(_CASES[2]).reported_ordinary_share_basis
    assert basis is not None
    payload = asdict(basis)
    payload["treasury_shares"] = value
    with pytest.raises(ValueError, match="treasury_shares"):
        decode_ordinary_share_basis(payload)


@pytest.mark.parametrize(
    ("other", "expected"),
    [
        ({"TrShFY": "invalid"}, None),
        ({"TrShFY": "invalid", "DiscTime": ""}, None),
        ({"TrShFY": "invalid", "DiscTime": "15:29:00"}, 4686000),
        ({"TrShFY": "invalid", "DiscTime": "15:31:00"}, None),
        ({"ShOutFY": "", "TrShFY": "invalid"}, None),
        ({"ShOutFY": "", "TrShFY": "invalid", "NP": ""}, None),
        ({"ShOutFY": "invalid"}, None),
        ({"ShOutFY": ""}, 4686000),
        ({"DiscTime": ""}, 4686000),
        ({"DiscTime": "15:31:00"}, 4686000),
        ({"TrShFY": "0"}, 4686000),
        ({"TrShFY": "1"}, 4685999),
        ({}, 4686000),
    ],
)
def test_same_period_edinet_fallback_keeps_source_cohort_and_order_independent(other, expected):
    record = _parse(_CASES[2])
    original = _jq()
    peer = _jq(**({"DiscNo": "20261111574411"} | other))
    for rows in ([original, peer], [peer, original]):
        earnings, financial = _pair(rows, record)
        assert earnings.shares_ex_treasury == expected
        assert financial.market_cap == (None if expected is None else expected * 423)
        if expected is None or other.get("TrShFY") in ("0", "1"):
            assert earnings.capital_basis_source is None
        else:
            # A known later revision wins; equal/unknown time only chooses a
            # stable locator after both raw documents agree.
            witness = peer if other.get("DiscTime") == "15:31:00" else original
            assert (
                earnings.capital_basis_source["jquants_disclosure_number"]
                == witness.disclosure_number
            )
            assert (
                earnings.capital_basis_source["jquants_document_payload_sha256"]
                == sha256(witness.document_payload.encode()).hexdigest()
            )


def test_agreeing_gross_without_one_raw_source_or_reporting_basis_cannot_complete_pair():
    record = _parse(_CASES[2])
    original = _jq()
    for peer in (
        replace(_jq(DiscNo="20261111574411"), document_payload=None),
        replace(_jq(DiscNo="20261111574411"), disclosure_number=None),
        _jq(DiscNo="20261111574411", DocType="FYFinancialStatements_Consolidated_JP"),
    ):
        for rows in ([original, peer], [peer, original]):
            result, _ = _pair(rows, record)
            assert result.shares_ex_treasury is None
            assert result.capital_basis_source is None
