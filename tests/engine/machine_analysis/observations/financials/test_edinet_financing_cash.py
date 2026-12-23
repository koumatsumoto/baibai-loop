"""Reported cash details are observations, never a common-equity FCF rewrite."""

from dataclasses import asdict
from datetime import date
from pathlib import Path

import pytest
from tests.helpers.edinet_csv_zip import csv_archive

from baibai_engine.machine_analysis.models.company_financials.reported_flows import _reported_flows
from baibai_engine.machine_analysis.observations.financials.edinet_metrics.csv import (
    parse_csv_zip_metric_record,
)
from baibai_engine.machine_analysis.observations.financials.edinet_metrics.service import (
    _metric_record_payload,
)
from baibai_engine.machine_analysis.observations.financials.edinet_metrics.store import (
    read_edinet_metrics,
)
from baibai_engine.machine_analysis.observations.financials.edinet_metrics.write import (
    store_edinet_metrics,
)

CONSOLIDATED = "jpdei_cor:WhetherConsolidatedFinancialStatementsArePreparedDEI"
STANDARD = "jpdei_cor:AccountingStandardsDEI"
OCF = "jppfs_cor:NetCashProvidedByUsedInOperatingActivities"


LEASE = "jppfs_cor:RepaymentsOfLeaseObligationsFinCF"
FINANCE_LEASE = "jppfs_cor:RepaymentsOfFinanceLeaseObligationsFinCF"
NCI = "jppfs_cor:DividendsPaidToNonControllingInterestsFinCF"
IFRS_LEASE = "jpigp_cor:RepaymentsOfLeaseObligationsFinCFIFRS"
IFRS_NCI = "jpigp_cor:DividendsPaidToNonControllingInterestsFinCFIFRS"
IFRS_OCF = "jpigp_cor:NetCashProvidedByUsedInOperatingActivitiesIFRS"
IFRS_CAPEX = "jpigp_cor:PurchaseOfPropertyPlantAndEquipmentAndIntangibleAssetsInvCFIFRS"
IFRS_LEASE_DEBT = "jpigp_cor:LeaseLiabilitiesCLIFRS"
IFRS_ASSETS = "jpigp_cor:AssetsIFRS"
IFRS_AMOUNT = (IFRS_LEASE, "InterimDuration", "JPY", "-61")
IFRS_CORE = (IFRS_OCF, "InterimDuration", "JPY", "100")
FIELDS = (
    "financing_lease_repayments_cash_effect",
    "financing_noncontrolling_dividends_cash_effect",
)


def parse(
    rows=(),
    *,
    kind="160",
    context="InterimDuration",
    consolidated="true",
    standard="Japan GAAP",
    core=True,
):
    data = [
        (tag, "FilingDateInstant", "－", value)
        for tag, value in ((CONSOLIDATED, consolidated), (STANDARD, standard))
        if value is not None
    ]
    if core:
        data.extend(
            [
                (OCF, context, "JPY", "100"),
                (
                    "jppfs_cor:PurchaseOfPropertyPlantAndEquipmentAndIntangibleAssetsInvCF",
                    context,
                    "JPY",
                    "-20",
                ),
            ]
        )
    data.extend(rows)
    return parse_csv_zip_metric_record(
        ticker="0000",
        doc_id="S100TEST",
        doc_type_code=kind,
        content=csv_archive(
            "要素ID\tコンテキストID\tユニットID\t値\n" + "\n".join("\t".join(row) for row in data)
        ),
    )


@pytest.mark.parametrize(
    ("kind", "context"),
    [
        ("120", "CurrentYearDuration"),
        ("130", "CurrentYearDuration"),
        ("160", "InterimDuration"),
        ("170", "InterimDuration"),
    ],
)
def test_cash_effects_do_not_change_any_previous_metric(kind, context):
    before = parse(kind=kind, context=context)
    after = parse(
        [(LEASE, context, "JPY", "-12"), (NCI, context, "JPY", "-3")], kind=kind, context=context
    )
    assert {k: v for k, v in asdict(before).items() if k not in FIELDS} == {
        k: v for k, v in asdict(after).items() if k not in FIELDS
    }
    assert (after.fcf_ttm, after.capex_ttm) == (80, 20)
    assert tuple(getattr(after, k) for k in FIELDS) == (-12, -3)
    flows = _reported_flows(after)
    assert flows["amounts"]["free_cash_flow"] == 80
    assert flows["measurement_period"]["reason"] == "fact_dates_not_retained"
    assert all(flows["amounts"][k] == getattr(after, k) for k in FIELDS)


@pytest.mark.parametrize(
    ("tag", "context", "unit", "value"),
    [
        (LEASE, "Prior1InterimDuration", "JPY", "-12"),
        (FINANCE_LEASE, "Prior1InterimDuration", "JPY", "-12"),
        (FINANCE_LEASE, "InterimDuration_NonConsolidatedMember", "JPY", "-12"),
        (FINANCE_LEASE, "InterimDuration", "USD", "-12"),
        (LEASE, "CurrentYearDuration", "JPY", "-12"),
        (LEASE, "InterimInstant", "JPY", "-12"),
        (LEASE, "InterimDuration_NonConsolidatedMember", "JPY", "-12"),
        (LEASE, "InterimDuration_SegmentMember", "JPY", "-12"),
        (LEASE, "InterimDuration", "USD", "-12"),
        (LEASE, "InterimDuration", "JPY", "－"),
        ("issuer:RepaymentsOfLeaseObligationsFinCF", "InterimDuration", "JPY", "-12"),
        ("jpigp_cor:RepaymentsOfLeaseLiabilitiesFinCFIFRS", "InterimDuration", "JPY", "-12"),
    ],
)
def test_no_cross_scope_currency_balance_or_guessed_alias(tag, context, unit, value):
    rec = parse([(tag, context, unit, value)])
    assert all(getattr(rec, k) is None for k in FIELDS)


def test_kamei_interim_finance_lease_is_a_separate_reported_cash_effect():
    # S100ZGM8, Kamei E02682, reviewed interim consolidated cash-flow statement.
    current, prior = "InterimDuration", "Prior1InterimDuration"
    record = parse(
        [
            (OCF, current, "JPY", "28049000000"),
            ("jppfs_cor:PurchaseOfPropertyPlantAndEquipmentInvCF", current, "JPY", "-6233000000"),
            ("jppfs_cor:PurchaseOfIntangibleAssetsInvCF", current, "JPY", "-114000000"),
            (FINANCE_LEASE, prior, "JPY", "-2029000000"),
            (FINANCE_LEASE, current, "JPY", "-2470000000"),
            (NCI, current, "JPY", "-99000000"),
        ],
        core=False,
    )
    amounts = _reported_flows(record)["amounts"]
    assert amounts["free_cash_flow"] == 21_702_000_000
    assert amounts["financing_lease_repayments_cash_effect"] == -2_470_000_000
    assert amounts["financing_noncontrolling_dividends_cash_effect"] == -99_000_000


@pytest.mark.parametrize(
    ("general_rows", "expected"),
    [
        ([("JPY", "-31")], -31),
        ([("JPY", "-")], 0),
        ([("JPY", "-31"), ("JPY", "-32")], None),
        ([("USD", "-31")], None),
    ],
)
def test_general_lease_precedes_finance_detail_without_summing_or_falling_back(
    general_rows, expected
):
    current = "InterimDuration"
    rows = [(FINANCE_LEASE, current, "JPY", "-12")]
    rows.extend((LEASE, current, unit, value) for unit, value in general_rows)
    assert parse(rows).financing_lease_repayments_cash_effect == expected


@pytest.mark.parametrize(
    ("values", "expected"),
    [
        (["-12", "-12"], -12),
        (["-12", "-13"], None),
        (["-12", "－"], None),
        (["-"], 0),
        (["12"], 12),
        (["0"], 0),
    ],
)
def test_sign_zero_and_conflict_are_preserved(values, expected):
    rec = parse([(LEASE, "InterimDuration", "JPY", v) for v in values])
    assert getattr(rec, FIELDS[0]) == expected
    assert getattr(rec, FIELDS[1]) is None
    assert rec.fcf_ttm == 80


@pytest.mark.parametrize("kind", ["140", "150"])
def test_quarter_scope_not_expanded(kind):
    rec = parse(
        [(LEASE, "CurrentYTDDuration", "JPY", "-12")], kind=kind, context="CurrentYTDDuration"
    )
    assert getattr(rec, FIELDS[0]) is None


def test_new_details_never_establish_or_switch_the_existing_basis():
    rec = parse([(LEASE, "InterimDuration", "JPY", "-12")], core=False)
    assert rec.consolidation_basis is None
    assert getattr(rec, FIELDS[0]) is None
    individual = "InterimDuration_NonConsolidatedMember"
    rec = parse(
        [
            (LEASE, "InterimDuration", "JPY", "-999"),
            (LEASE, individual, "JPY", "-12"),
            (NCI, individual, "JPY", "-3"),
        ],
        context=individual,
        consolidated="false",
    )
    assert rec.consolidation_basis == "non_consolidated"
    assert getattr(rec, FIELDS[0]) == -12
    assert getattr(rec, FIELDS[1]) is None
    assert rec.fcf_ttm == 80


@pytest.mark.parametrize("standard", ["IFRS", "US GAAP"])
def test_standard_selection_does_not_borrow_jp_cash_details(standard):
    rec = parse([(LEASE, "InterimDuration", "JPY", "-12")], standard=standard)
    assert getattr(rec, FIELDS[0]) is None


@pytest.mark.parametrize(
    ("kind", "context"),
    [
        ("120", "CurrentYearDuration"),
        ("130", "CurrentYearDuration"),
        ("160", "InterimDuration"),
        ("170", "InterimDuration"),
    ],
)
@pytest.mark.parametrize(("core", "expected"), [(IFRS_OCF, (None, None)), (OCF, (-12, -3))])
def test_undeclared_standard_does_not_mix_financing_notes_with_another_core(
    kind, context, core, expected
):
    record = parse(
        [
            (core, context, "JPY", "100"),
            (LEASE, context, "JPY", "-12"),
            (NCI, context, "JPY", "-3"),
            (IFRS_LEASE, context, "JPY", "-61"),
            (IFRS_NCI, context, "JPY", "-38"),
        ],
        kind=kind,
        standard=None,
        core=False,
    )
    assert record.consolidation_basis == "consolidated"
    assert record.ocf_ttm == 100
    assert tuple(getattr(record, name) for name in FIELDS) == expected


def test_details_survive_owner_storage_and_decode(tmp_path):
    rec = parse([(LEASE, "InterimDuration", "JPY", "-12"), (NCI, "InterimDuration", "JPY", "-3")])
    p = tmp_path / "market.sqlite"
    day = date(2026, 11, 16)
    store_edinet_metrics(
        p,
        day,
        [
            _metric_record_payload(
                rec, extractor_revision="synthetic", source_document_revision="source"
            )
        ],
    )
    saved = read_edinet_metrics(p, day)["0000"]
    assert tuple(getattr(saved, k) for k in FIELDS) == (-12, -3)
    assert saved.fcf_ttm == 80


def parse_ifrs(rows, **scope):
    return parse(rows, core=False, **{"standard": "IFRS", **scope})


@pytest.mark.parametrize("kind", ["120", "130"])
def test_ifrs_annual_financing_keeps_reported_fcf_and_only_adds_current_cash_effects(kind):
    duration = "CurrentYearDuration"
    core = [(IFRS_OCF, duration, "JPY", "100"), (IFRS_CAPEX, duration, "JPY", "-20")]
    before = parse_ifrs(core, kind=kind)
    actual = parse_ifrs(
        [
            *core,
            (IFRS_LEASE, duration, "JPY", "-61"),
            (IFRS_NCI, duration, "JPY", "-38"),
            (IFRS_LEASE, "Prior1YearDuration", "JPY", "-999"),
            (IFRS_NCI, "InterimDuration", "JPY", "-999"),
            ("jpigp_cor:IncreaseDecreaseInContractLiabilitiesOpeCFIFRS", duration, "JPY", "22"),
        ],
        kind=kind,
    )
    assert actual.consolidation_basis == "consolidated"
    assert tuple(getattr(actual, name) for name in FIELDS) == (-61, -38)
    assert {k: v for k, v in asdict(actual).items() if k not in FIELDS} == {
        k: v for k, v in asdict(before).items() if k not in FIELDS
    }
    flows = _reported_flows(actual)
    assert flows["period_kind"] == "annual"
    assert flows["amounts"]["free_cash_flow"] == 80
    assert tuple(flows["amounts"][name] for name in FIELDS) == (-61, -38)
    assert flows["amounts"]["ocf_contract_liabilities_cash_effect"] is None


@pytest.mark.parametrize(
    ("kind", "consolidated", "instant", "duration", "expected"),
    [
        ("120", "true", "CurrentYearInstant", "CurrentYearDuration", (-61, None)),
        ("120", "false", "CurrentYearInstant", "CurrentYearDuration", (None, None)),
        ("120", "true", "Prior1YearInstant", "CurrentYearDuration", (None, None)),
        ("140", "true", "CurrentQuarterInstant", "CurrentYTDDuration", (None, None)),
    ],
)
def test_ifrs_annual_financing_requires_current_consolidated_core(
    kind, consolidated, instant, duration, expected
):
    suffix = "_NonConsolidatedMember" if consolidated == "false" else ""
    actual = parse_ifrs(
        [
            (IFRS_ASSETS, instant + suffix, "JPY", "1000"),
            (IFRS_LEASE, duration + suffix, "JPY", "-61"),
        ],
        kind=kind,
        consolidated=consolidated,
    )
    assert tuple(getattr(actual, name) for name in FIELDS) == expected
    assert actual.ocf_ttm is None


@pytest.mark.parametrize("kind", ["160", "170"])
def test_ifrs_interim_financing_flows_preserve_units_sign_and_unchanged_core(kind):
    core = [IFRS_CORE, (IFRS_CAPEX, "InterimDuration", "JPY", "-20")]
    before = parse_ifrs(core, kind=kind)
    actual = parse_ifrs(
        [
            *core,
            IFRS_AMOUNT,
            (IFRS_NCI, "InterimDuration", "JPY", "-38"),
            (IFRS_LEASE, "Prior1InterimDuration", "JPY", "-999"),
            (NCI, "InterimDuration", "JPY", "-999"),
        ],
        kind=kind,
    )
    assert tuple(getattr(actual, name) for name in FIELDS) == (-61, -38)
    assert actual.consolidation_basis == "consolidated"
    assert actual.fcf_ttm == 80
    assert {k: v for k, v in asdict(actual).items() if k not in FIELDS} == {
        k: v for k, v in asdict(before).items() if k not in FIELDS
    }


@pytest.mark.parametrize(
    ("ticker", "doc", "basis", "contribution", "ocf", "fcf"),
    [
        ("3773", "S100ZEXP", "consolidated", 642_263_000, 2_146_754_000, 1_702_143_000),
        ("436A", "S100ZLS0", "non_consolidated", 13_526_000, 476_937_000, 345_288_000),
    ],
)
def test_interim_contract_liability_contribution_is_inside_ocf(
    ticker, doc, basis, contribution, ocf, fcf
):
    fixture = Path(__file__).parents[4] / "fixtures" / "edinet" / f"{doc}.tsv"
    record = parse_csv_zip_metric_record(
        ticker=ticker, doc_id=doc, doc_type_code="160", content=csv_archive(fixture.read_text())
    )
    assert record.consolidation_basis == basis
    flows = _reported_flows(record)
    assert flows["period_kind"] == "interim"
    assert flows["amounts"]["ocf_contract_liabilities_cash_effect"] == contribution
    assert (flows["amounts"]["operating_cash_flow"], flows["amounts"]["free_cash_flow"]) == (
        ocf,
        fcf,
    )
    assert flows["amounts"]["ocf_receivables_cash_effect"] is None


def test_interim_contract_liability_requires_its_own_period_operating_cash_flow():
    tag = "jpigp_cor:IncreaseDecreaseInContractLiabilitiesOpeCFIFRS"
    # A valid BS can anchor a financing detail, not the breakdown of a missing OCF.
    rows = [
        (IFRS_ASSETS, "InterimInstant", "JPY", "1000"),
        (IFRS_OCF, "Prior1InterimDuration", "JPY", "100"),
        (tag, "InterimDuration", "JPY", "-22"),
        IFRS_AMOUNT,
    ]
    record = parse_ifrs(rows)
    assert record.ocf_contract_liabilities_cash_effect is None
    assert record.financing_lease_repayments_cash_effect == -61
    assert parse_ifrs([*rows, IFRS_CORE]).ocf_contract_liabilities_cash_effect == -22


def test_native_ifrs_standalone_interim_lease_preserves_reported_fcf():
    fixture = Path(__file__).parents[4] / "fixtures" / "edinet" / "S100ZLS0.tsv"
    record = parse_csv_zip_metric_record(
        ticker="436A",
        doc_id="S100ZLS0",
        doc_type_code="160",
        content=csv_archive(fixture.read_text()),
    )
    assert record.consolidation_basis == "non_consolidated"
    assert record.financing_lease_repayments_cash_effect == -43_822_000
    assert record.financing_noncontrolling_dividends_cash_effect is None
    assert (record.ocf_ttm, record.capex_ttm, record.fcf_ttm) == (
        476_937_000,
        131_649_000,
        345_288_000,
    )
    assert record.ttm_quality_fcf == "approximated"
    assert _reported_flows(record)["amounts"]["free_cash_flow"] == 345_288_000


@pytest.mark.parametrize("kind", ["160", "170"])
def test_standalone_ifrs_financing_never_borrows_group_core_or_pays_nci(kind):
    context = "InterimDuration_NonConsolidatedMember"
    detail = [(IFRS_LEASE, context, "JPY", "-61"), (IFRS_NCI, context, "JPY", "-38")]
    for core_context, lease in [("InterimDuration", None), (context, -61)]:
        record = parse_ifrs(
            [(IFRS_OCF, core_context, "JPY", "100"), *detail], consolidated="false", kind=kind
        )
        assert tuple(getattr(record, name) for name in FIELDS) == (lease, None)


@pytest.mark.parametrize(
    "core_rows",
    [
        [],
        [(OCF, "InterimDuration", "JPY", "100")],
        [(IFRS_OCF, "Prior1InterimDuration", "JPY", "100")],
        [(IFRS_OCF, "InterimDuration_Member", "JPY", "100")],
        [(IFRS_OCF, "InterimInstant", "JPY", "100")],
        [(IFRS_ASSETS, "InterimDuration", "JPY", "100")],
        [(IFRS_LEASE_DEBT, "InterimDuration", "JPY", "100")],
        [(IFRS_OCF, "InterimDuration", "USD", "100")],
        [(IFRS_OCF, "InterimDuration", "JPY", "－")],
        [(IFRS_LEASE_DEBT, "InterimInstant", "JPY", "NaN")],
        [(IFRS_LEASE_DEBT, "InterimInstant", "JPY", "1e1000")],
        [IFRS_CORE, (IFRS_OCF, "InterimDuration", "JPY", "101")],
    ],
)
def test_ifrs_financing_cash_cannot_anchor_its_own_statement(core_rows):
    actual = parse_ifrs([*core_rows, IFRS_AMOUNT])
    assert actual.financing_lease_repayments_cash_effect is None
    if not core_rows:
        assert actual.consolidation_basis is None


@pytest.mark.parametrize(
    ("scope", "context", "extra"),
    [
        ({"standard": None}, "InterimDuration", []),
        ({}, "InterimDuration", [(STANDARD, "FilingDateInstant", "－", "Japan GAAP")]),
        ({"consolidated": None}, "InterimDuration", []),
        ({}, "InterimDuration", [(CONSOLIDATED, "FilingDateInstant", "－", "false")]),
        ({"consolidated": "false"}, "InterimDuration", []),
        ({"consolidated": None}, "InterimDuration_NonConsolidatedMember", []),
        ({"kind": "120"}, "InterimDuration", []),
        ({"kind": "140"}, "CurrentYTDDuration", []),
    ],
)
def test_ifrs_financing_rejects_unverified_statement_scopes(scope, context, extra):
    actual = parse_ifrs(
        [(IFRS_OCF, context, "JPY", "100"), (IFRS_LEASE, context, "JPY", "-61"), *extra],
        **scope,
    )
    assert actual.financing_lease_repayments_cash_effect is None


@pytest.mark.parametrize(
    "rejected",
    [
        (IFRS_LEASE, "Prior1InterimDuration", "JPY", "-1"),
        (IFRS_LEASE, "InterimDuration_NonConsolidatedMember", "JPY", "-1"),
        (IFRS_LEASE, "InterimDuration_Member", "JPY", "-1"),
        (IFRS_LEASE, "InterimDuration", "USD", "-1"),
        (IFRS_LEASE, "InterimDuration", "JPY", "Infinity"),
        (IFRS_LEASE, "InterimDuration", "JPY", "－"),
        (LEASE, "InterimDuration", "JPY", "-1"),
        ("issuer:RepaymentsOfLeaseObligationsFinCFIFRS", "InterimDuration", "JPY", "-1"),
    ],
)
def test_ifrs_financing_does_not_fill_an_absent_current_jpy_concept(rejected):
    actual = parse_ifrs([IFRS_CORE, rejected, (IFRS_NCI, "InterimDuration", "JPY", "-38")])
    assert tuple(getattr(actual, name) for name in FIELDS) == (None, -38)


@pytest.mark.parametrize(("extra_values", "expected"), [([], 0), (["0"], 0), (["1"], None)])
def test_explicit_ifrs_zero_core_and_financing_cash_stay_distinct_from_missing(
    extra_values, expected
):
    zero_core = (IFRS_OCF, "InterimDuration", "JPY", "0")
    actual = parse_ifrs(
        [zero_core, *((IFRS_LEASE, "InterimDuration", "JPY", v) for v in ["0", *extra_values])]
    )
    assert actual.ocf_ttm == 0
    assert tuple(getattr(actual, name) for name in FIELDS) == (expected, None)


def test_ifrs_financing_uses_the_same_interim_balance_when_operating_cash_is_unavailable():
    actual = parse_ifrs([(IFRS_ASSETS, "InterimInstant", "JPY", "100"), IFRS_AMOUNT])
    assert actual.total_assets == 100
    assert actual.ocf_ttm is None
    assert actual.financing_lease_repayments_cash_effect == -61


def test_ifrs_financing_negative_zero_and_missing_survive_store_and_model(tmp_path):
    p = tmp_path / "ifrs-financing.sqlite"
    day = date(2026, 11, 16)
    for nci, expected in (([], None), ([(IFRS_NCI, "InterimDuration", "JPY", "0")], 0)):
        rec = parse_ifrs([IFRS_CORE, IFRS_AMOUNT, *nci])
        store_edinet_metrics(
            p,
            day,
            [
                _metric_record_payload(
                    rec, extractor_revision="synthetic", source_document_revision="source"
                )
            ],
        )
        saved = read_edinet_metrics(p, day)["0000"]
        flows = _reported_flows(saved)
        assert flows["consolidation_basis"] == "consolidated"
        assert flows["period_kind"] == "interim"
        assert tuple(flows["amounts"][key] for key in FIELDS) == (-61, expected)
        assert flows["amounts"]["free_cash_flow"] is None
