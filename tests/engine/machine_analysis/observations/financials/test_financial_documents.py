"""Minimal constructed document fixtures; no provider response bodies."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import date
from pathlib import Path
from typing import Any

import pytest
from tests.helpers.financial_documents import document, documents, seed_legacy_financial_sqlite

from baibai_engine.machine_analysis.models.company_financials.metrics.capital import (
    _resolve_capital_basis,
)
from baibai_engine.machine_analysis.models.company_financials.metrics.financial_snapshot import (
    VALUATION_CALCULATION_REVISION,
    build_financial_snapshot,
)
from baibai_engine.machine_analysis.models.company_financials.metrics.models import (
    DEFAULT_TTM_RULES,
)
from baibai_engine.machine_analysis.models.company_financials.metrics.periods import (
    _latest_actual_row,
)
from baibai_engine.machine_analysis.observations.financials.financial_documents import (
    latest_forecast_source,
    normalize_financial_summary,
    project_financial_documents,
)
from baibai_engine.machine_analysis.observations.financials.financial_periods import (
    resolve_actual_conflicts,
)
from baibai_engine.machine_analysis.observations.financials.jquants_models import (
    JQuantsFinancialSummary,
)
from baibai_engine.machine_analysis.observations.financials.jquants_normalization import (
    normalize_financial_summaries,
)
from baibai_engine.machine_analysis.observations.jquants_decode import JQuantsProviderError
from baibai_jobs.publication.datasets import LAKE_DATASETS
from baibai_jobs.publication.policy import release_policy_for_profile

ASOF = date(2026, 10, 13)


def decode(records: list[dict[str, Any]]) -> list[JQuantsFinancialSummary]:
    rows = [normalize_financial_summary(record) for record in records]
    assert all(row is not None for row in rows)
    return [row for row in rows if row is not None]


def snapshot(rows: list[JQuantsFinancialSummary]):
    rules = DEFAULT_TTM_RULES
    return build_financial_snapshot(1074, rows, None, rules, adjustment_events=(), asof_date=ASOF)


def test_document_projection_keeps_zero_and_income_source() -> None:
    raw = decode(documents())
    projected = project_financial_documents(raw, ASOF)
    assert len(projected) == 4
    assert raw[0].cumulative_eps == 33.3
    assert all(row.forecast_eps is None for row in raw)
    income = latest_forecast_source(projected)
    assert income is not None
    assert income.forecast_eps == 31.9

    result = snapshot(raw)
    assert result == snapshot(projected)
    assert result.dps_forecast_annual == 0
    assert result.per_forward == 1074 / 31.9
    assert result.earnings_forecast_source
    assert result.earnings_forecast_source["disclosure_number"] == "income-correction"
    assert result.dividend_forecast_source
    assert result.dividend_forecast_source["disclosure_number"] == "dividend"


def test_asof_excludes_later_revision() -> None:
    rows = project_financial_documents(decode(documents()), date(2026, 8, 31))
    income = latest_forecast_source(rows)
    dividend = latest_forecast_source(rows, dividend=True)
    assert income
    assert income.forecast_eps == 39.69
    assert dividend
    assert dividend.dps_forecast_annual == 7


def _yamato_forecast_reprint_documents(
    *, corrected_income: str = "47000000000", corrected_dps: str = "400"
) -> list[dict[str, Any]]:
    original = document(
        "20260428513638",
        Code="54440",
        day="2026-04-30",
        time="13:00:00",
        DocType="FYFinancialStatements_Consolidated_JP",
        CurFYSt="2025-04-01",
        CurFYEn="2026-03-31",
        CurPerSt="2025-04-01",
        CurPerEn="2026-03-31",
        NxtFYSt="2026-04-01",
        NxtFYEn="2027-03-31",
        CFO="52035000000",
        NP="62389000000",
        NxFEPS="786.58",
        NxFNp="47000000000",
        NxFOdP="68000000000",
        NxFDivAnn="400",
    )
    prior_interim = document(
        "20251030583128",
        Code="54440",
        day="2025-10-31",
        time="13:00:00",
        DocType="2QFinancialStatements_Consolidated_JP",
        CurPerType="2Q",
        CurFYSt="2025-04-01",
        CurFYEn="2026-03-31",
        CurPerSt="2025-04-01",
        CurPerEn="2025-09-30",
        CFO="37569000000",
        NP="19133000000",
    )
    latest_interim = document(
        "20261030560482",
        Code="54440",
        day="2026-11-02",
        time="13:00:00",
        DocType="2QFinancialStatements_Consolidated_JP",
        CurPerType="2Q",
        CurFYSt="2026-04-01",
        CurFYEn="2027-03-31",
        CurPerSt="2026-04-01",
        CurPerEn="2026-09-30",
        CFO="44983000000",
        NP="27556000000",
        ShOutFY="62000000",
        TrShFY="2246091",
        FEPS="1037.59",
        FNP="62000000000",
        FOdP="95500000000",
        FDivAnn="420",
    )
    correction = {
        **original,
        "DiscNo": "20261222501092",
        "DiscDate": "2026-12-23",
        "DiscTime": "09:00:00",
        "CFO": "47381000000",
        "NxFEPS": "794.95" if corrected_income != "47000000000" else original["NxFEPS"],
        "NxFNp": corrected_income,
        "NxFDivAnn": corrected_dps,
    }
    return [original, prior_interim, latest_interim, correction]


@pytest.mark.parametrize(
    ("corrected_income", "corrected_dps", "income_updated", "dps_updated"),
    [
        ("47000000000", "400", False, False),
        ("47500000000", "400", True, False),
        ("47000000000", "410", False, True),
    ],
)
def test_prior_fy_correction_changes_actual_cash_without_reprinting_later_guidance(
    corrected_income: str, corrected_dps: str, income_updated: bool, dps_updated: bool
) -> None:
    rows = decode(
        _yamato_forecast_reprint_documents(
            corrected_income=corrected_income, corrected_dps=corrected_dps
        )
    )
    expected = "20261030560482"
    corrected = "20261222501092"
    for day, ocf in [(22, 59_449_000_000), (23, 54_795_000_000)]:
        state = build_financial_snapshot(
            11_365,
            rows,
            None,
            DEFAULT_TTM_RULES,
            adjustment_events=(),
            asof_date=date(2026, 12, day),
        )
        assert state.ocf_ttm == ocf
        assert state.ocf_ttm_period is not None
        components = state.ocf_ttm_period["components"]
        assert isinstance(components, list)
        assert components[1]["disclosure_number"] == (corrected if day == 23 else "20260428513638")
        assert state.per_trailing == 11_365 * 59_753_909 / 70_812_000_000
        income_changes = day == 23 and income_updated
        dps_changes = day == 23 and dps_updated
        assert state.forecast_profit_yen == (float(corrected_income) if income_changes else 62e9)
        assert state.per_forward == 11_365 / (794.95 if income_changes else 1037.59)
        assert state.dps_forecast_annual == (float(corrected_dps) if dps_changes else 420)
        assert state.earnings_forecast_source is not None
        assert state.dividend_forecast_source is not None
        assert state.earnings_forecast_source["disclosure_number"] == (
            corrected if income_changes else expected
        )
        assert state.dividend_forecast_source["disclosure_number"] == (
            corrected if dps_changes else expected
        )


@pytest.mark.parametrize(
    "intervening",
    ["missing", "same_day_unordered", "unproven_original", "other_scope", "other_target"],
)
def test_previous_fy_next_forecast_keeps_its_order_without_an_intervening_current_forecast(
    intervening: str,
) -> None:
    original, prior_interim, latest_interim, correction = _yamato_forecast_reprint_documents()
    records = [original, prior_interim, correction]
    if intervening == "same_day_unordered":
        records.append({**latest_interim, "DiscDate": correction["DiscDate"], "DiscTime": ""})
    elif intervening == "unproven_original":
        records = [prior_interim, latest_interim, correction]
    elif intervening == "other_scope":
        records[0] = {**original, "DocType": "FYFinancialStatements_NonConsolidated_JP"}
        records.append(latest_interim)
    elif intervening == "other_target":
        records[0] = {**original, "NxtFYEn": "2027-03-30"}
        records.append(latest_interim)
    rows = project_financial_documents(decode(records), date(2026, 12, 23))
    income = latest_forecast_source(rows)
    dividend = latest_forecast_source(rows, dividend=True)
    assert income is not None
    assert dividend is not None
    if intervening == "same_day_unordered":
        assert income.forecast_status == dividend.dividend_forecast_status == "unresolved"
    else:
        assert income.disclosure_number == dividend.disclosure_number == correction["DiscNo"]
        assert income.forecast_profit == 47e9
        assert dividend.dps_forecast_annual == 400


def test_explicit_annual_revision_can_restore_the_original_forecast() -> None:
    original, prior_interim, latest_interim, correction = _yamato_forecast_reprint_documents()
    explicit = document(
        "explicit",
        Code="54440",
        day="2026-12-23",
        time="09:00:00",
        CurFYSt="2026-04-01",
        CurFYEn="2027-03-31",
        CurPerSt="2026-04-01",
        CurPerEn="2027-03-31",
        FEPS=original["NxFEPS"],
        FNP=original["NxFNp"],
        FOdP=original["NxFOdP"],
    )
    rows = project_financial_documents(
        decode([original, prior_interim, latest_interim, correction, explicit]),
        date(2026, 12, 23),
    )
    income = latest_forecast_source(rows)
    dividend = latest_forecast_source(rows, dividend=True)
    assert income is not None
    assert dividend is not None
    assert income.disclosure_number == explicit["DiscNo"]
    assert income.forecast_profit == 47e9
    assert dividend.disclosure_number == latest_interim["DiscNo"]
    assert dividend.dps_forecast_annual == 420


@pytest.mark.parametrize("fields", [{"FEPS": "20"}, {"FEPS": "20", "FNP": "100"}])
def test_eps_does_not_require_ordinary_profit(fields: dict[str, str]) -> None:
    rows = decode([document("eps-only", **fields)])
    assert snapshot(rows).per_forward == 1074 / 20


@pytest.mark.parametrize("standard", ["JP", "IFRS", "US"])
def test_nonconsolidated_supplement_does_not_override_consolidated_basis(standard) -> None:
    records = documents()
    records[0]["DocType"] = f"FYFinancialStatements_Consolidated_{standard}"
    result = snapshot(decode(records))
    assert result.per_forward == 1074 / 39.69
    assert result.earnings_forecast_source
    assert result.earnings_forecast_source["basis"] == "consolidated"


def test_target_period_changes_before_numeric_availability() -> None:
    old = document(
        "old", day="2026-08-01", CurFYSt="2026-04-01", CurFYEn="2027-03-31", FEPS="20", FDivAnn="7"
    )
    new = document("short-fy", CurFYSt="2026-04-01", CurFYEn="2026-12-31", FEPS="", FDivAnn="")
    result = snapshot(decode([old, new]))
    assert result.per_forward is None
    assert result.dps_forecast_annual is None
    assert result.earnings_forecast_source
    assert result.earnings_forecast_source["period_end"] == "2026-12-31"
    assert result.earnings_forecast_source["status"] == "unresolved"


def test_unknown_present_slot_does_not_revive_old_forecast() -> None:
    old = document("old", day="2026-08-01", FEPS="20", FDivAnn="7")
    new = document("unknown", FEPS="NaN", FDivAnn="NaN")
    result = snapshot(decode([old, new]))
    assert result.per_forward is None
    assert result.dps_forecast_annual is None


@pytest.mark.parametrize("reverse", [False, True])
def test_conflicting_same_time_forecasts_are_unresolved(reverse: bool) -> None:
    records = [
        document("later-id", FEPS="20", FDivAnn="7"),
        document("earlier-id", FEPS="30", FDivAnn="0"),
    ]
    if reverse:
        records.reverse()
    result = snapshot(decode(records))
    assert result.per_forward is None
    assert result.dps_forecast_annual is None
    assert result.earnings_forecast_source
    assert result.earnings_forecast_source["status"] == "unresolved"
    assert result.dividend_forecast_source
    assert result.dividend_forecast_source["status"] == "unresolved"


@pytest.mark.parametrize(
    "period",
    [{"CurFYSt": "", "CurFYEn": ""}, {"CurFYSt": "2026-10-01", "CurFYEn": "2026-03-31"}],
)
def test_missing_or_reversed_period_does_not_supply_forecasts(period: dict[str, str]) -> None:
    invalid = document("invalid-period", FEPS="99", FDivAnn="99", **period)
    result = snapshot(decode([invalid]))
    assert result.per_forward is None
    assert result.dps_forecast_annual is None
    assert snapshot([*decode(documents()), *decode([invalid])]).per_forward == 1074 / 31.9


def test_f_and_next_slots_are_retained_without_mixing() -> None:
    record = document(
        "both",
        FEPS="20",
        FNP="100",
        FOdP="90",
        NxFEPS="30",
        NxFNp="400",
        NxFOdP="500",
        NxtFYSt="2027-07-01",
        NxtFYEn="2028-06-30",
        FDivAnn="0",
        NxFDivAnn="7",
    )
    row = decode([record])[0]
    assert row.document_payload
    assert json.loads(row.document_payload)["NxFNp"] == "400"
    selected = latest_forecast_source(project_financial_documents([row], ASOF))
    assert selected
    assert (
        selected.forecast_eps,
        selected.forecast_profit,
        selected.forecast_ordinary_profit,
    ) == (20, 100, 90)


def test_same_time_different_docs_cannot_supply_capital_pair() -> None:
    records = [document("issued", ShOutFY="1000"), document("treasury", TrShFY="100")]
    assert _resolve_capital_basis(decode(records)).shares_ex_treasury is None


def test_financial_lake_contract_roundtrip_preserves_documents(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import UTC, datetime
    from hashlib import sha256

    from tests.helpers.lake_policy import narrow_release_policy

    from baibai_engine.storage.snapshots.duck import lake_session
    from baibai_engine.storage.snapshots.hydrate import hydrate_market_store
    from baibai_engine.storage.snapshots.objects import LakeObjectCache, LocalMirrorSource
    from baibai_engine.storage.snapshots.reader import resolve_release
    from baibai_engine.storage.snapshots.release import create_release
    from baibai_engine.storage.snapshots.writer import (
        export_dataset_snapshot,
        sealed_sqlite_snapshot,
        validate_snapshot_parity,
    )

    narrow_release_policy(monkeypatch, datasets=("jquants.fin_summaries",))
    db = tmp_path / "source.sqlite"
    mirror = tmp_path / "mirror"
    seed_legacy_financial_sqlite(
        db, documents(), requested_start=date(2026, 8, 10), requested_end=ASOF
    )
    with sealed_sqlite_snapshot(sqlite_path=db, mirror_root=mirror) as sealed:
        exported = export_dataset_snapshot(
            dataset=LAKE_DATASETS["jquants.fin_summaries"],
            mirror_root=mirror,
            source_snapshot=sealed,
            producer_git_commit="a" * 40,
            created_at=datetime(2026, 10, 14, tzinfo=UTC),
        )
    assert exported.manifest.contract_version == 5
    assert exported.manifest.layer == "l2_processed"
    assert all(
        item.key.startswith("lake/l2/processed/")
        for partition in exported.manifest.partitions
        for item in partition.objects
    )
    validate_snapshot_parity(
        sqlite_path=db,
        mirror_root=mirror,
        manifest=exported.manifest,
        dataset=LAKE_DATASETS[exported.manifest.dataset],
    )
    release_path, manifest = create_release(
        dataset_manifest_paths=[exported.manifest_path],
        mirror_root=mirror,
        release_id="financial-documents",
        created_at=datetime(2026, 10, 14, tzinfo=UTC),
        catalog=LAKE_DATASETS,
        policy=release_policy_for_profile("production"),
    )
    assert manifest.datasets["jquants.fin_summaries"].layer == "l2_processed"
    source = LocalMirrorSource(mirror)
    release = resolve_release(
        source, manifest.release_id, manifest_sha256=sha256(release_path.read_bytes()).hexdigest()
    )
    destination = tmp_path / "arrived.sqlite"
    # Hydration preserves adopted financial records; coverage belongs to the store skeleton.
    source_conn = sqlite3.connect(db)
    destination_conn = sqlite3.connect(destination)
    try:
        source_conn.backup(destination_conn)
        destination_conn.execute("DELETE FROM jquants_fin_summaries")
        destination_conn.commit()
    finally:
        source_conn.close()
        destination_conn.close()
    with lake_session() as session:
        hydrate_market_store(
            session,
            release=release,
            cache=LakeObjectCache(root=mirror, source=source),
            store=destination,
            dataset_names=("jquants.fin_summaries",),
            catalog=LAKE_DATASETS,
        )
    query = (
        "SELECT ticker, disclosed_at, disclosure_number, document_payload "
        "FROM jquants_fin_summaries ORDER BY ticker, disclosed_at, disclosure_number"
    )
    with (
        closing(sqlite3.connect(db)) as original,
        closing(sqlite3.connect(destination)) as arrived,
    ):
        stored = arrived.execute(query).fetchall()
        assert stored == original.execute(query).fetchall()
    assert len(stored) == 4
    assert snapshot(decode([json.loads(row[3]) for row in stored])).dps_forecast_annual == 0


@pytest.mark.parametrize(
    ("old_basis", "new_basis"),
    [("NonConsolidated", "Consolidated"), ("Consolidated", "NonConsolidated")],
)
def test_basis_transition_does_not_relabel_old_primary_guidance(
    old_basis: str, new_basis: str
) -> None:
    old = document(
        "old-basis-fy",
        day="2026-08-10",
        DocType=f"FYFinancialStatements_{old_basis}_JP",
        CurFYSt="2025-07-01",
        CurFYEn="2026-06-30",
        CurPerSt="2025-07-01",
        CurPerEn="2026-06-30",
        NxtFYSt="2026-07-01",
        NxtFYEn="2027-06-30",
        NxFEPS="20",
        NxFNp="100",
        NxFOdP="90",
        NxFDivAnn="7",
    )
    new = document(
        "new-basis-q1",
        DocType=f"1QFinancialStatements_{new_basis}_JP",
        CurPerType="1Q",
        CurPerEn="2026-09-30",
        FEPS="",
        FNP="",
        FOdP="",
    )
    result = snapshot(decode([old, new]))
    assert result.per_forward is None
    # Issuer DPS does not acquire a consolidated/nonconsolidated accounting basis.
    assert result.dps_forecast_annual == 7
    projected = project_financial_documents(decode([old, new]), ASOF)
    old_source = next(row for row in projected if row.disclosure_number == "old-basis-fy")
    expected_old = "nonconsolidated" if old_basis == "NonConsolidated" else "consolidated"
    expected_new = "nonconsolidated" if new_basis == "NonConsolidated" else "consolidated"
    assert old_source.forecast_basis == expected_old
    assert old_source.forecast_target_basis == expected_new
    assert old_source.forecast_status == "basis_mismatch"


@pytest.mark.parametrize("reverse", [False, True])
def test_simultaneous_statement_basis_conflict_does_not_select_by_order(reverse: bool) -> None:
    records = [
        document("nc", DocType="1QFinancialStatements_NonConsolidated_JP", FEPS="20", FNCEPS="30"),
        document(
            "consolidated", DocType="1QFinancialStatements_Consolidated_JP", FEPS="20", FNCEPS="30"
        ),
    ]
    if reverse:
        records.reverse()
    assert snapshot(decode(records)).per_forward is None
    projected = project_financial_documents(decode(records), ASOF)
    assert {row.forecast_target_basis for row in projected} == {"basis_unresolved"}
    assert {row.forecast_basis for row in projected} == {"consolidated", "nonconsolidated"}


def actual_document(number: str, **fields: Any) -> dict[str, Any]:
    return document(
        number,
        day="2026-08-10",
        DocType="FYFinancialStatements_NonConsolidated_JP",
        CurFYSt="2025-07-01",
        CurFYEn="2026-06-30",
        CurPerSt="2025-07-01",
        CurPerEn="2026-06-30",
        EPS="20",
        NP="100",
        Sales="1000",
        **fields,
    )


@pytest.mark.parametrize("reverse", [False, True])
def test_conflicting_actual_dps_does_not_hide_agreed_profit_and_sales(reverse: bool) -> None:
    from baibai_engine.machine_analysis.models.company_financials.metrics.periods import _ttm_value

    rows = decode([actual_document("paid", DivAnn="7"), actual_document("zero", DivAnn="0")])
    if reverse:
        rows.reverse()
    result = snapshot(rows)
    assert result.dps_actual_annual is None
    assert result.dividend_actual_basis == "unresolved_actual_dividend"
    assert result.dividend_actual_source
    assert [doc["disclosure_number"] for doc in result.dividend_actual_source["documents"]] == [
        "paid",
        "zero",
    ]
    rules = DEFAULT_TTM_RULES
    assert _ttm_value(rows, "profit", rules)[0] == 100
    assert _ttm_value(rows, "sales", rules)[0] == 1000
    assert result.sales_ttm == 1000


@pytest.mark.parametrize("reverse", [False, True])
def test_unknown_time_actual_agreement_is_kept_and_conflict_is_unresolved(reverse: bool) -> None:
    records = [
        actual_document("unknown-time", DiscTime="", ShOutFY="1000", TrShFY="0"),
        actual_document("known-time", ShOutFY="1000", TrShFY="0"),
    ]
    unknown, known = decode(records)
    rows = [unknown, known]
    if reverse:
        rows.reverse()
    selected = _latest_actual_row(rows, field_names=("cumulative_eps",))
    assert selected is not None
    assert selected.cumulative_eps == 20
    assert _resolve_capital_basis(rows).shares_ex_treasury == 1000
    unknown = replace(unknown, cumulative_eps=30, shares_outstanding=2000)
    contradictory = [unknown, known] if not reverse else [known, unknown]
    assert _latest_actual_row(contradictory, field_names=("cumulative_eps",)) is None
    assert _resolve_capital_basis(contradictory).shares_ex_treasury is None
    masked = resolve_actual_conflicts(contradictory)
    assert sorted((row.disclosure_number, row.sales, row.profit) for row in masked) == [
        ("known-time", 1000, 100),
        ("unknown-time", 1000, 100),
    ]
    assert all("cumulative_eps" in row.unresolved_actual_fields for row in masked)
    assert all(row.cumulative_eps is None for row in masked)
    assert {row.cumulative_eps for row in contradictory} == {20, 30}


@pytest.mark.parametrize(
    ("labels", "expected", "reason"),
    [
        ("A", 80, None),
        ("AB", None, "indeterminate_treasury_after_later_issued_observation"),
        ("AC", 80, None),
        ("ABC", None, "indeterminate_treasury_after_later_issued_observation"),
        ("ABCD", 90, None),
        ("ABCE", None, "indeterminate_treasury_after_later_issued_observation"),
        ("ACE", 80, None),
        ("ABDE", 90, None),
        ("ABF", 80, None),
        ("ABCG", 100, None),
        ("ABCH", 99, None),
    ],
)
def test_unknown_clock_cannot_revive_superseded_complete_capital_pair(labels, expected, reason):
    from baibai_engine.machine_analysis.models.company_financials.earnings import earnings_price
    from baibai_engine.machine_analysis.observations.financials.financial_documents import (
        FinancialDocumentsAt,
    )
    from baibai_engine.machine_analysis.observations.prices.price_models import PriceBar

    # All rows are observations of one issuer, same FY and day. B is
    # certainly after A even if C's clock is missing. C repeats only gross.
    records = {
        "A": ("15:30:00", "100", "20"),
        "B": ("16:00:00", "100", ""),
        "C": ("", "100", ""),
        "D": ("16:30:00", "100", "10"),
        "E": ("16:45:00", "", ""),
        "F": ("", "100", "20"),
        "G": ("16:30:00", "100", "0"),
        "H": ("16:30:00", "100", "1"),
    }
    rows = decode(
        [
            actual_document(label, DiscTime=clock, ShOutFY=issued, TrShFY=treasury)
            for label in labels
            for clock, issued, treasury in (records[label],)
        ]
    )
    for ordering in (rows, list(reversed(rows))):
        # Exercise the raw reader and the reused generation-local projection.
        for observed in (ordering, FinancialDocumentsAt(ordering, ASOF)):
            earnings = earnings_price(
                observed,
                adjusted_price=PriceBar(ASOF, 10.0, None),
                as_of=ASOF,
                adjustment_events=(),
                ttm_rules=DEFAULT_TTM_RULES,
            )
            financial = build_financial_snapshot(
                10.0,
                observed,
                None,
                DEFAULT_TTM_RULES,
                adjustment_events=(),
                asof_date=ASOF,
            )
            assert earnings.shares_ex_treasury == financial.shares_ex_treasury == expected
            assert (
                earnings.market_cap_yen
                == financial.market_cap
                == (None if expected is None else expected * 10)
            )
            assert financial.shares_outstanding == 100
            assert financial.capital_basis_failure_reason == reason
            assert earnings.unavailable_reason == reason
            assert earnings.profit_ttm_yen == 100
            assert earnings.price_yen == 10


@pytest.mark.parametrize("reverse", [False, True])
def test_new_raw_unknown_time_forecasts_compare_each_field(reverse: bool) -> None:
    records = [
        document("unknown", time="", FEPS="20", FNP="100", FOdP="90", FDivAnn="7"),
        document("known", time="16:00:00", FEPS="20", FNP="110", FOdP="90", FDivAnn="0"),
    ]
    if reverse:
        records.reverse()
    result = snapshot(decode(records))
    assert result.per_forward == 1074 / 20
    assert result.dps_forecast_annual is None
    assert result.earnings_forecast_source
    assert result.earnings_forecast_source["status"] == "partially_unresolved"
    assert result.earnings_forecast_source["disclosed_time"] is None


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("with_older_reference", [False, True])
def test_conflicting_pre_split_reference_cannot_choose_share_basis(
    reverse: bool, with_older_reference: bool
) -> None:
    from baibai_engine.machine_analysis.models.company_financials.metrics.capital import (
        _normalize_summaries_with_status,
    )
    from baibai_engine.machine_analysis.observations.prices.price_models import (
        JQuantsAdjustmentFactorEvent,
    )

    # Keep the conflicting reference period distinct from the later FY correction.
    # Otherwise that correction resolves the same cohort before reference selection.
    rows = decode(
        [actual_document("before-a", ShOutFY="1000"), actual_document("before-b", ShOutFY="500")]
    )
    rows = [
        replace(
            row,
            disclosed_at=date(2026, 7, 10),
            fiscal_period="3Q",
            period_end=date(2026, 3, 31),
        )
        for row in rows
    ]
    if with_older_reference:
        older = decode([actual_document("older", ShOutFY="1000")])[0]
        rows.insert(
            0,
            replace(
                older,
                disclosed_at=date(2026, 7, 1),
                fiscal_period="3Q",
                period_end=date(2026, 3, 31),
            ),
        )
    if reverse:
        rows.reverse()
    rows.extend(decode([actual_document("correction", ShOutFY="1000", TrShFY="0")]))
    events = [
        JQuantsAdjustmentFactorEvent(
            ticker="9999", traded_at=date(2026, 8, 1), adjustment_factor=0.5, ex_right_type="1"
        )
    ]
    result = _normalize_summaries_with_status(rows, events, ASOF)
    correction = result.summaries[-1]
    assert correction.shares_outstanding is None
    assert correction.cumulative_eps is None
    capital = _resolve_capital_basis(
        result.summaries, capital_basis_barrier=result.capital_basis_barrier
    )
    assert capital.shares_ex_treasury is None
    assert capital.failure_reason == "indeterminate_share_basis"


def test_unknown_time_agreed_raw_guidance_is_order_invariant() -> None:
    records = [
        document("unknown", time="", FEPS="20", FNP="100", FOdP="90", FDivAnn="7"),
        document("known", FEPS="20", FNP="100", FOdP="90", FDivAnn="7"),
    ]
    result = snapshot(decode(records))
    assert result == snapshot(decode(list(reversed(records))))
    assert result.per_forward == 1074 / 20
    assert result.dps_forecast_annual == 7
    assert result.earnings_forecast_source
    assert result.earnings_forecast_source["status"] == "confirmed"
    assert result.earnings_forecast_source["disclosed_time"] is None


def test_later_partial_actual_does_not_revive_conflicting_old_dps() -> None:
    rows = decode([actual_document("paid", DivAnn="7"), actual_document("zero", DivAnn="0")])
    rows = [replace(row, disclosed_at=date(2026, 7, 10)) for row in rows]
    rows.extend(decode([actual_document("later-earnings-only")]))
    result = snapshot(rows)
    assert result.dps_actual_annual is None
    assert result.dividend_actual_basis == "unresolved_actual_dividend"
    assert result.sales_ttm == 1000


def test_latest_actual_missing_fields_do_not_revive_older_revision() -> None:
    from baibai_engine.machine_analysis.models.company_financials.metrics.periods import _ttm_value

    old = actual_document("old-full")
    old["DiscDate"] = "2026-07-10"
    latest = actual_document("latest-partial", ShOutFY="1000")
    latest["NP"] = latest["Sales"] = ""
    rows = decode([old, latest])
    rules = DEFAULT_TTM_RULES
    assert _ttm_value(rows, "profit", rules)[0] is None
    assert _ttm_value(rows, "sales", rules)[0] is None


@pytest.mark.parametrize("missing_time", [None, "", float("nan")])
def test_missing_sdk_time_cannot_become_a_known_revision(missing_time: Any) -> None:
    rows = decode([document("unknown", time=missing_time, FEPS="30"), document("known", FEPS="20")])
    assert rows[0].disclosed_time is None
    assert snapshot(rows).per_forward is None


@pytest.mark.parametrize("reverse", [False, True])
def test_complementary_earnings_documents_keep_independent_fields_and_sources(
    reverse: bool,
) -> None:
    records = [document("eps", FEPS="20"), document("profit", FNP="100", FOdP="90")]
    if reverse:
        records.reverse()
    result = snapshot(decode(records))
    assert result.per_forward == 1074 / 20
    assert (result.forecast_profit_yen, result.forecast_ordinary_profit_yen) == (100, 90)
    assert result.earnings_forecast_source
    assert result.earnings_forecast_source["forecast_eps_source_records"] == "eps"
    assert result.earnings_forecast_source["forecast_profit_source_records"] == "profit"
    assert result.earnings_forecast_source["forecast_ordinary_profit_source_records"] == "profit"


@pytest.mark.parametrize("reverse", [False, True])
def test_complementary_fy_eps_and_dps_keep_both_without_joining_capital_pair(reverse: bool) -> None:
    a, b = (
        actual_document("eps", ShOutFY="1000"),
        actual_document("payout", DivAnn="7", TrShFY="100"),
    )
    a["NP"] = a["Sales"] = ""
    b["EPS"] = b["NP"] = b["Sales"] = ""
    rows = decode([a, b] if not reverse else [b, a])
    projected = {row.disclosure_number: row for row in project_financial_documents(rows, ASOF)}
    assert projected["eps"].cumulative_eps == 20
    assert snapshot(rows).dps_actual_annual == 7
    assert _resolve_capital_basis(rows).shares_ex_treasury is None


@pytest.mark.parametrize("reverse", [False, True])
def test_unresolved_only_latest_period_cannot_revive_old_profit(reverse: bool) -> None:
    from baibai_engine.machine_analysis.models.company_financials.metrics.capital import (
        _normalize_summaries_with_status,
    )
    from baibai_engine.machine_analysis.models.company_financials.metrics.periods import _ttm_value

    old = document(
        "old-fy",
        day="2025-08-10",
        DocType="FYFinancialStatements_NonConsolidated_JP",
        CurFYSt="2024-07-01",
        CurFYEn="2025-06-30",
        CurPerSt="2024-07-01",
        CurPerEn="2025-06-30",
        EPS="10",
        NP="100",
    )
    latest = [
        document(
            "latest-a",
            day="2026-08-10",
            DocType="FYFinancialStatements_NonConsolidated_JP",
            CurFYSt="2025-07-01",
            CurFYEn="2026-06-30",
            CurPerSt="2025-07-01",
            CurPerEn="2026-06-30",
            EPS="20",
            NP="200",
        ),
        document(
            "latest-b",
            day="2026-08-10",
            DocType="FYFinancialStatements_NonConsolidated_JP",
            CurFYSt="2025-07-01",
            CurFYEn="2026-06-30",
            CurPerSt="2025-07-01",
            CurPerEn="2026-06-30",
            EPS="30",
            NP="300",
        ),
    ]
    if reverse:
        latest.reverse()
    rows = decode([old, *latest])
    rules = DEFAULT_TTM_RULES
    assert _ttm_value(rows, "profit", rules)[0] is None
    normalized = _normalize_summaries_with_status(rows, (), ASOF).summaries
    assert normalized[-1].unresolved_actual_fields
    assert _ttm_value(normalized, "profit", rules)[0] is None
    assert snapshot(rows).operating_profit is None


def test_explicit_unknown_forecast_slot_is_not_an_absent_complement() -> None:
    rows = decode(
        [
            document("unknown", time="", FEPS="NaN", FNP="100"),
            document("known", FEPS="20", FOdP="90"),
        ]
    )
    result = snapshot(rows)
    assert result.per_forward is None
    assert result.earnings_forecast_source
    assert result.earnings_forecast_source["forecast_eps_source_records"] == "known,unknown"


@pytest.mark.parametrize("reverse", [False, True])
def test_conflicting_payment_allocations_cannot_select_split_adjustment_by_order(
    reverse: bool,
) -> None:

    from baibai_engine.machine_analysis.models.company_financials.metrics.dividends import (
        _reported_dividend,
    )
    from baibai_engine.machine_analysis.observations.prices.price_models import (
        JQuantsAdjustmentFactorEvent,
    )

    eps = actual_document("eps-only")
    eps["NP"] = eps["Sales"] = ""
    a, b = (
        actual_document("interim", DivAnn="7", Div2Q="7"),
        actual_document("year-end", DivAnn="7", DivFY="7"),
    )
    for record in (a, b):
        record["EPS"] = record["NP"] = record["Sales"] = ""
    records = [eps, *([b, a] if reverse else [a, b])]
    rows = decode(records)
    events = [
        JQuantsAdjustmentFactorEvent(
            ticker="9999", traded_at=date(2026, 1, 15), adjustment_factor=0.5, ex_right_type="1"
        )
    ]
    assert _reported_dividend(rows, events, ASOF).amount is None
    assert _reported_dividend(rows, (), ASOF).amount == 7


def test_financial_store_keeps_uninterpreted_provider_fields(tmp_path: Path) -> None:
    db = tmp_path / "market.sqlite"
    record = document(
        "all-fields",
        EPS="not-a-number",
        ShOutFY="",
        FEPS="0",
        NxFEPS="20",
        ProviderExtraField="uninterpreted",
    )
    seed_legacy_financial_sqlite(
        db, [record], requested_start=date(2026, 9, 14), requested_end=ASOF
    )
    with closing(sqlite3.connect(db)) as conn:
        payload = conn.execute("SELECT document_payload FROM jquants_fin_summaries").fetchone()[0]
    assert json.loads(payload) == record
    (row,) = project_financial_documents(decode([json.loads(payload)]), ASOF)
    assert row.cumulative_eps is None
    assert row.shares_outstanding is None
    assert row.forecast_eps == 0


@pytest.mark.parametrize("reverse", [False, True])
def test_conflicting_same_document_identity_does_not_choose_a_forecast(reverse):
    records = [document("duplicate", FEPS="20"), document("duplicate", FEPS="30")]
    if reverse:
        records.reverse()
    with pytest.raises(ValueError, match="conflicting financial document identity"):
        normalize_financial_summaries(records)


@pytest.mark.parametrize("late_old_correction", [False, True])
def test_expired_dividend_guidance_cannot_replace_current_zero_actual(
    late_old_correction: bool,
) -> None:
    records = [
        document(
            "old-guidance",
            day="2024-09-18",
            CurFYSt="2023-10-01",
            CurFYEn="2024-09-30",
            FDivAnn="17.5",
        ),
        document(
            "zero-actual",
            day="2025-11-27",
            DocType="FYFinancialStatements_Consolidated_JP",
            CurFYSt="2024-10-01",
            CurFYEn="2025-09-30",
            CurPerSt="2024-10-01",
            CurPerEn="2025-09-30",
            NxtFYSt="2025-10-01",
            NxtFYEn="2026-09-30",
            DivAnn="0",
            NxFDivAnn="",
        ),
        document(
            "current-quarter",
            day="2026-02-13",
            DocType="1QFinancialStatements_Consolidated_JP",
            CurFYSt="2025-10-01",
            CurFYEn="2026-09-30",
            CurPerSt="2025-10-01",
            CurPerEn="2025-12-31",
            FDivAnn="",
        ),
    ]
    if late_old_correction:
        records.append(
            document(
                "late-old-actual-correction",
                day="2026-08-10",
                DocType="FYFinancialStatements_Consolidated_JP",
                CurFYSt="2023-10-01",
                CurFYEn="2024-09-30",
                CurPerSt="2023-10-01",
                CurPerEn="2024-09-30",
                DivAnn="30",
            )
        )
    rules = DEFAULT_TTM_RULES
    result = build_financial_snapshot(
        130, decode(records), None, rules, adjustment_events=(), asof_date=date(2026, 8, 11)
    )
    assert result.dps_forecast_annual is None
    assert result.dps_actual_annual == 0


def test_actual_correction_does_not_withdraw_a_different_period_forecast() -> None:
    records = [
        document(
            "current-guidance",
            day="2026-05-15",
            CurFYSt="2026-04-01",
            CurFYEn="2027-03-31",
            FDivAnn="40",
        ),
        document(
            "prior-actual-correction",
            day="2026-05-20",
            DocType="FYFinancialStatements_Consolidated_JP",
            CurFYSt="2025-04-01",
            CurFYEn="2026-03-31",
            CurPerSt="2025-04-01",
            CurPerEn="2026-03-31",
            NxtFYSt="2026-04-01",
            NxtFYEn="2027-03-31",
            DivAnn="0",
            NxFDivAnn="",
        ),
    ]
    rules = DEFAULT_TTM_RULES
    result = build_financial_snapshot(
        1000, decode(records), None, rules, adjustment_events=(), asof_date=date(2026, 5, 20)
    )
    assert result.dps_actual_annual == 0
    assert result.dps_forecast_annual == 40


@pytest.mark.parametrize("standard", ["JP", "IFRS", "US"])
def test_native_primary_financial_values_reach_l2_without_nc_substitution(standard):
    record = documents()[0]
    record.update(
        DocType=f"FYFinancialStatements_Consolidated_{standard}",
        Sales="1000",
        OP="100",
        CFO="120",
        TA="2000",
        Eq="800",
        CashEq="300",
        NCSales="9999",
        NCOP="999",
        NCTA="9998",
        NCEq="9997",
    )
    rows = decode([record])
    (row,) = rows
    assert row.document_type == record["DocType"]
    assert (
        row.sales,
        row.operating_profit,
        row.cfo,
        row.total_assets,
        row.equity,
        row.cash_eq,
    ) == (
        1000,
        100,
        120,
        2000,
        800,
        300,
    )
    assert json.loads(row.document_payload) == record
    result = snapshot(rows)
    assert result.sales_ttm == 1000
    assert result.operating_profit_ttm == 100
    assert result.ocf_ttm == 120
    assert result.total_assets == 2000
    assert result.cash_eq == 300
    # A missing primary fact is not replaced by a supplemental individual basis.
    record.update(Sales="", OP="")
    missing = snapshot(decode([record]))
    assert missing.sales_ttm is None
    assert missing.operating_profit_ttm is None


@pytest.mark.parametrize("number", [None, "", "   "])
def test_native_identity_is_required_in_raw_and_normalized_financial_rows(number):
    record = document("unused", FNCEPS="30")
    if number is None:
        record.pop("DiscNo")
    else:
        record["DiscNo"] = number
    with pytest.raises(JQuantsProviderError, match="native DiscNo"):
        normalize_financial_summary(record)
    with pytest.raises(JQuantsProviderError, match="native DiscNo"):
        normalize_financial_summaries([record])


@pytest.mark.parametrize("missing_field", ["CurPerSt", "CurPerEn"])
def test_prior_year_comparison_requires_actual_period_dates(missing_field):
    from baibai_engine.machine_analysis.models.company_financials.metrics.periods import (
        _prior_year_summary,
    )

    old = actual_document("prior")
    old.update(
        DiscDate="2025-08-10",
        CurFYSt="2024-07-01",
        CurFYEn="2025-06-30",
        CurPerSt="2024-07-01",
        CurPerEn="2025-06-30",
    )
    current = actual_document("current")
    rules = DEFAULT_TTM_RULES
    assert (
        _prior_year_summary(decode([old, current]), rules, field_name="cumulative_eps") is not None
    )
    current[missing_field] = ""
    assert _prior_year_summary(decode([old, current]), rules, field_name="cumulative_eps") is None


@pytest.mark.parametrize("dps", [0, 7])
def test_actual_dividend_does_not_invent_missing_accrual_period(dps):
    from baibai_engine.machine_analysis.models.company_financials.metrics.dividends import (
        _reported_dividend,
    )

    record = actual_document("missing-period", DivAnn=str(dps))
    record["CurPerSt"] = ""
    result = _reported_dividend(decode([record]), (), ASOF)
    assert result.amount == (0 if dps == 0 else None)
    assert result.basis == ("actual_reported" if dps == 0 else "unresolved_actual_dividend")


@pytest.mark.parametrize("fields", [{}, {"FSales": "1000", "FOP": "100"}])
def test_annual_revision_without_point_estimate_does_not_revive_old_earnings(fields):
    old = document("old", day="2026-08-01", FEPS="20", FDivAnn="7")
    revised = document("range-or-undecided", **fields)
    result = snapshot(decode([old, revised]))
    assert result.per_forward is None
    assert result.dps_forecast_annual == 7
    assert result.earnings_forecast_source["status"] == "unresolved"
    assert result.earnings_forecast_source["disclosure_number"] == "range-or-undecided"


@pytest.mark.parametrize("period_type", ["2Q", "FY"])
@pytest.mark.parametrize("prefix", ["F", "FNC"])
def test_half_year_only_revision_keeps_annual_earnings(period_type, prefix):
    old = document("old", day="2026-08-01", FEPS="20")
    half_year = document("half", CurPerType=period_type, **{prefix + "EPS2Q": "5"})
    assert snapshot(decode([old, half_year])).per_forward == 1074 / 20


def _scope_forecast_statement(basis: str = "Consolidated") -> dict[str, Any]:
    return document(
        "scope-statement",
        day="2026-08-01",
        DocType=f"FYFinancialStatements_{basis}_JP",
        CurFYSt="2025-07-01",
        CurFYEn="2026-06-30",
        CurPerSt="2025-07-01",
        CurPerEn="2026-06-30",
        NxtFYSt="2026-07-01",
        NxtFYEn="2027-06-30",
        NxFEPS="20",
        NxFNp="100",
        NxFOdP="90",
        NxFDivAnn="7",
    )


@pytest.mark.parametrize("slot", ["current", "next"])
def test_consolidated_revision_cannot_replace_or_revive_standalone_guidance(slot):
    previous, revision = _next_year_earnings_records(
        "NonConsolidated", NxFEPS="30", NxFNp="150", NxFOdP="140"
    )
    if slot == "current":
        revision = document("revision", FEPS="30", FNP="150", FOdP="140")
    baseline = snapshot(decode([previous]))
    assert baseline.forecast_eps_yen == 20  # A standalone statement uses its primary fields.
    for records in ([previous, revision], [revision, previous]):
        result = snapshot(decode(records))
        source = result.earnings_forecast_source
        assert (source["status"], source["basis"], source["target_basis"]) == (
            "unresolved",
            "consolidated",
            "nonconsolidated",
        )
        assert source["disclosure_number"] == revision["DiscNo"]
        assert (source["period_start"], source["period_end"]) == ("2026-07-01", "2027-06-30")
        assert (
            result.forecast_eps_yen,
            result.forecast_profit_yen,
            result.forecast_ordinary_profit_yen,
            result.per_forward,
        ) == (None,) * 4
        assert result.market_cap == baseline.market_cap == 107400
        assert result.dps_forecast_annual == baseline.dps_forecast_annual == 7


@pytest.mark.parametrize(
    ("basis", "expected"),
    [("NonConsolidated", (23, 0, None)), ("Consolidated", (30, 150, 140))],
)
def test_revision_with_both_scopes_reads_only_the_matching_column(basis, expected):
    rows = [
        _scope_forecast_statement(basis),
        document("two-scopes", FEPS="30", FNP="150", FOdP="140", FNCEPS="23", FNCNP="0"),
    ]
    result = snapshot(decode(rows))
    assert (
        result.forecast_eps_yen,
        result.forecast_profit_yen,
        result.forecast_ordinary_profit_yen,
    ) == expected
    assert result.earnings_forecast_source["disclosure_number"] == "two-scopes"
    assert result.earnings_forecast_source["basis"] == basis.lower()


@pytest.mark.parametrize("slot", ["current", "next"])
def test_consolidated_annual_revision_is_independent_of_standalone_eps(slot):
    statement, revised = _next_year_earnings_records(NxFSales="1000")
    if slot == "current":
        revised = document("current-annual-revision", FSales="1000")
    baseline = snapshot(decode([statement, revised]))
    assert baseline.earnings_forecast_source["status"] == "unresolved"
    assert baseline.per_forward is None
    key = "FNCEPS" if slot == "current" else "NxFNCEPS"
    mixed = snapshot(decode([statement, {**revised, key: "23"}]))
    assert mixed.earnings_forecast_source == baseline.earnings_forecast_source
    assert mixed.per_forward is None
    assert mixed.dps_forecast_annual == baseline.dps_forecast_annual == 7


def test_explicit_consolidated_forecast_remains_when_reporting_scope_catches_up():
    statement = _scope_forecast_statement("NonConsolidated")
    revision = document("consolidated-revision", FEPS="30", FNP="150")
    first_consolidated = document(
        "new-actuals",
        day="2026-10-01",
        DocType="1QFinancialStatements_Consolidated_JP",
        CurPerType="1Q",
        CurPerEn="2026-09-30",
        EPS="6",
        NP="32",
    )
    result = snapshot(decode([statement, revision, first_consolidated]))
    assert (result.forecast_eps_yen, result.forecast_profit_yen, result.per_forward) == (
        30,
        150,
        1074 / 30,
    )
    source = result.earnings_forecast_source
    assert (source["status"], source["basis"], source["target_basis"]) == (
        "confirmed",
        "consolidated",
        "consolidated",
    )
    assert source["disclosure_number"] == "consolidated-revision"


@pytest.mark.parametrize("con_time", ["16:00:00", ""])
@pytest.mark.parametrize("nc_eps", ["23", "NaN", None])
def test_same_day_scope_revisions_use_explicit_standalone_only_if_order_is_resolved(
    con_time, nc_eps
):
    statement = _scope_forecast_statement("NonConsolidated")
    consolidated = document("consolidated-only", time=con_time, FEPS="30", FNP="150")
    # A standalone sales-only notice also has no point estimate of annual earnings.
    standalone = document("standalone-only", FNCEPS=nc_eps or "", FNCSales="300")
    forward, reverse = (
        snapshot(decode([statement, *pair]))
        for pair in ((consolidated, standalone), (standalone, consolidated))
    )
    assert forward.earnings_forecast_source == reverse.earnings_forecast_source
    for result in (forward, reverse):
        source = result.earnings_forecast_source
        assert result.forecast_eps_yen == (23 if con_time and nc_eps == "23" else None)
        assert source["status"] == (
            "confirmed" if result.forecast_eps_yen is not None else "unresolved"
        )
        assert source["basis"] == source["target_basis"] == "nonconsolidated"
        if con_time:
            assert (
                source["disclosure_number"]
                == source["forecast_eps_source_records"]
                == "standalone-only"
            )
        else:
            assert source["candidate_disclosure_numbers"] == "consolidated-only,standalone-only"
            assert source["forecast_eps_source_records"] == source["candidate_disclosure_numbers"]


@pytest.mark.parametrize(("period", "end"), [("1Q", "2026-09-30"), ("3Q", "2027-03-31")])
@pytest.mark.parametrize(("basis", "prefix"), [("Consolidated", "F"), ("NonConsolidated", "FNC")])
def test_short_revision_does_not_claim_annual_values(period, end, basis, prefix):
    records = [
        _scope_forecast_statement(basis),
        document(
            "short-scope",
            day="2026-10-01",
            CurPerType=period,
            CurPerEn=end,
            FDivAnn="9",
            **{prefix + "NP": "-30", prefix + "OdP": "-40"},
        ),
    ]
    result = snapshot(decode(records))
    assert result.forecast_profit_yen is None
    assert result.forecast_ordinary_profit_yen is None
    assert result.forecast_eps_yen is None
    assert result.per_forward is None
    assert result.forecast_full_year_loss_flag is None
    assert result.dps_forecast_annual == 9
    trace = result.earnings_forecast_source
    assert trace is not None
    assert trace["status"] == "unresolved"
    assert trace["reason"] == "ambiguous_short_period_revision"
    assert trace["reported_period_type"] == period
    assert trace["reported_period_end"] == end
    assert trace["period_end"] == "2027-06-30"
    for field in ("forecast_eps", "forecast_profit", "forecast_ordinary_profit"):
        assert trace[f"{field}_source_records"] == "short-scope"
    assert "reason" not in result.dividend_forecast_source
    original = decode(records)
    projected = project_financial_documents(original, ASOF)
    assert [row.document_payload for row in projected] == [row.document_payload for row in original]


def test_quarter_statement_can_still_supply_annual_guidance():
    quarter = document(
        "quarter-annual",
        day="2026-10-01",
        DocType="1QFinancialStatements_Consolidated_JP",
        CurPerType="1Q",
        CurPerEn="2026-09-30",
        FEPS="30",
        FNP="150",
        FOdP="140",
    )
    result = snapshot(decode([_scope_forecast_statement(), quarter]))
    assert result.per_forward == 1074 / 30
    assert result.forecast_profit_yen == 150
    assert result.earnings_forecast_source["status"] == "confirmed"
    assert "reason" not in result.earnings_forecast_source


def test_half_year_and_full_year_revision_preserves_distinct_annual_values():
    mixed = document(
        "mixed-half-and-full",
        day="2026-10-01",
        CurPerType="2Q",
        CurPerEn="2026-12-31",
        FEPS="30",
        FNP="150",
        FOdP="140",
        FEPS2Q="8",
        FNP2Q="40",
        FOdP2Q="35",
    )
    result = snapshot(decode([_scope_forecast_statement(), mixed]))
    assert result.per_forward == 1074 / 30
    assert result.forecast_profit_yen == 150
    assert result.earnings_forecast_source["status"] == "confirmed"


def test_annual_scope_barrier_survives_missing_statement_and_explicit_guidance_recovers():
    short = document(
        "short-scope",
        day="2026-10-01",
        CurPerType="1Q",
        CurPerEn="2026-09-30",
        FNP="30",
        FEPS="6",
    )
    missing = document(
        "quarter-missing",
        day="2026-10-02",
        DocType="1QFinancialStatements_Consolidated_JP",
        CurPerType="1Q",
        CurPerEn="2026-09-30",
        NP="31",
        EPS="6.2",
    )
    records = [_scope_forecast_statement(), short, missing]
    result = snapshot(decode(records))
    assert result.per_forward is None
    assert result.earnings_forecast_source["disclosure_number"] == "short-scope"
    assert result.earnings_forecast_source["status"] == "unresolved"
    actual = next(
        row
        for row in project_financial_documents(decode(records), ASOF)
        if row.disclosure_number == "quarter-missing"
    )
    assert actual.profit == 31
    recovered = snapshot(
        decode([*records, document("annual-confirmed", day="2026-10-03", FEPS="30", FNP="150")])
    )
    assert recovered.per_forward == 1074 / 30
    assert recovered.earnings_forecast_source["status"] == "confirmed"
    assert "reason" not in recovered.earnings_forecast_source


def test_unknown_time_scope_conflict_keeps_provenance_through_merged_sources():
    short = document(
        "short-unknown-time",
        day="2026-10-01",
        time="",
        CurPerType="1Q",
        CurPerEn="2026-09-30",
        FNP="30",
    )
    annual = document("annual-same-day", day="2026-10-01", time="17:00:00", FEPS="30", FNP="150")
    result = snapshot(decode([_scope_forecast_statement(), short, annual]))
    assert result.per_forward is None
    trace = result.earnings_forecast_source
    assert trace["status"] == "unresolved"
    assert trace["reason"] == "ambiguous_short_period_revision"
    assert trace["scope_conflict_source_records"] == "short-unknown-time"
    assert trace["candidate_disclosure_numbers"] == "annual-same-day,short-unknown-time"
    assert "reported_period_end" not in trace


@pytest.mark.parametrize("reverse", [False, True])
def test_simultaneous_explicit_annual_revision_resolves_short_period_scope(reverse):
    short = document(
        "short-same-time",
        day="2026-10-01",
        CurPerType="1Q",
        CurPerEn="2026-09-30",
        FEPS="8",
        FNP="40",
    )
    annual = document("annual-same-time", day="2026-10-01", FEPS="30", FNP="150")
    revisions = [annual, short] if reverse else [short, annual]
    result = snapshot(decode([_scope_forecast_statement(), *revisions]))
    assert result.forecast_profit_yen == 150
    assert result.per_forward == 1074 / 30
    assert result.earnings_forecast_source["disclosure_number"] == "annual-same-time"
    assert "reason" not in result.earnings_forecast_source
    conflicting = document("other-annual", day="2026-10-01", FEPS="31", FNP="155")
    conflict = snapshot(decode([_scope_forecast_statement(), *revisions, conflicting]))
    assert conflict.per_forward is None
    assert conflict.forecast_profit_yen is None
    assert conflict.earnings_forecast_source["status"] == "unresolved"


def test_short_current_revision_does_not_poison_explicit_next_year_slot():
    record = document(
        "next-year",
        CurPerType="1Q",
        CurPerEn="2026-09-30",
        FNP="30",
        NxtFYSt="2027-07-01",
        NxtFYEn="2028-06-30",
        NxFEPS="40",
        NxFNp="200",
    )
    projected = project_financial_documents(decode([record]), date(2027, 8, 1))
    source = latest_forecast_source(projected)
    assert source is not None
    assert source.forecast_eps == 40
    assert source.forecast_profit == 200
    assert source.forecast_status == "confirmed"
    assert not source.forecast_scope_conflict_sources


@pytest.mark.parametrize("fields", [{}, {"FDiv2Q": "3"}, {"FDiv2Q": "3", "FDivFY": "4"}])
def test_dividend_revision_without_annual_value_does_not_invent_or_revive_it(fields):
    old = document("old", day="2026-08-01", FEPS="20", FDivAnn="7")
    revised = document("undecided-dividend", DocType="DividendForecastRevision", **fields)
    result = snapshot(decode([old, revised]))
    assert result.dps_forecast_annual is None
    assert result.per_forward == 1074 / 20
    assert result.dividend_forecast_source["status"] == "unresolved"


@pytest.mark.parametrize("reverse", [False, True])
def test_same_time_unknown_revision_cannot_be_hidden_by_numeric_document(reverse):
    records = [document("numeric", FEPS="20"), document("unresolved")]
    if reverse:
        records.reverse()
    assert snapshot(decode(records)).per_forward is None


def test_new_numeric_guidance_resolves_previous_unknown_revision():
    records = [
        document("old", day="2026-08-01", FEPS="20"),
        document("unresolved"),
        document("new", day="2026-10-01", FEPS="30"),
    ]
    assert snapshot(decode(records)).per_forward == 1074 / 30


@pytest.mark.parametrize(
    "field,value",  # noqa: PT006 - preserve the existing test parameter spelling
    [("CurPerSt", ""), ("CurPerEn", ""), ("CurPerSt", "2027-01-01")],
)
@pytest.mark.parametrize("dps", [0, 7])
def test_actual_dividend_period_validity_keeps_unknown_or_observed_zero(field, value, dps):

    from baibai_engine.machine_analysis.models.company_financials.metrics.dividends import (
        _reported_dividend,
    )

    record = actual_document("invalid-period", DivAnn=str(dps))
    record[field] = value
    expected = 0 if dps == 0 else None
    assert _reported_dividend(decode([record]), (), ASOF).amount == expected


@pytest.mark.parametrize("new_basis", ["Consolidated", "NonConsolidated"])
@pytest.mark.parametrize("late_old_correction", [False, True])
@pytest.mark.parametrize("revision", [False, True])
def test_short_fiscal_year_uses_current_statement_basis(new_basis, late_old_correction, revision):
    old_basis = "NonConsolidated" if new_basis == "Consolidated" else "Consolidated"
    old = document(
        "old-quarter",
        day="2026-08-10",
        DocType=f"1QFinancialStatements_{old_basis}_JP",
        CurPerType="1Q",
        CurFYSt="2026-04-01",
        CurFYEn="2027-03-31",
        CurPerSt="2026-04-01",
        CurPerEn="2026-06-30",
    )
    current = document(
        "short-year",
        day="2027-02-10",
        DocType=f"FYFinancialStatements_{new_basis}_JP",
        CurFYSt="2026-04-01",
        CurFYEn="2026-12-31",
        CurPerSt="2026-04-01",
        CurPerEn="2026-12-31",
        NxtFYSt="2027-01-01",
        NxtFYEn="2027-12-31",
        NxFEPS="20",
    )
    records = [old, current]
    if late_old_correction:
        records.append({**old, "DiscNo": "old-correction", "DiscDate": "2027-02-12"})
    if revision:
        records.append(
            document(
                "new-revision",
                day="2027-02-13",
                CurFYSt="2027-01-01",
                CurFYEn="2027-12-31",
                CurPerSt="2027-01-01",
                CurPerEn="2027-12-31",
                **{"FNCEPS" if new_basis == "NonConsolidated" else "FEPS": "25"},
            )
        )
    for ordered in (records, list(reversed(records))):
        projected = project_financial_documents(decode(ordered), date(2027, 2, 15))
        source = latest_forecast_source(projected)
        assert source is not None
        assert source.forecast_eps == (25 if revision else 20)
        assert source.forecast_target_basis == new_basis.lower()
        assert source.disclosure_number == ("new-revision" if revision else "short-year")
        result = build_financial_snapshot(
            1000,
            decode(ordered),
            None,
            DEFAULT_TTM_RULES,
            adjustment_events=(),
            asof_date=date(2027, 2, 15),
        )
        assert result.per_forward == 1000 / (25 if revision else 20)


@pytest.mark.parametrize("different_operand", [None, 0, 1])
@pytest.mark.parametrize("current_basis", ["Consolidated", "NonConsolidated"])
def test_ttm_does_not_add_different_statement_bases(different_operand, current_basis):
    from baibai_engine.machine_analysis.models.company_financials.metrics.periods import _ttm_value
    from baibai_engine.machine_analysis.observations.financials.metric_quality import TTMQuality

    periods = [
        ("prior-quarter", "2025-08-10", "2025-04-01", "2025-06-30", "2026-03-31", "1Q", "20"),
        ("prior-year", "2026-05-10", "2025-04-01", "2026-03-31", "2026-03-31", "FY", "100"),
        ("current-quarter", "2026-08-10", "2026-04-01", "2026-06-30", "2027-03-31", "1Q", "30"),
    ]
    records = []
    for index, (number, day, start, end, fy_end, period, value) in enumerate(periods):
        basis = current_basis
        if index == different_operand:
            basis = "NonConsolidated" if current_basis == "Consolidated" else "Consolidated"
        records.append(
            document(
                number,
                day=day,
                DocType=f"{period}FinancialStatements_{basis}_JP",
                CurFYSt=start,
                CurFYEn=fy_end,
                CurPerSt=start,
                CurPerEn=end,
                CurPerType=period,
                Sales=value,
                OP=value,
                NP=value,
                CFO=value,
            )
        )
    expected = (
        (110.0, TTMQuality.EXACT) if different_operand is None else (None, TTMQuality.UNAVAILABLE)
    )
    for rows in (records, list(reversed(records))):
        decoded = decode(rows)
        for field in ("sales", "operating_profit", "profit", "cfo"):
            assert _ttm_value(decoded, field, DEFAULT_TTM_RULES) == expected
        # Single-period reported facts remain usable; no raw value is rewritten.
        assert {row.sales for row in decoded} == {20, 100, 30}


@pytest.mark.parametrize("new_basis", ["Consolidated", "NonConsolidated"])
@pytest.mark.parametrize("late_correction", [False, True])
def test_financial_yoy_does_not_compare_different_scopes_but_keeps_issuer_shares(
    new_basis, late_correction
):
    old_basis = "NonConsolidated" if new_basis == "Consolidated" else "Consolidated"
    old = document(
        "prior-quarter",
        day="2025-08-10",
        DocType=f"1QFinancialStatements_{old_basis}_JP",
        CurPerType="1Q",
        CurFYSt="2025-04-01",
        CurFYEn="2026-03-31",
        CurPerSt="2025-04-01",
        CurPerEn="2025-06-30",
        EPS="10",
        Sales="100",
        CFO="20",
        OP="30",
        ShOutFY="1000",
        TrShFY="0",
    )
    current = document(
        "current-quarter",
        day="2026-08-10",
        DocType=f"1QFinancialStatements_{new_basis}_JP",
        CurPerType="1Q",
        CurFYSt="2026-04-01",
        CurFYEn="2027-03-31",
        CurPerSt="2026-04-01",
        CurPerEn="2026-06-30",
        EPS="20",
        Sales="200",
        CFO="40",
        OP="60",
        ShOutFY="900",
        TrShFY="0",
    )
    records = [old, current]
    if late_correction:
        # Do not search backwards past a newer contrary basis for a comparable row.
        earlier = {**old, "DocType": f"1QFinancialStatements_{new_basis}_JP"}
        correction = {**old, "DiscNo": "prior-correction", "DiscDate": "2026-08-12"}
        records = [earlier, current, correction]
    for ordered in (records, list(reversed(records))):
        result = build_financial_snapshot(
            1000,
            decode(ordered),
            None,
            DEFAULT_TTM_RULES,
            adjustment_events=(),
            asof_date=date(2026, 8, 15),
        )
        assert result.net_share_change_yoy == pytest.approx(-0.1)
        assert result.sales == 200


@pytest.mark.parametrize("value", [False, True])
def test_boolean_native_financial_values_remain_raw_but_not_numeric(value):
    record = document(
        "boolean-values",
        DocType="FYFinancialStatements_Consolidated_JP",
        EPS=value,
        ShOutFY=value,
        FEPS=value,
        FNCEPS="99",
        FDivAnn=value,
    )
    (row,) = project_financial_documents(decode([record]), ASOF)
    assert row.cumulative_eps is None
    assert row.shares_outstanding is None
    assert row.forecast_eps is None
    assert row.dps_forecast_annual is None
    # The selected primary slot stays unknown; supplemental NC guidance does not win.
    assert row.forecast_basis == "consolidated"
    assert ("forecast_eps", ("boolean-values",)) in row.forecast_field_sources
    assert json.loads(row.document_payload) == record


@pytest.mark.parametrize("component", ["NxFDiv2Q", "NxFDivFY"])
@pytest.mark.parametrize("value", ["0", "3", "NaN"])
def test_next_year_dividend_component_revision_blocks_stale_annual_guidance(component, value):
    period = {
        "CurFYSt": "2025-07-01",
        "CurFYEn": "2026-06-30",
        "CurPerSt": "2025-07-01",
        "CurPerEn": "2026-06-30",
        "NxtFYSt": "2026-07-01",
        "NxtFYEn": "2027-06-30",
    }
    old = document("old-next-year", day="2026-08-01", NxFDivAnn="7", **period)
    revised = document(
        "next-year-revision",
        DocType="DividendForecastRevision",
        NxFDivAnn="",
        **period,
        **{component: value},
    )
    for records in ([old, revised], [revised, old]):
        result = snapshot(decode(records))
        assert result.dps_forecast_annual is None
        assert result.dividend_forecast_source["status"] == "unresolved"
        assert result.dividend_forecast_source["disclosure_number"] == "next-year-revision"
        assert (
            result.dividend_forecast_source["dps_forecast_annual_source_records"]
            == "next-year-revision"
        )


def test_previous_year_dividend_revision_does_not_withdraw_next_year_guidance():
    period = {
        "CurFYSt": "2025-07-01",
        "CurFYEn": "2026-06-30",
        "CurPerSt": "2025-07-01",
        "CurPerEn": "2026-06-30",
        "NxtFYSt": "2026-07-01",
        "NxtFYEn": "2027-06-30",
    }
    old = document("old-next-year", day="2026-08-01", NxFDivAnn="7", **period)
    revised = document(
        "previous-year-revision",
        DocType="DividendForecastRevision",
        FDivAnn="0",
        NxFDivAnn="",
        NxFDiv2Q="",
        **period,
    )
    assert snapshot(decode([old, revised])).dps_forecast_annual == 7
    # Ordinary statements may omit annual guidance without withdrawing it.
    ordinary = {**revised, "DocType": "FYFinancialStatements_Consolidated_JP", "NxFDiv2Q": "3"}
    assert snapshot(decode([old, ordinary])).dps_forecast_annual == 7
    # Explicit unknown annual guidance supersedes the old numeric amount.
    revised["NxFDivAnn"] = "NaN"
    unresolved = snapshot(decode([old, revised]))
    assert unresolved.dps_forecast_annual is None
    assert unresolved.dividend_forecast_source["status"] == "unresolved"
    # Explicit annual zero for the applicable next year is usable and supersedes it.
    revised["NxFDivAnn"] = "0"
    result = snapshot(decode([old, revised]))
    assert result.dps_forecast_annual == 0


@pytest.mark.parametrize(
    ("profit", "ordinary", "expected"),
    [("", "", None), ("10", "", None), ("-10", "", True), ("", "-1", True), ("10", "5", False)],
)
def test_forecast_loss_flag_preserves_unknown(profit, ordinary, expected):
    result = snapshot(decode([document("partial-loss", FNP=profit, FOdP=ordinary)]))
    assert result.forecast_full_year_loss_flag is expected


def _next_year_earnings_records(basis="Consolidated", **fields):
    old = _scope_forecast_statement(basis)
    old.update(NP="1000", ShOutFY="100", TrShFY="0")
    revised = {
        **old,
        "DiscNo": "next-year-annual-revision",
        "DiscDate": "2026-09-14",
        "DocType": "EarnForecastRevision",
        "NxFEPS": "",
        "NxFNp": "",
        "NxFOdP": "",
        "NxFDivAnn": "",
        **fields,
    }
    return [old, revised]


@pytest.mark.parametrize(
    ("basis", "prefix"),
    [("Consolidated", "NxF"), ("NonConsolidated", "NxF"), ("NonConsolidated", "NxFNC")],
)
@pytest.mark.parametrize("field", ["Sales", "OP"])
@pytest.mark.parametrize("value", ["0", "100", "NaN"])
def test_next_year_annual_revision_does_not_revive_old_earnings(basis, prefix, field, value):
    records = _next_year_earnings_records(basis, **{prefix + field: value})
    original = decode(records)
    baseline = snapshot(original[:1])
    for rows in (original, list(reversed(original))):
        result = snapshot(rows)
        assert result.forecast_eps_yen is None
        assert result.forecast_profit_yen is None
        assert result.forecast_ordinary_profit_yen is None
        assert result.forecast_full_year_loss_flag is None
        assert result.per_forward is None
        assert result.dps_forecast_annual == baseline.dps_forecast_annual == 7
        assert result.market_cap == baseline.market_cap == 107400
        source = result.earnings_forecast_source
        assert source["status"] == "unresolved"
        assert source["disclosure_number"] == "next-year-annual-revision"
        assert source["period_start"] == "2026-07-01"
        assert source["period_end"] == "2027-06-30"
        for name in ("forecast_eps", "forecast_profit", "forecast_ordinary_profit"):
            assert source[f"{name}_source_records"] == "next-year-annual-revision"
    projected = project_financial_documents(original, ASOF)
    assert [r.document_payload for r in projected] == [r.document_payload for r in original]


@pytest.mark.parametrize(
    "fields",
    [
        {},
        {"FSales": "100", "FOP": "10"},
        {"NxFEPS2Q": "5"},
        {"NxFNCOP2Q": "5"},
        {"NxFNCSales": "100"},
        {"NxFSales": "100", "DocType": "FYFinancialStatements_Consolidated_JP"},
        {"NxFSales": "100", "DiscDate": "2026-10-14"},
    ],
)
def test_next_year_without_applicable_annual_revision_keeps_guidance(fields):
    result = snapshot(decode(_next_year_earnings_records(**fields)))
    assert result.forecast_eps_yen == 20
    assert result.per_forward == 53.7
    assert result.forecast_profit_yen == 100
    assert result.earnings_forecast_source["disclosure_number"] == "scope-statement"


@pytest.mark.parametrize("value", ["0", "-10", "30"])
def test_next_year_new_point_estimate_recovers_guidance(value):
    records = _next_year_earnings_records(NxFSales="100")
    recovered = {
        **records[-1],
        "DiscNo": "new-point-estimate",
        "DiscDate": "2026-10-01",
        "NxFEPS": value,
        "NxFNp": value,
        "NxFOdP": value,
    }
    result = snapshot(decode([*records, recovered]))
    assert result.forecast_eps_yen == float(value)
    assert result.forecast_profit_yen == float(value)
    assert result.forecast_ordinary_profit_yen == float(value)
    assert result.earnings_forecast_source["status"] == "confirmed"
    assert result.earnings_forecast_source["disclosure_number"] == "new-point-estimate"


def test_next_year_annual_revision_reaches_generated_financials():
    from baibai_engine.machine_analysis.generation.financial_models import (
        generate_financial_and_price_models,
    )
    from baibai_engine.machine_analysis.models.company_growth.models import InputRelease
    from baibai_engine.machine_analysis.observations.prices.price_models import PriceBar

    records = _next_year_earnings_records(NxFSales="1000", NxFOP="100")
    models = generate_financial_and_price_models(
        ticker="9999",
        documents=decode(records),
        adjusted_bars=(PriceBar(traded_at=ASOF, price=1074, turnover_value=1000000),),
        adjustment_events=(),
        trading_dates=(ASOF,),
        expected_price_date=ASOF,
        sector=None,
        as_of=ASOF,
        input_release=InputRelease(release_id="synthetic-release", manifest_sha256="a" * 64),
        ttm_rules=DEFAULT_TTM_RULES,
    )
    model = next(item for item in models if item.model_id == "company_financials")
    assert model.calculation_revision.startswith(VALUATION_CALCULATION_REVISION + "-")
    financial = model.payload["financial"]
    assert financial["forecast_eps_yen"] is None
    assert financial["per_forward"] is None
    assert financial["forecast_profit_yen"] is None
    assert financial["forecast_full_year_loss_flag"] is None
    assert financial["earnings_forecast_source"]["status"] == "unresolved"
    assert financial["earnings_forecast_source"]["disclosure_number"] == "next-year-annual-revision"
    assert financial["market_cap"] == 107400
    assert financial["dps_forecast_annual"] == 7
