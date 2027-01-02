"""Original SEC annual columns only; these are synthetic, fixed-receipt reports."""

from __future__ import annotations

import json
from datetime import date, timedelta

import pytest
from tests.tools.test_us_research_mvp import _fixture, _public_index_bundle, _replace_body
from tools.experiments.us_research_mvp import _compare_sec_report, main


def _annual_receipts(current_days=364, prior_days=364):
    bundle, files, index = _public_index_bundle()
    subject = bundle["subjects"][0]
    subject["filing"]["form"] = "10-K"
    end = date.fromisoformat(subject["period_end"])
    current = end - timedelta(days=current_days - 1)
    prior_end = current - timedelta(days=1)
    prior = prior_end - timedelta(days=prior_days - 1)
    subject["period_start"] = current.isoformat()
    record = subject["companyfacts"]
    facts = json.loads(files[record["file"]])
    gaap = facts["facts"]["us-gaap"]
    entry = next(iter(gaap.values()))
    (row,) = entry["units"]["USD"]
    sample = {**row, "form": "10-K"}
    entry["units"]["USD"] = [
        dict(sample, start=current.isoformat(), end=end.isoformat(), val=1250),
        dict(sample, start=prior.isoformat(), end=prior_end.isoformat(), val=1000),
        dict(sample, start="2023-10-01", end="2024-09-30", val=9999),
        dict(
            sample,
            start=prior.isoformat(),
            end=prior_end.isoformat(),
            val=8888,
            accn="0000320193-25-000099",
        ),
    ]
    gaap["OperatingIncomeLoss"] = {
        "units": {
            "USD": [
                dict(sample, start=current.isoformat(), end=end.isoformat(), val=150),
                dict(sample, start=prior.isoformat(), end=prior_end.isoformat(), val=100),
            ]
        }
    }
    gaap["NetCashProvidedByUsedInOperatingActivities"] = {
        "units": {
            "USD": [
                dict(sample, start=current.isoformat(), end=end.isoformat(), val=195),
                # The report shows the prior USD cell is absent, not zero or copied from EUR.
            ],
            "EUR": [dict(sample, start=prior.isoformat(), end=prior_end.isoformat(), val=130)],
        }
    }
    gaap["PaymentsToAcquirePropertyPlantAndEquipment"] = {
        "units": {
            "USD": [
                dict(sample, start=current.isoformat(), end=end.isoformat(), val=55),
                dict(sample, start=prior.isoformat(), end=prior_end.isoformat(), val=50),
            ]
        }
    }
    _replace_body(record, files, facts)
    bundle.pop("alpaca")
    return bundle, files, index, [subject["cik"], "FY", prior.isoformat(), prior_end.isoformat()]


@pytest.mark.parametrize(
    ("current_days", "prior_days"), [(364, 371), (371, 364), (365, 366), (366, 365)]
)
def test_annual_sec_cli_compares_same_filing_full_years_and_never_produces_q4(
    tmp_path,
    capsys,
    current_days,
    prior_days,
):
    bundle, files, index, args = _annual_receipts(current_days, prior_days)
    subject = bundle["subjects"][0]
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps(bundle), encoding="utf-8")
    for name in (subject["companyfacts"]["file"], index["file"]):
        (tmp_path / name).write_bytes(files[name])
    assert main(["--bundle", str(manifest), "--compare-sec", *args]) == 0
    report = capsys.readouterr().out
    assert "指定会計年度 FY" in report
    assert "日数差は調整しない" in report
    assert (
        f"revenue (annual, current) {subject['period_start']}〜{subject['period_end']}: USD 1,250"
        in report
    )
    assert f"revenue (annual, prior) {args[2]}〜{args[3]}: USD 1,000" in report
    assert "revenue (annual): 差額 USD +250; 前年比 +25.00%" in report
    assert "operating_income (annual): 差額 USD +50; 前年比 +50.00%" in report
    assert "operating_cash_flow (annual, current)" in report
    assert "operating_cash_flow (annual): 未算出: `prior:no_fact_for_scope`" in report
    assert "ppe_cash_paid (annual, current)" in report
    for excluded in (
        "ppe_cash_paid (annual):",
        "(quarter",
        "year_to_date",
        "9,999",
        "8,888",
        "SMA",
        "research_candidate",
        "TTM",
        "FCF",
    ):
        assert excluded not in report


@pytest.mark.parametrize(
    ("tag", "metric", "amounts", "other_tags"),
    [
        (
            "PaymentsToAcquireOtherProductiveAssets",
            "other_productive_assets_cash_paid",
            (77, 66),
            (),
        ),
        ("PaymentsToDevelopSoftware", "software_development_cash_paid", (77, 66), ()),
        ("PaymentsForSoftware", "software_cash_paid", (367000000, 364000000), ()),
        (
            "PaymentsToAcquireEquipmentOnLease",
            "lease_equipment_acquisition_cash_paid",
            (749300000, 541900000),
            (),
        ),
        ("ShareBasedCompensation", "share_based_compensation_non_cash", (77, 66), ()),
        # NGVC and CBT exact reported FY2026/2025 USD amounts, reduced synthetic receipts.
        (
            "FinanceLeasePrincipalPayments",
            "finance_lease_principal_paid",
            (3841000, 3825000),
            ("OperatingLeasePayments", "FinanceLeaseInterestPayments", "RepaymentsOfSeniorDebt"),
        ),
        (
            "PaymentsOfDividendsMinorityInterest",
            "noncontrolling_dividends_cash_paid",
            (47000000, 57000000),
            (
                "MinorityInterestDecreaseFromDistributionsToNoncontrollingInterestHolders",
                "ProceedsFromMinorityShareholders",
                "PaymentsToMinorityShareholders",
            ),
        ),
        (
            "PaymentsOfDividendsPreferredStockAndPreferenceStock",
            "preferred_dividends_cash_paid",
            (10675000, 10675000),
            ("DividendsPreferredStockCash", "PreferredStockDividendsAndOtherAdjustments"),
        ),
        (
            "RepaymentsOfLongTermDebt",
            "long_term_debt_repayments_cash_paid",
            (3801000000, 3205200000),
            ("RepaymentsOfSeniorDebt", "RepaymentsOfLongTermLinesOfCredit"),
        ),
        (
            "ProceedsFromIssuanceOfLongTermDebt",
            "long_term_debt_issuance_cash_received",
            (4052000000, 3111100000),
            ("ProceedsFromLinesOfCredit", "ProceedsFromIssuanceOfCommonStock"),
        ),
        (
            "PaymentsForRepurchaseOfCommonStock",
            "common_stock_repurchases_cash_paid",
            (1300000000, 1600000000),
            (
                "PaymentsForRepurchaseOfEquity",
                "PaymentsRelatedToTaxWithholdingForShareBasedCompensation",
            ),
        ),
        # Exact reported source values, reduced to synthetic annual receipts.
        (
            "IncomeTaxesPaidNet",
            "income_taxes_paid_net",
            (-34619000, 267000000),
            ("IncomeTaxExpenseBenefit", "IncomeTaxesPaid"),
        ),
        (
            "InterestPaidNet",
            "interest_paid_excluding_capitalized",
            (389128000, 406260000),
            ("InterestExpense", "InterestPaid"),
        ),
        (
            "PaymentsToAcquireInvestments",
            "investment_purchase_cash_paid",
            (62740000, 101988000),
            (
                "PaymentsToAcquireShortTermInvestments",
                "PaymentsToAcquireBusinessesNetOfCashAcquired",
            ),
        ),
        (
            "ProceedsFromSaleMaturityAndCollectionsOfInvestments",
            "investment_sale_maturity_collection_cash_received",
            (1469000000, 870000000),
            (
                "ProceedsFromSaleMaturityAndCollectionsOfShortTermInvestments",
                "ProceedsFromSaleOfPropertyPlantAndEquipment",
            ),
        ),
        (
            "ProceedsFromIssuanceOfCommonStock",
            "common_stock_issuance_cash_received",
            (4358000, 0),
            ("ProceedsFromStockOptionsExercised", "ProceedsFromIssuanceOfPreferredStock"),
        ),
        (
            "ProceedsFromIssuanceOrSaleOfEquity",
            "equity_issuance_or_sale_cash_received",
            (250000000, 346000000),
            ("ProceedsFromStockOptionsExercised", "ProceedsFromSaleOfTreasuryStock"),
        ),
    ],
)
def test_supplemental_issuer_facts_are_original_amounts_without_growth_projection(
    tag, metric, amounts, other_tags
):
    bundle, files, _, args = _annual_receipts(365, 365) if other_tags else _annual_receipts()
    subject = bundle["subjects"][0]
    record = subject["companyfacts"]
    facts = json.loads(files[record["file"]])
    gaap = facts["facts"]["us-gaap"]
    ppe = "PaymentsToAcquirePropertyPlantAndEquipment"
    current, prior = gaap[ppe]["units"]["USD"]
    current_amount, prior_amount = amounts
    gaap[tag] = {
        "units": {"USD": [dict(current, val=current_amount), dict(prior, val=prior_amount)]}
    }
    if tag == "FinanceLeasePrincipalPayments":
        # Actual NGVC third fiscal year is not this comparative pair.
        gaap[tag]["units"]["USD"].append(
            dict(prior, start="2023-10-01", end="2024-09-30", val=3610000)
        )
    for other in other_tags:
        gaap[other] = {"units": {"USD": [dict(current, val=9999999)]}}
    if tag == "PaymentsToAcquireOtherProductiveAssets":
        del gaap[ppe]  # A broad acquisition line does not establish a pure-PPE amount.
    _replace_body(record, files, facts)
    report = _compare_sec_report(bundle, files.__getitem__, args)
    path = f"/facts/us-gaap/{tag}/units/USD"
    assert (
        f"{metric} (annual, current) {subject['period_start']}〜{subject['period_end']}: "
        f"USD {current_amount:,}; `us-gaap:{tag}`; `{path}/0`" in report
    )
    assert (
        f"{metric} (annual, prior) {args[2]}〜{args[3]}: "
        f"USD {prior_amount:,}; `us-gaap:{tag}`; `{path}/1`" in report
    )
    assert f"{metric} (annual):" not in report
    if tag in (
        "PaymentsToDevelopSoftware",
        "PaymentsForSoftware",
        "PaymentsToAcquireEquipmentOnLease",
    ):
        assert "ppe_cash_paid (annual, current)" in report
        assert "ppe_cash_paid (annual):" not in report
    assert "FCF" not in report
    if other_tags:
        assert "3,610,000" not in report
        # These separately supported originals are not aliases for the target.
        # Unsupported counterpart tags stay absent.
        separate_tag, separate = {
            "ProceedsFromIssuanceOfLongTermDebt": (
                "ProceedsFromIssuanceOfCommonStock",
                "common_stock_issuance_cash_received",
            ),
            "PaymentsToAcquireInvestments": (
                "PaymentsToAcquireBusinessesNetOfCashAcquired",
                "business_acquisition_cash_paid_net_of_cash_acquired",
            ),
        }.get(tag, (None, None))

        def assert_other_originals(output):
            for other in other_tags:
                if other != separate_tag:
                    assert f"`us-gaap:{other}`" not in output
            assert output.count("9,999,999") == (1 if separate_tag else 0)
            if separate_tag:
                assert (
                    f"{separate} (annual, current) {subject['period_start']}〜{subject['period_end']}: "
                    f"USD 9,999,999; `us-gaap:{separate_tag}`; "
                    f"`/facts/us-gaap/{separate_tag}/units/USD/0`" in output
                )
                assert (
                    f"{separate} (annual, prior) {args[2]}〜{args[3]}: "
                    "未採用: `no_fact_for_scope`" in output
                )
                assert f"{separate} (annual):" not in output

        assert_other_originals(report)
        del gaap[tag]
        _replace_body(record, files, facts)
        without_target = _compare_sec_report(bundle, files.__getitem__, args)
        assert metric not in without_target
        assert_other_originals(without_target)


def test_continuing_operating_cash_is_separate_reported_annual_comparison():
    bundle, files, _, args = _annual_receipts()
    record = bundle["subjects"][0]["companyfacts"]
    facts = json.loads(files[record["file"]])
    gaap = facts["facts"]["us-gaap"]
    current, prior = gaap["PaymentsToAcquirePropertyPlantAndEquipment"]["units"]["USD"]
    tag = "NetCashProvidedByUsedInOperatingActivitiesContinuingOperations"
    gaap[tag] = {"units": {"USD": [dict(current, val=200), dict(prior, val=100)]}}
    del gaap["NetCashProvidedByUsedInOperatingActivities"]
    _replace_body(record, files, facts)
    report = _compare_sec_report(bundle, files.__getitem__, args)
    metric = "operating_cash_flow_continuing_operations"
    assert "### 前年同期差（同一提出のタグ報告値・原表未照合）" in report
    assert f"{metric} (annual, current)" in report
    assert f"us-gaap:{tag}" in report
    assert f"{metric} (annual): 差額 USD +100; 前年比 +100.00%" in report
    assert "operating_cash_flow (annual): 未算出:" in report
    assert "FCF" not in report
    assert "TTM" not in report


@pytest.mark.parametrize("both_sources", [False, True])
def test_fy_sources_show_which_original_pins_the_current_year(both_sources):
    bundle, files, index, args = _annual_receipts()
    subject = bundle["subjects"][0]
    filing = subject["filing"]
    if both_sources:
        witness = _fixture()[0]["subjects"][0]["filing"]
        filing.update(
            published_at=witness["published_at"], publication_ref=witness["publication_ref"]
        )
    output = _compare_sec_report(bundle, files.__getitem__, args)
    assert f"当期末照合: {subject['period_end']}" in output
    assert output.count(index["request_url"]) == 1
    assert index["received_at"].removesuffix("Z") in output
    assert "`sec-index:" in output
    if both_sources:
        assert f"独立公表証拠 `{witness['publication_ref']}`" in output


@pytest.mark.parametrize(
    ("defect", "reason"),
    [
        ("wrong_current_end", "sec_filing_period_mismatch"),
        ("no_index", "sec_filing_period_unverified"),
        ("late_index", "sec_filing_period_unverified"),
        ("prior_gap", "sec_invalid_fixed_evidence"),
        ("prior_overlap", "sec_invalid_fixed_evidence"),
        ("short_prior", "sec_invalid_fixed_evidence"),
        ("transition", "sec_period_outside_supported_fiscal_year"),
        ("quarter", "sec_filing_form_not_covered"),
        ("quarter_amendment", "sec_filing_form_not_covered"),
        ("amendment", "sec_filing_form_not_covered"),
        ("earnings_release", "sec_filing_form_not_covered"),
        ("transition_form", "sec_filing_form_not_covered"),
    ],
)
def test_fy_comparison_does_not_relabel_prior_or_ineligible_periods(defect, reason):
    bundle, files, index, args = _annual_receipts()
    subject = bundle["subjects"][0]
    filing = subject["filing"]
    if defect == "wrong_current_end":
        subject["period_start"], subject["period_end"] = args[-2:]
        prior_end = date.fromisoformat(subject["period_start"]) - timedelta(days=1)
        args[-2:] = [(prior_end - timedelta(days=363)).isoformat(), prior_end.isoformat()]
    elif defect in {"no_index", "late_index"}:
        witness = _fixture()[0]["subjects"][0]["filing"]
        filing["published_at"], filing["publication_ref"] = (
            witness["published_at"],
            witness["publication_ref"],
        )
        if defect == "no_index":
            del filing["public_index"]
        else:
            index["received_at"] = "2099-01-01T00:00:00Z"
    elif defect in {"prior_gap", "prior_overlap", "short_prior"}:
        delta = timedelta(days=-1 if defect == "prior_gap" else 1)
        args[2] = (date.fromisoformat(args[2]) + delta).isoformat()
        if defect != "short_prior":
            args[3] = (date.fromisoformat(args[3]) + delta).isoformat()
    elif defect == "transition":
        subject["period_start"] = (
            date.fromisoformat(subject["period_start"]) + timedelta(days=15)
        ).isoformat()
    else:
        filing["form"] = {
            "quarter": "10-Q",
            "quarter_amendment": "10-Q/A",
            "amendment": "10-K/A",
            "earnings_release": "8-K",
            "transition_form": "10-KT",
        }[defect]
    report = _compare_sec_report(bundle, files.__getitem__, args)
    assert f"未採用: `{reason}`" in report
    assert "revenue (annual" not in report
