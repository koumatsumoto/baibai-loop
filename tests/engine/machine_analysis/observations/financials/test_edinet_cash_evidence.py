"""Exact reported cash facts explain, rather than change, the reported totals."""

import json
from dataclasses import asdict, replace
from pathlib import Path

import pytest
from tests.helpers.edinet_csv_zip import csv_archive

from baibai_engine.machine_analysis.observations.financials.edinet_decode import (
    decode_reported_cash_flow_evidence,
    normalize_metric_record,
)
from baibai_engine.machine_analysis.observations.financials.edinet_metrics.csv import (
    parse_csv_zip_metric_record,
)

FIXTURES = Path(__file__).parents[4] / "fixtures" / "edinet" / "cash_evidence"
J = "jppfs_cor:"
IFRS = "jpigp_cor:"
PAID = J + "IncomeTaxesPaidOpeCF"
REFUND = J + "IncomeTaxesRefundOpeCF"
NET = J + "IncomeTaxesPaidRefundOpeCF"
RECEIPTS = J + "InterestAndDividendsIncomeReceivedOpeCFInvCF"
INTEREST = J + "InterestExpensesPaidOpeCFFinCF"
OCF = J + "NetCashProvidedByUsedInOperatingActivities"
CUR = "CurrentYearDuration"
SOLO = CUR + "_NonConsolidatedMember"


@pytest.mark.parametrize(
    ("doc", "ticker", "kind", "context", "cfo", "expected"),
    [
        (
            "S100ZPXW",
            "6466",
            "120",
            CUR,
            2_042_812_000,
            {
                PAID: (-256_649_000, "income_taxes_paid", "operating"),
                REFUND: (6_000, "income_taxes_refund", "operating"),
                RECEIPTS: (53_007_000, "interest_and_dividends_received", "operating_or_investing"),
                INTEREST: (-8_580_000, "interest_paid", "operating_or_financing"),
            },
        ),
        (
            "S100ZOJY",
            "625A",
            "120",
            SOLO,
            1_419_827_000,
            {
                NET: (123_210_000, "income_taxes_net", "operating"),
                J + "InterestIncomeReceivedOpeCF": (3_755_000, "interest_received", "operating"),
                INTEREST: (-9_920_000, "interest_paid", "operating_or_financing"),
            },
        ),
        (
            "S100YUKF",
            "2193",
            "160",
            "InterimDuration",
            654_982_000,
            {
                IFRS + "IncomeTaxesRefundPaidOpeCFIFRS": (
                    10_617_000,
                    "income_taxes_net",
                    "operating",
                ),
                IFRS + "InterestAndDividendsReceivedOpeCFIFRS": (
                    90_487_000,
                    "interest_and_dividends_received",
                    "operating",
                ),
                IFRS + "InterestPaidOpeCFIFRS": (-2_827_000, "interest_paid", "operating"),
            },
        ),
        (
            "S100ZK98",
            "414A",
            "120",
            CUR,
            2_320_000_000,
            {
                IFRS + "IncomeTaxesRefundPaidOpeCFIFRS": (
                    -556_000_000,
                    "income_taxes_net",
                    "operating",
                ),
                IFRS + "InterestAndDividendsReceivedInvCFIFRS": (
                    8_000_000,
                    "interest_and_dividends_received",
                    "investing",
                ),
                IFRS + "InterestPaidFinCFIFRS": (-109_000_000, "interest_paid", "financing"),
            },
        ),
        (
            "S100ZAUK",
            "2411",
            "160",
            "InterimDuration",
            216_000_000,
            {
                PAID: (-197_000_000, "income_taxes_paid", "operating"),
                RECEIPTS: (8_000_000, "interest_and_dividends_received", "operating_or_investing"),
                INTEREST: (-4_000_000, "interest_paid", "operating_or_financing"),
            },
        ),
        (
            "S100ZOFZ",
            "2122",
            "120",
            CUR,
            1_008_210_000,
            {
                PAID: (-198_571_000, "income_taxes_paid", "operating"),
                REFUND: (67_536_000, "income_taxes_refund", "operating"),
                RECEIPTS: (24_698_000, "interest_and_dividends_received", "operating_or_investing"),
                J + "ProceedsFromDividendsIncomeFromEquityMethodAffiliateOpeCF": (
                    29_351_000,
                    "equity_method_dividends_received",
                    "operating",
                ),
            },
        ),
        (
            "S100ZOAI",
            "4769",
            "120",
            CUR,
            428_742_000,
            {
                PAID: (-218_025_000, "income_taxes_paid", "operating"),
                RECEIPTS: (83_422_000, "interest_and_dividends_received", "operating_or_investing"),
            },
        ),
        (
            "S100Z38M",
            "3426",
            "120",
            SOLO,
            943_236_000,
            {
                NET: (-188_447_000, "income_taxes_net", "operating"),
                RECEIPTS: (56_480_000, "interest_and_dividends_received", "operating_or_investing"),
            },
        ),
    ],
)
def test_real_reported_facts_are_independent_of_cfo_and_fcf(
    doc, ticker, kind, context, cfo, expected
):
    native = (FIXTURES / f"{doc}.tsv").read_text()

    def parse(text):
        return parse_csv_zip_metric_record(
            ticker=ticker, doc_id=doc, doc_type_code=kind, content=csv_archive(text)
        )

    record = parse(native)
    assert record.ocf_ttm == cfo
    facts = record.reported_cash_flow_evidence
    assert facts is not None
    assert {fact.source_context for fact in facts} == {context}
    assert {
        fact.source_concept: (fact.amount_jpy, fact.kind, fact.role) for fact in facts
    } == expected
    # Removing only the retained lines leaves exactly the original financial
    # record (including ratios/quality/failures and capex/CFO/FCF) unchanged.
    base = parse(
        "\n".join(
            line
            for line in native.splitlines()
            if not any(line.startswith(f'"{name}"') for name in expected)
        )
    )
    assert replace(record, reported_cash_flow_evidence=None) == base
    assert decode_reported_cash_flow_evidence(json.dumps([asdict(fact) for fact in facts])) == facts
    assert tuple(fact.source_concept for fact in facts) == tuple(sorted(expected))


def parse(rows, *, standard="Japan GAAP", consolidated="true", doc_type="120", core=True):
    source = []
    if standard is not None:
        source.append(("jpdei_cor:AccountingStandardsDEI", "FilingDateInstant", "－", standard))
    if consolidated is not None:
        source.append(
            (
                "jpdei_cor:WhetherConsolidatedFinancialStatementsArePreparedDEI",
                "FilingDateInstant",
                "－",
                consolidated,
            )
        )
    if core:
        context = "InterimDuration" if doc_type in {"160", "170"} else CUR
        if consolidated == "false":
            context += "_NonConsolidatedMember"
        tag = IFRS + "NetCashProvidedByUsedInOperatingActivitiesIFRS" if standard == "IFRS" else OCF
        source.append((tag, context, "JPY", "100"))
    source.extend(rows)
    text = "要素ID\tコンテキストID\tユニットID\t値\n" + "\n".join("\t".join(row) for row in source)
    return parse_csv_zip_metric_record(
        ticker="0000", doc_id="S100TEST", doc_type_code=doc_type, content=csv_archive(text)
    )


@pytest.mark.parametrize(
    "wrong",
    [
        (PAID, "Prior1YearDuration", "JPY", "-20"),
        (PAID, "CurrentYearInstant", "JPY", "-20"),
        (PAID, CUR + "_SegmentMember", "JPY", "-20"),
        (PAID, SOLO, "JPY", "-20"),
        (PAID, CUR, "USD", "-20"),
        (PAID, CUR, "JPY", "－"),
        (PAID, CUR, "JPY", "NaN"),
        (PAID, CUR, "JPY", "inf"),
        (PAID.replace(J, "issuer:"), CUR, "JPY", "-20"),
        (J + "IncomeTaxes", CUR, "JPY", "20"),
        (IFRS + "IncomeTaxesPaidOpeCFIFRS", CUR, "JPY", "-20"),
    ],
)
def test_wrong_scope_concept_or_unresolved_not_numeric(wrong):
    assert parse([wrong]).reported_cash_flow_evidence is None


def test_duplicate_and_inconsistent_amounts_do_not_double_count_or_erase_good_concepts():
    a = (PAID, CUR, "JPY", "-20")
    b = (REFUND, CUR, "JPY", "-")
    c = (NET, CUR, "JPY", "-20")
    result = parse([c, a, b, a])
    facts = result.reported_cash_flow_evidence
    assert facts is not None
    assert len(facts) == 3
    assert [(fact.source_concept, fact.amount_jpy) for fact in facts] == sorted(
        [(PAID, -20), (REFUND, 0), (NET, -20)]
    )
    assert result.ocf_ttm == 100
    for conflicting in (
        (PAID, CUR, "USD", "-20"),
        (PAID, CUR, "JPY", "-21"),
        (PAID, CUR, "JPY", "－"),
    ):
        retained = parse([a, b, conflicting]).reported_cash_flow_evidence
        assert retained is not None
        assert len(retained) == 1
        assert retained[0].source_concept == REFUND


def test_cash_detail_cannot_establish_scope_or_a_current_cash_flow():
    row = (PAID, CUR, "JPY", "-20")
    assert parse([row], core=False).reported_cash_flow_evidence is None
    no_cfo = parse([row, (J + "NetSales", CUR, "JPY", "300")], core=False)
    assert no_cfo.consolidation_basis == "consolidated"
    assert no_cfo.reported_cash_flow_evidence is None
    solo = parse(
        [row, (OCF, SOLO, "JPY", "100"), (PAID, SOLO, "JPY", "-5")], consolidated=None, core=False
    )
    assert solo.consolidation_basis == "non_consolidated"
    facts = solo.reported_cash_flow_evidence
    assert facts is not None
    assert len(facts) == 1
    assert facts[0].source_context == SOLO
    assert facts[0].amount_jpy == -5
    assert parse([row], standard=None).reported_cash_flow_evidence is None
    prior_cfo = parse([row, (OCF, "Prior1YearDuration", "JPY", "100")], core=False)
    assert prior_cfo.reported_cash_flow_evidence is None
    ytd = parse(
        [(PAID, "CurrentYTDDuration", "JPY", "-20"), (OCF, "CurrentYTDDuration", "JPY", "100")],
        doc_type="140",
        core=False,
    )
    assert ytd.reported_cash_flow_evidence is None


def test_codec_keeps_fact_owner_and_rejects_inconsistent_payload():
    payload = {"source_concept": PAID, "source_context": CUR, "amount_jpy": -20}
    fact = decode_reported_cash_flow_evidence([payload])
    assert fact is not None
    assert fact[0].evidence_payload() == {
        **payload,
        "role": "operating",
        "kind": "income_taxes_paid",
    }
    assert decode_reported_cash_flow_evidence(None) is None
    assert decode_reported_cash_flow_evidence([]) is None
    for invalid in [
        [payload, payload],
        [payload, {**payload, "source_concept": REFUND, "source_context": SOLO}],
        [payload, {**payload, "source_concept": IFRS + "IncomeTaxesRefundPaidOpeCFIFRS"}],
        [{**payload, "source_concept": J + "IncomeTaxes"}],
        [{**payload, "source_context": "Prior1YearDuration"}],
        [{**payload, "amount_jpy": "-20"}],
        [{**payload, "amount_jpy": float("inf")}],
        [{**payload, "role": "financing"}],
    ]:
        with pytest.raises(ValueError, match=r"EDINET|validation error"):
            decode_reported_cash_flow_evidence(invalid)


def test_record_boundary_requires_the_evidence_to_belong_to_its_own_statement():
    payload = {
        "ticker": "6466",
        "source_doc_id": "S100ZPXW",
        "document_type": "120",
        "consolidation_basis": "consolidated",
        "ocf_ttm": 100,
        "reported_cash_flow_evidence": [
            {"source_concept": PAID, "source_context": CUR, "amount_jpy": -20}
        ],
    }
    facts = normalize_metric_record(payload).reported_cash_flow_evidence
    assert facts is not None
    assert facts[0].amount_jpy == -20
    for wrong in (
        {"source_doc_id": None},
        {"document_type": "160"},
        {"consolidation_basis": "non_consolidated"},
        {"ocf_ttm": None},
    ):
        with pytest.raises(ValueError, match="outside the selected statement"):
            normalize_metric_record({**payload, **wrong})
    assert (
        normalize_metric_record(
            {**payload, "reported_cash_flow_evidence": None}
        ).reported_cash_flow_evidence
        is None
    )
