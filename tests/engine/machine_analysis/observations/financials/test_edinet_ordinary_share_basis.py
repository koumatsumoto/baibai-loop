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
)
from baibai_engine.machine_analysis.observations.financials.edinet_metrics.csv import (
    parse_csv_zip_metric_record,
)
from baibai_engine.machine_analysis.observations.financials.edinet_metrics.revision import (
    EDINET_METRIC_REVISION,
)
from baibai_engine.machine_analysis.observations.financials.edinet_metrics.service import (
    _metric_record_payload,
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
    with pytest.raises(ValueError, match="Field required"):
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
