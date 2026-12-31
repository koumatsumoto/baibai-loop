"""Exact 6269 public source unit contrast, not a ticker-specific FX rule."""

import json
from dataclasses import replace
from datetime import date
from pathlib import Path

import pytest
from tests.helpers.edinet_csv_zip import csv_archive

from baibai_engine.machine_analysis.models.company_financials.metrics.financial_snapshot import (
    build_financial_snapshot,
)
from baibai_engine.machine_analysis.models.company_financials.metrics.models import (
    DEFAULT_TTM_RULES,
)
from baibai_engine.machine_analysis.models.company_financials.reported_flows import (
    financial_observation_payload,
)
from baibai_engine.machine_analysis.observations.financials.edinet_metrics.csv import (
    parse_csv_zip_metric_record,
)
from baibai_engine.machine_analysis.observations.financials.financial_documents import (
    normalize_financial_summary,
)
from baibai_engine.machine_analysis.observations.financials.metric_quality import TTMQuality

FIX = Path(__file__).parents[3] / "fixtures"
ASOF = date(2026, 12, 31)
SOURCE = FIX / "edinet" / "S100YUQZ-cash-currency.tsv"
JQ = FIX / "research" / "jp-cash-currency-6269.json"


def record(text=None, *, document_type="160", ticker="6269", period_end=ASOF):
    return parse_csv_zip_metric_record(
        ticker=ticker,
        doc_id="S100YUQZ",
        doc_type_code=document_type,
        content=csv_archive(SOURCE.read_text() if text is None else text, encoding="utf-16-le"),
        period_start=date(2026, 1, 1),
        period_end=period_end,
        submit_datetime="2026-08-07 12:44",
    )


def documents():
    rows = [normalize_financial_summary(row) for row in json.loads(JQ.read_text())]
    assert all(row is not None for row in rows)
    return {row.fiscal_period + ":" + row.period_end.isoformat(): row for row in rows}


def snapshot(rows, source, asof=ASOF):
    return build_financial_snapshot(
        8512, tuple(rows), source, DEFAULT_TTM_RULES, adjustment_events=(), asof_date=asof
    )


@pytest.mark.parametrize(
    "case",
    [
        "actual",
        "wrong_issuer",
        "wrong_period",
        "amended",
        "scope_missing",
        "JPY_main",
        "missing_jpy_summary",
        "conflicting_usd",
        "invalid_literal",
        "same_reported_amount",
    ],
)
def test_currency_contrast_uses_exact_original_main_and_summary_fields(case):
    text = SOURCE.read_text()
    lines = text.splitlines()
    main = next(line for line in lines if ":NetCashProvidedByUsedInOperatingActivitiesIFRS" in line)
    jpy = next(line for line in lines if '"104773000000"' in line)
    if case == "wrong_period":
        text = text.replace('"2026-12-31"', '"2027-01-31"')
    elif case == "amended":
        text = text.replace('"false"', '"true"', 1)
    elif case == "scope_missing":
        scope = next(
            line for line in lines if "WhetherConsolidatedFinancialStatementsArePreparedDEI" in line
        )
        text = text.replace(scope + "\n", "")
    elif case == "JPY_main":
        text = text.replace(main, main.replace('"USD"', '"JPY"'))
    elif case == "missing_jpy_summary":
        text = text.replace(jpy + "\n", "")
    elif case == "conflicting_usd":
        text += main.replace('"645196000"', '"645196001"') + "\n"
    elif case == "invalid_literal":
        text = text.replace(main, main.replace('"645196000"', '"--645196000"'))
    elif case == "same_reported_amount":
        text = text.replace(jpy, jpy.replace('"104773000000"', '"645196000"'))
    value = record(text, ticker="1234" if case == "wrong_issuer" else "6269")
    contrast = value.reported_cash_currency_contrast
    if case != "actual":
        assert contrast is None
        return
    assert contrast is not None
    assert value.ocf_ttm is value.cash is value.debt is None
    assert contrast.interim_end == date(2026, 6, 30)
    assert contrast.prior_fiscal_start == date(2025, 1, 1)
    assert (contrast.interim_cfo_usd, contrast.interim_cfo_jpy) == (645196000, 104773000000)
    assert (contrast.prior_fy_cfo_usd, contrast.prior_fy_cfo_jpy) == (244035000, 38198000000)
    assert (contrast.interim_cash_eq_usd, contrast.interim_cash_eq_jpy) == (
        1914443000,
        310886000000,
    )
    assert (contrast.prior_fy_cash_eq_usd, contrast.prior_fy_cash_eq_jpy) == (
        1326950000,
        207707000000,
    )


def test_currency_contrast_still_requires_distinct_actual_end_before_fiscal_end():
    source = record()
    contrast = source.reported_cash_currency_contrast
    assert contrast is not None
    assert (
        record(
            SOURCE.read_text().replace('"2026-12-31"', '"2026-06-30"'),
            period_end=contrast.interim_end,
        ).reported_cash_currency_contrast
        is None
    )
    with pytest.raises(ValueError, match="cash currency contrast is outside"):
        replace(source, source_period_end=contrast.interim_end)


def test_actual_mixed_jq_cash_source_never_labels_unknown_q3_as_yen_or_usd():
    source = record()
    rows = tuple(documents().values())
    baseline = snapshot(rows, replace(source, reported_cash_currency_contrast=None))
    assert (baseline.cfo, baseline.cash_eq, baseline.ocf_ttm) == (
        566760000,
        1695490000,
        38572050000,
    )
    assert baseline.pcfr == pytest.approx(15.082067131199924)
    assert baseline.ocf_yield == pytest.approx(0.06630390856246245)
    current = snapshot(rows, source)
    assert current == snapshot(reversed(rows), source)
    assert current.cfo is current.cash_eq is current.ocf_ttm is current.ocf_ttm_period is None
    assert current.pcfr is current.ocf_yield is current.cash_to_market_cap is None
    assert current.ttm_quality_pcfr is current.ttm_quality_ocf_yield is TTMQuality.UNAVAILABLE
    assert (current.market_cap, current.pbr, current.sales_ttm) == (
        baseline.market_cap,
        baseline.pbr,
        baseline.sales_ttm,
    )
    evidence = current.reported_jquants_cash_currency
    assert evidence["interim_witness"]["matched_unit"] == "USD"
    assert evidence["prior_fy_witness"]["matched_unit"] == "JPY"
    raw = evidence["raw_observations"]
    assert raw["cfo"]["raw_amount"] == 566760000
    assert raw["cfo"]["edinet_matched_unit"] is None
    assert raw["cash_eq"]["raw_amount"] == 1695490000
    assert raw["cash_eq"]["edinet_matched_unit"] is None
    assert [
        (x["raw_amount"], x["edinet_matched_unit"], x["coefficient"])
        for x in raw["ocf_ttm_operands"]
    ] == [(566760000, None, 1), (38198000000, "JPY", 1), (192710000, None, -1)]
    assert "reported_jquants_cash_currency" not in financial_observation_payload(baseline, source)


@pytest.mark.parametrize(
    "mode",
    [
        "all_jpy",
        "missing_prior",
        "all_usd",
        "new_scope",
        "later_year",
        "correction",
        "partly_corrected",
    ],
)
def test_currency_contrast_does_not_infer_older_or_corrected_reporting(mode):
    source = record()
    rows = documents()
    interim_key, prior_key, current_key = "2Q:2026-06-30", "FY:2025-12-31", "3Q:2026-09-30"
    interim, prior, current = (rows[k] for k in (interim_key, prior_key, current_key))
    if mode == "all_jpy":
        rows[interim_key] = replace(interim, cfo=104773000000, cash_eq=310886000000)
    elif mode == "missing_prior":
        del rows[prior_key]
        del rows[current_key]
    elif mode == "all_usd":
        rows[prior_key] = replace(prior, cfo=244035000, cash_eq=1326950000)
    elif mode == "new_scope":
        rows[current_key] = replace(
            current, document_type="3QFinancialStatements_NonConsolidated_IFRS"
        )
    elif mode == "later_year":
        rows["later"] = replace(
            prior,
            fiscal_year_end=date(2027, 12, 31),
            period_start=date(2027, 1, 1),
            period_end=date(2027, 12, 31),
            disclosed_at=date(2028, 2, 10),
            disclosure_number="20280210000001",
        )
    elif mode in {"correction", "partly_corrected"}:
        rows["correction"] = replace(
            interim,
            disclosed_at=date(2026, 8, 8),
            disclosure_number="20260808000001",
            cfo=104773000000,
            cash_eq=310886000000 if mode == "correction" else None,
        )
    asof = date(2028, 2, 11) if mode == "later_year" else ASOF
    value = snapshot(rows.values(), source, asof)
    baseline = snapshot(rows.values(), replace(source, reported_cash_currency_contrast=None), asof)
    if mode in {"all_jpy", "new_scope", "later_year", "correction", "partly_corrected"}:
        assert value == baseline
    elif mode == "missing_prior":
        assert value.cfo is value.cash_eq is None
        raw = value.reported_jquants_cash_currency["raw_observations"]
        assert raw["cfo"]["edinet_matched_unit"] == raw["cash_eq"]["edinet_matched_unit"] == "USD"
        assert value.reported_jquants_cash_currency["prior_fy_witness"] is None
    else:
        assert value.cfo is value.cash_eq is value.ocf_ttm is None
        assert value.reported_jquants_cash_currency["prior_fy_witness"]["matched_unit"] == "USD"


def test_known_jpy_current_amount_survives_prior_usd_observation():
    source = record()
    rows = documents()
    interim = rows["2Q:2026-06-30"]
    prior = rows["FY:2025-12-31"]
    current = replace(interim, cfo=104773000000, cash_eq=310886000000)
    prior = replace(prior, cfo=244035000, cash_eq=1326950000)
    same_half = replace(
        interim,
        fiscal_year_end=date(2025, 12, 31),
        period_start=date(2025, 1, 1),
        period_end=date(2025, 6, 30),
        disclosed_at=date(2025, 8, 7),
        disclosure_number="20250807000001",
        cfo=48776000000,
    )
    value = snapshot([current, prior, same_half], source)
    assert value.cfo == 104773000000
    assert value.cash_eq == 310886000000
    assert value.ocf_ttm is None
    assert value.reported_jquants_cash_currency["prior_fy_witness"]["matched_unit"] == "USD"
    assert value.reported_jquants_cash_currency["interim_witness"]["matched_unit"] == "JPY"
    assert "cfo" not in value.reported_jquants_cash_currency["raw_observations"]


@pytest.mark.parametrize(
    "mode", ["missing_prior_cash", "different_prior_cash", "missing_prior_cfo", "missing_prior"]
)
def test_usd_interim_keeps_current_q3_unqualified_without_prior_cash_pair(mode):
    source = record()
    rows = documents()
    prior_key = "FY:2025-12-31"
    prior = rows[prior_key]
    if mode == "missing_prior":
        del rows[prior_key]
    else:
        changes = {
            "missing_prior_cash": {"cash_eq": None},
            "different_prior_cash": {"cash_eq": 207707000001},
            "missing_prior_cfo": {"cfo": None},
        }[mode]
        rows[prior_key] = replace(prior, **changes)
    baseline = snapshot(rows.values(), replace(source, reported_cash_currency_contrast=None))
    value = snapshot(rows.values(), source)
    assert value == snapshot(reversed(tuple(rows.values())), source)
    assert (baseline.cfo, baseline.cash_eq) == (566760000, 1695490000)
    assert value.cfo is value.cash_eq is value.ocf_ttm is value.ocf_ttm_period is None
    assert value.pcfr is value.ocf_yield is value.cash_to_market_cap is None
    assert value.ttm_quality_pcfr is value.ttm_quality_ocf_yield is TTMQuality.UNAVAILABLE
    evidence = value.reported_jquants_cash_currency
    assert evidence["interim_witness"]["matched_unit"] == "USD"
    assert evidence["prior_fy_witness"] is None
    raw = evidence["raw_observations"]
    assert (raw["cfo"]["raw_amount"], raw["cfo"]["edinet_matched_unit"]) == (566760000, None)
    assert (raw["cash_eq"]["raw_amount"], raw["cash_eq"]["edinet_matched_unit"]) == (
        1695490000,
        None,
    )
    assert (value.market_cap, value.pbr, value.sales_ttm) == (
        baseline.market_cap,
        baseline.pbr,
        baseline.sales_ttm,
    )


@pytest.mark.parametrize("mode", ["complete", "missing_prior_cash", "only_prior_usd"])
def test_shared_native_generation_uses_same_unqualified_cfo_source_in_growth(mode):
    from baibai_engine.machine_analysis.generation.financial_models import (
        generate_financial_and_price_models,
    )
    from baibai_engine.machine_analysis.models.company_growth.models import (
        CompanyGrowth,
        InputRelease,
        is_current_calculation_method,
    )
    from baibai_engine.machine_analysis.observations.prices.price_models import PriceBar
    from baibai_engine.machine_analysis.screening.policies.economic_path_inputs import (
        _growth_policy_inputs,
    )

    source = record()
    rows = documents()
    if mode == "missing_prior_cash":
        rows["FY:2025-12-31"] = replace(rows["FY:2025-12-31"], cash_eq=None)
    elif mode == "only_prior_usd":
        rows["FY:2025-12-31"] = replace(rows["FY:2025-12-31"], cfo=244035000, cash_eq=1326950000)
        rows["2Q:2026-06-30"] = replace(rows["2Q:2026-06-30"], cash_eq=None)
    kwargs = dict(
        ticker="6269",
        documents=tuple(rows.values()),
        adjusted_bars=(PriceBar(ASOF, 8512, 1000),),
        adjustment_events=(),
        trading_dates=(ASOF,),
        expected_price_date=ASOF,
        sector="機械",
        as_of=ASOF,
        input_release=InputRelease(release_id="fixed-test", manifest_sha256="a" * 64),
        ttm_rules=DEFAULT_TTM_RULES,
    )
    old = generate_financial_and_price_models(
        **kwargs, edinet=replace(source, reported_cash_currency_contrast=None)
    )
    new = generate_financial_and_price_models(**kwargs, edinet=source)
    assert old[2] == new[2]
    assert new[0].calculation_revision.endswith("-mixed-cash-currency-v2")
    before = old[1].payload
    after = new[1].payload
    assert new[1].calculation_revision == old[1].calculation_revision + "-cash-currency-v2"
    assert after["calculation_method"] == new[1].calculation_revision
    assert "-mixed-cash-currency-" not in old[0].calculation_revision
    assert is_current_calculation_method(old[1].calculation_revision)
    assert is_current_calculation_method(new[1].calculation_revision)
    CompanyGrowth.model_validate(before)
    CompanyGrowth.model_validate(after)
    _growth_policy_inputs(before)
    _growth_policy_inputs(after)
    stale = {**after, "calculation_method": old[1].calculation_revision + "-cash-currency-v1"}
    assert not is_current_calculation_method(stale["calculation_method"])
    with pytest.raises(ValueError, match="unsupported company growth calculation method"):
        CompanyGrowth.model_validate(stale)
    with pytest.raises(ValueError, match="unsupported company growth calculation method"):
        _growth_policy_inputs(stale)
    affected = {}
    for previous, current in zip(before["periods"], after["periods"], strict=True):
        for a, b in zip(previous["observations"], current["observations"], strict=True):
            prior = a["metrics"].pop("operating_cash_flow", None)
            fresh = b["metrics"].pop("operating_cash_flow", None)
            if prior != fresh:
                affected[b["period_end"]] = (
                    prior["value"],
                    fresh["value"],
                    fresh["raw_reporting_amount"],
                    fresh["raw_reporting_unit"],
                )
            assert a == b
        assert previous == current
    expected = {
        "2025-09-30": (192710000, None, 192710000, "unconfirmed"),
        "2026-06-30": (645196000, None, 645196000, "USD"),
        "2026-09-30": (566760000, None, 566760000, "unconfirmed"),
    }
    if mode == "missing_prior_cash":
        del expected["2025-09-30"]
    elif mode == "only_prior_usd":
        expected = {
            "2025-09-30": (192710000, None, 192710000, "unconfirmed"),
            "2025-12-31": (244035000, None, 244035000, "USD"),
        }
    assert affected == expected
    old_cfo_change = next(
        c
        for c in before["changes"]
        if c["metric"] == "operating_cash_flow"
        and c["to_end"] == "2026-09-30"
        and c["measurement"] == "reported"
    )
    new_cfo_change = next(
        c
        for c in after["changes"]
        if c["metric"] == "operating_cash_flow"
        and c["to_end"] == "2026-09-30"
        and c["measurement"] == "reported"
    )
    assert old_cfo_change["rate"] == pytest.approx(566760000 / 192710000 - 1)
    assert new_cfo_change["rate"] is None
    for payload in (before, after):
        payload["changes"] = [c for c in payload["changes"] if c["metric"] != "operating_cash_flow"]
        payload.pop("calculation_method")
    assert before == after
