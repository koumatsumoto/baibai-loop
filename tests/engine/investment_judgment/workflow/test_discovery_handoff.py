"""候補にない指定銘柄でも、同じ世代の観測から調べられる。"""

import json
from datetime import UTC, date, datetime, timedelta

import pytest
from tests.helpers.edinet_csv_zip import _edinet_csv_zip
from tests.helpers.model_generation import (
    fixture_plan,
    generation,
    indexed_fixture_selection,
    publish_generation,
)

from baibai_engine.cli.investment_judgment import main
from baibai_engine.cli.opportunity import main as opportunity_main
from baibai_engine.investment_judgment.workflow.selection import ResearchRequest
from baibai_engine.investment_judgment.workflow.selection_query import (
    load_generated_selection_context,
)
from baibai_engine.machine_analysis.generation.contracts import GeneratedModel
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
from baibai_engine.machine_analysis.screening.selection_store import ScreeningSelectionStore


def test_named_company_read_keeps_negative_profit_distinct_from_unknown_cash(tmp_path):
    runs, app = tmp_path / "runs", tmp_path / "app"
    source = generation().model_copy(
        update={
            "subject_plan": fixture_plan(stocks=("1234", "9999")),
            "models": (
                GeneratedModel(
                    model_id="company_financials",
                    subject="9999",
                    calculation_revision="synthetic-financial-v1",
                    payload={
                        "financial": {"ocf_ttm": None},
                        "earnings_price": {"profit_ttm_yen": -7.0},
                    },
                ),
            ),
        }
    )
    publish_generation(source, path=runs)
    index_id, published = indexed_fixture_selection(source, ("1234", "9999"))
    ScreeningSelectionStore(runs).publish(index_id, published)
    assert published.universe_tickers == ("1234", "9999")
    before = runs.read_bytes()
    result = load_generated_selection_context(
        request=ResearchRequest(
            text="候補外の回復仮説", scope="specified_stocks", requested_tickers=("9999",)
        ),
        generation_id=source.generation_id,
        screening_selection_id=None,
        research_as_of=source.as_of,
        known_at=datetime(2026, 10, 25, 9, tzinfo=UTC),
        runs_path=runs,
        db_path=app,
    )
    assert result["requested_tickers"] == ("9999",)
    assert not result["candidate_tickers"]
    assert result["screening_selection_id"] is None
    financial = result["model_inputs"]["securities"]["9999"]["models"]["company_financials"]
    assert financial["financial"]["ocf_ttm"] is None
    assert financial["earnings_price"]["profit_ttm_yen"] == -7.0
    assert runs.read_bytes() == before
    assert not app.exists()


@pytest.mark.parametrize(
    (
        "operating_cash",
        "ppe_paid",
        "intangible_paid",
        "lease",
        "after_ppe",
        "after_both",
        "after_lease",
    ),
    [
        (326_287_000_000, 166_436_000_000, 22, None, 159_851_000_000, 159_850_999_978, None),
        (136_000_000, 12_532_000_000, 0, 0, -12_396_000_000, -12_396_000_000, -12_396_000_000),
        (136_000_000, None, 22, -4, None, None, None),
        # 9729: detached reported amounts, displayed millions converted to JPY.
        (4_431_000_000, 1_763_000_000, 648_000_000, None, 2_668_000_000, 2_020_000_000, None),
        # 3834: published non-consolidated H1 S100ZFIH p.13, in JPY.
        (1_416_000_000, 275_000_000, 1_171_000_000, None, 1_141_000_000, -30_000_000, None),
        # 7466: consolidated H1 S100ZDLR p.14, displayed millions converted to JPY.
        (
            2_026_000_000,
            226_000_000,
            166_000_000,
            -76_000_000,
            1_800_000_000,
            1_634_000_000,
            1_558_000_000,
        ),
        # 9709: issuer consolidated H1 CF, displayed thousands converted to JPY.
        (964_024_000, 27_214_000, 224_304_000, -7_054_000, 936_810_000, 712_506_000, 705_452_000),
        (100, 40, None, None, 60, None, None),
        (100, 40, -7, None, 60, None, None),
        (100, 40, False, None, 60, None, None),
        (100, 40, "7", None, 60, None, None),
        (100, 40, 10, 7, 60, 50, None),
        (100, 40, 10, False, 60, 50, None),
        (100, 40, 10, "-7", 60, 50, None),
    ],
)
def test_discovery_cli_details_keep_reported_interim_cash_when_annual_yield_is_unknown(
    tmp_path,
    capsys,
    operating_cash,
    ppe_paid,
    intangible_paid,
    lease,
    after_ppe,
    after_both,
    after_lease,
):
    is_asahi_net_example = operating_cash == 1_416_000_000
    source = {1_416_000_000: "S100ZFIH", 2_026_000_000: "S100ZDLR"}.get(
        operating_cash, "interim-fixture"
    )
    basis = "non_consolidated" if is_asahi_net_example else "consolidated"
    financial = {
        "financial": {
            "fcf_yield": None,
            "edinet_source_doc_id": source,
            "edinet_capex_source": "purchase_of_fixed_assets" if after_both is not None else None,
            "edinet_reported_flows": {
                "source_doc_id": source,
                "amount_unit": "JPY",
                "period_kind": "interim",
                "consolidation_basis": basis,
                "amounts": {
                    "operating_cash_flow": operating_cash,
                    "capex_ppe_reported": ppe_paid,
                    "capex_intangible_reported": intangible_paid,
                    "capex": operating_cash - after_both if after_both is not None else None,
                    "free_cash_flow": after_both,
                    "financing_lease_repayments_cash_effect": lease,
                },
            },
        }
    }
    evidence, packets = _read_named_cash_views(tmp_path, capsys, financial)
    assert "reported_cash_after_capex" not in evidence
    note = evidence.get("reported_cash_after_ppe")
    after_lease_key = "operating_cash_flow_after_ppe_intangible_and_lease_repayments"
    assert note is None or "operating_cash_flow_after_ppe_and_lease_repayments" not in note
    lease_key = "financing_lease_repayments_cash_effect"
    if after_lease is None:
        assert note is None or (after_lease_key not in note and lease_key not in note)
    else:
        assert note[lease_key] == lease
        assert note[after_lease_key] == after_lease
        assert "借入金・社債の元本" in note["interpretation"]
    for packet in packets:
        assert "reported_cash_after_capex" not in packet
        assert packet.get("reported_cash_after_ppe") == note
        if "cash_flow_warning" in packet:
            assert (after_lease_key in packet["cash_flow_warning"]["affected_amounts"]) is (
                after_lease is not None
            )
    if after_ppe is None:
        assert note is None
    else:
        assert note["source_doc_id"] == source
        assert note["period_kind"] == "interim"
        assert note["consolidation_basis"] == basis
        assert note["amount_unit"] == "JPY"
        assert note["operating_cash_flow"] == operating_cash
        assert note["capex_ppe_reported"] == ppe_paid
        assert note["operating_cash_flow_after_ppe"] == after_ppe
        assert "FCF" in note["interpretation"]
        assert note["interpretation"].startswith("中間期の報告額（直近12か月ではない）。")
        if after_both is None:
            assert "capex_intangible_reported" not in note
            assert "operating_cash_flow_after_ppe_and_intangible" not in note
        else:
            assert note["capex_intangible_reported"] == intangible_paid
            assert note["operating_cash_flow_after_ppe_and_intangible"] == after_both
            assert "開示された有形・無形取得控除後の営業CF" in note["interpretation"]
            if after_lease is None:
                assert "リース・借入金・社債の返済は未控除。" in note["interpretation"]


@pytest.mark.parametrize(
    ("doc_id", "period", "scope", "ocf", "ppe", "lease", "variation", "expected"),
    [
        # 7888: saved annual observation S100YZ2B; unknown intangible acquisition.
        (
            "S100YZ2B",
            "annual",
            "consolidated",
            8_414_000_000,
            6_248_000_000,
            -1_721_000_000,
            None,
            445_000_000,
        ),
        # 8018: saved interim statement S100ZCAR; known lease flips the partial subtotal.
        (
            "S100ZCAR",
            "interim",
            "consolidated",
            506_000_000,
            440_000_000,
            -237_000_000,
            None,
            -171_000_000,
        ),
        ("fixture", "interim", "non_consolidated", 100, 40, 0, None, 60),
        ("fixture", "interim", "consolidated", 100, 40, None, None, None),
        ("fixture", "interim", "consolidated", 100, 40, 7, None, None),
        ("fixture", "interim", "consolidated", 100, 40, True, None, None),
        ("fixture", "interim", "consolidated", 100, 40, "-7", None, None),
        ("fixture", "interim", "consolidated", -1e308, 0, -1e308, None, None),
        ("fixture", "interim", "consolidated", 100, 40, -7, "missing_lease", None),
        ("fixture", "interim", "consolidated", 100, 40, -7, "missing_intangible", None),
        ("fixture", "interim", "consolidated", 100, 40, -7, "invalid_intangible", None),
        ("fixture", "interim", "unknown", 100, 40, -7, None, None),
        ("fixture", "interim", "consolidated", 100, 40, -7, "usd", None),
    ],
)
def test_named_cash_views_retain_ppe_and_lease_without_inventing_intangible(
    tmp_path, capsys, doc_id, period, scope, ocf, ppe, lease, variation, expected
):
    amounts = {
        "operating_cash_flow": ocf,
        "capex_ppe_reported": ppe,
        "capex_intangible_reported": None,
        "financing_lease_repayments_cash_effect": lease,
    }
    if variation == "missing_lease":
        amounts.pop("financing_lease_repayments_cash_effect")
    if variation == "missing_intangible":
        amounts.pop("capex_intangible_reported")
    if variation == "invalid_intangible":
        amounts["capex_intangible_reported"] = -7
    financial = {
        "financial": {
            "fcf_yield": None,
            "edinet_reported_flows": {
                "source_doc_id": doc_id,
                "amount_unit": "USD" if variation == "usd" else "JPY",
                "period_kind": period,
                "consolidation_basis": scope,
                "amounts": amounts,
            },
        }
    }
    evidence, packets = _read_named_cash_views(tmp_path, capsys, financial)
    partial_key = "operating_cash_flow_after_ppe_and_lease_repayments"
    full_key = "operating_cash_flow_after_ppe_intangible_and_lease_repayments"
    lease_key = "financing_lease_repayments_cash_effect"
    for view in [evidence, *packets]:
        note = view.get("reported_cash_after_ppe")
        if scope == "unknown" or variation == "usd":
            assert note is None
            continue
        assert note["operating_cash_flow_after_ppe"] == ocf - ppe
        assert note["period_kind"] == period
        assert note["consolidation_basis"] == scope
        assert "capex_intangible_reported" not in note
        assert full_key not in note
        if expected is None:
            assert partial_key not in note
            assert lease_key not in note
        else:
            assert note[partial_key] == expected
            assert note[lease_key] == lease
            assert "無形固定資産の取得額は不明" in note["interpretation"]
            assert "FCF" in note["interpretation"]
            assert note["interpretation"].startswith("中間期の報告額（直近12か月ではない）。") == (
                period == "interim"
            )
    for packet in packets:
        if warning := packet.get("cash_flow_warning"):
            assert (partial_key in warning["affected_amounts"]) == (expected is not None)


@pytest.mark.parametrize(
    ("source", "ocf", "intangible", "lease", "after", "after_lease"),
    [
        ("S100ZDX4", 28_938_000, 341_080_000, None, -312_142_000, None),
        ("S100ZHPX", 1_987_000_000, 437_000_000, -2_937_000_000, 1_550_000_000, -1_387_000_000),
        ("fixture", 12, 0, 0, 12, 12),
        ("fixture", -12, 4, 1, -16, None),
    ],
)
def test_named_cash_views_retain_intangible_only_as_partial(
    tmp_path, capsys, source, ocf, intangible, lease, after, after_lease
):
    # Exact reported values for the first two rows; a synthetic funding-sector envelope.
    financial = {
        "financial": {
            "edinet_source_doc_id": source,
            "edinet_reported_flows": {
                "source_doc_id": source,
                "amount_unit": "JPY",
                "period_kind": "interim",
                "consolidation_basis": "consolidated",
                "amounts": {
                    "operating_cash_flow": ocf,
                    "capex_ppe_reported": None,
                    "capex_intangible_reported": intangible,
                    "capex": None,
                    "free_cash_flow": None,
                    "financing_lease_repayments_cash_effect": lease,
                },
            },
        }
    }
    evidence, packets = _read_named_cash_views(
        tmp_path, capsys, financial, sector="証券・商品先物取引業"
    )
    after_key = "operating_cash_flow_after_intangible"
    lease_key = "operating_cash_flow_after_intangible_and_lease_repayments"
    for view in [evidence, *packets]:
        assert "reported_cash_after_ppe" not in view
        assert "reported_cash_after_capex" not in view
        note = view["reported_cash_after_intangible"]
        assert note["source_doc_id"] == source
        assert note["capex_intangible_reported"] == intangible
        assert note[after_key] == after
        assert "有形固定資産の取得単独額は未確定" in note["interpretation"]
        assert "別掲・合算の取得支出も未控除" in note["interpretation"]
        assert "中間期" in note["interpretation"]
        assert "分配余力ではない" in note["interpretation"]
        assert "operating_cash_flow_after_ppe_and_intangible" not in note
        if after_lease is None:
            assert lease_key not in note
            assert "financing_lease_repayments_cash_effect" not in note
        else:
            assert note["financing_lease_repayments_cash_effect"] == lease
            assert note[lease_key] == after_lease
        assert after_key in view["cash_flow_warning"]["affected_amounts"]
        assert (lease_key in view["cash_flow_warning"]["affected_amounts"]) is (
            after_lease is not None
        )


@pytest.mark.parametrize(
    "change",
    [
        "unknown_source",
        "different_source",
        "missing_ppe",
        "known_ppe",
        "aggregate",
        "missing_aggregate",
        "negative_intangible",
        "bool_intangible",
        "missing_ocf",
        "usd",
    ],
)
def test_intangible_partial_requires_explicit_unavailable_combined_amount(change):
    from baibai_engine.investment_judgment.workflow.generated_inputs import reported_cash_notes

    amounts = {
        "operating_cash_flow": 12,
        "capex_ppe_reported": None,
        "capex_intangible_reported": 4,
        "capex": None,
        "free_cash_flow": None,
    }
    flows = {
        "source_doc_id": "fixture",
        "amount_unit": "JPY",
        "period_kind": "annual",
        "consolidation_basis": "non_consolidated",
        "amounts": amounts,
    }
    values = {"edinet_source_doc_id": "fixture", "edinet_reported_flows": flows}
    if change == "unknown_source":
        values.pop("edinet_source_doc_id")
    elif change == "different_source":
        values["edinet_source_doc_id"] = "other"
    elif change == "missing_ppe":
        amounts.pop("capex_ppe_reported")
    elif change == "known_ppe":
        amounts["capex_ppe_reported"] = 0
    elif change == "aggregate":
        amounts.update(capex=4, free_cash_flow=8)
    elif change == "missing_aggregate":
        amounts.pop("capex")
    elif change == "negative_intangible":
        amounts["capex_intangible_reported"] = -1
    elif change == "bool_intangible":
        amounts["capex_intangible_reported"] = True
    elif change == "missing_ocf":
        amounts["operating_cash_flow"] = None
    elif change == "usd":
        flows["amount_unit"] = "USD"
    assert "reported_cash_after_intangible" not in reported_cash_notes(values)


def _read_named_cash_views(tmp_path, capsys, financial, *, sector="石油・石炭製品"):
    runs = tmp_path / "runs"
    gen = generation().model_copy(
        update={
            "models": (
                GeneratedModel(
                    model_id="company_financials",
                    subject="1234",
                    calculation_revision="synthetic-financial-v1",
                    payload=financial,
                ),
                GeneratedModel(
                    model_id="market_context",
                    subject="1234",
                    calculation_revision="synthetic-market-v1",
                    payload={
                        "master": {
                            "sector_33": sector,
                            "snapshot_date": "2026-10-23",
                        }
                    },
                ),
            ),
        }
    )
    publish_generation(gen, path=runs)
    selection_id, selection = indexed_fixture_selection(gen, ("1234",))
    ScreeningSelectionStore(runs).publish(selection_id, selection)
    before = runs.read_bytes()
    now = datetime.now(UTC) + timedelta(seconds=1)
    args = [
        "selection-context",
        "--scope",
        "discover_new",
        "--request",
        "同じ選抜から個社の資金回収を調べる",
        "--screening-selection-id",
        selection_id,
        "--runs-path",
        str(runs),
        "--db",
        str(tmp_path / "absent"),
    ]

    assert main(args, now=now) == 0
    overview = json.loads(capsys.readouterr().out)
    assert "model_inputs" not in overview
    assert main([*args, "--compare-ticker", "1234"], now=now) == 0
    detail = json.loads(capsys.readouterr().out)
    assert detail["screening_selection_id"] == selection_id
    assert detail["discovery"]["view"] == "explicit_evidence"
    evidence = detail["model_inputs"]["securities"]["1234"]
    assert evidence["models"]["company_financials"] == financial
    evidence_args = [
        "evidence",
        "--runs-path",
        str(runs),
        "--market",
        "JP",
        "--generation-id",
        gen.generation_id,
        "--subject",
        "1234",
    ]
    packets = []
    for model_args in ([], ["--model", "company_financials"]):
        assert opportunity_main([*evidence_args, *model_args]) == 0
        packets.append(json.loads(capsys.readouterr().out))
    assert runs.read_bytes() == before
    return evidence, packets


@pytest.mark.parametrize(
    (
        "doc_id",
        "period",
        "ocf",
        "capex",
        "observed",
        "variation",
        "expected",
        "lease",
        "after_lease",
    ),
    [
        # 2436: EDINET S100YWEZ p.14, latest H1, combined acquisition costs only.
        (
            "S100YWEZ",
            "interim",
            808_371_000,
            69_670_000,
            738_701_000,
            None,
            738_701_000,
            None,
            None,
        ),
        # 4231: same exact original annual cash figures used in the EDINET TSV regression.
        (
            "S100YK4M",
            "annual",
            2_416_413_000,
            3_577_928_000,
            -1_161_515_000,
            None,
            -1_161_515_000,
            None,
            None,
        ),
        # 3374: the H1 cash statement S100ZFSO p.15, displayed thousands converted to JPY.
        (
            "S100ZFSO",
            "interim",
            3_329_622_000,
            131_650_000,
            3_197_972_000,
            None,
            3_197_972_000,
            -27_350_000,
            3_170_622_000,
        ),
        ("fixture", "annual", 12, 4, 8, None, 8, 0, 8),
        ("fixture", "interim", 12, 0, 12, "absent_lease", 12, None, None),
        ("fixture", "interim", 12, 12, 0, None, 0, 1, None),
        ("fixture", "interim", 12, None, None, None, None, -1, None),
        ("fixture", "interim", 12, -1, 13, None, None, -1, None),
        ("fixture", "interim", 12, True, 11, None, None, -1, None),
        ("fixture", "interim", 12, 4, 9, None, None, -1, None),
        ("fixture", "interim", 12, 4, 8, "missing_components", None, -1, None),
        ("fixture", "interim", 12, 4, 8, "intangible_only", 8, -1, 7),
        ("fixture", "interim", 12, 4, 8, "different_source", None, -1, None),
        ("fixture", "interim", 12, 4, 8, "unverified_source", None, -1, None),
        ("fixture", "interim", 12, 4, 8, "usd", None, -1, None),
        ("fixture", "year_to_date", 12, 4, 8, None, None, -1, None),
    ],
)
def test_named_cash_views_retain_combined_acquisition_without_inventing_ppe(
    tmp_path, capsys, doc_id, period, ocf, capex, observed, variation, expected, lease, after_lease
):
    amounts = {
        "operating_cash_flow": ocf,
        "capex": capex,
        "free_cash_flow": observed,
        "capex_ppe_reported": None,
        "capex_intangible_reported": None,
        "financing_lease_repayments_cash_effect": lease,
    }
    if variation == "missing_components":
        amounts.pop("capex_ppe_reported")
    if variation == "intangible_only":
        amounts["capex_intangible_reported"] = 1
    if variation == "absent_lease":
        amounts.pop("financing_lease_repayments_cash_effect")
    financial = {
        "financial": {
            "fcf_yield": None,
            "edinet_capex_source": None
            if variation == "unverified_source"
            else "purchase_of_fixed_assets",
            "edinet_source_doc_id": "other" if variation == "different_source" else doc_id,
            "edinet_reported_flows": {
                "source_doc_id": doc_id,
                "amount_unit": "USD" if variation == "usd" else "JPY",
                "period_kind": period,
                "consolidation_basis": "consolidated",
                "amounts": amounts,
            },
        }
    }
    evidence, packets = _read_named_cash_views(tmp_path, capsys, financial)
    after_lease_key = "operating_cash_flow_after_ppe_intangible_and_lease_repayments"
    for view in [evidence, *packets]:
        assert "reported_cash_after_ppe" not in view
        note = view.get("reported_cash_after_capex")
        if expected is None:
            assert note is None
            continue
        assert note is not None
        assert note["source_doc_id"] == doc_id
        assert note["period_kind"] == period
        assert note["consolidation_basis"] == "consolidated"
        assert note["amount_unit"] == "JPY"
        assert note["operating_cash_flow"] == ocf
        assert note["capex_ppe_and_intangible_reported"] == capex
        assert note["operating_cash_flow_after_ppe_and_intangible"] == expected
        assert "capex_ppe_reported" not in note
        assert "capex_intangible_reported" not in note
        lease_key = "financing_lease_repayments_cash_effect"
        if after_lease is None:
            assert after_lease_key not in note
            assert lease_key not in note
        else:
            assert note[lease_key] == lease
            assert note[after_lease_key] == after_lease
            assert "借入金・社債の元本" in note["interpretation"]
        assert "FCF" in note["interpretation"]
        assert note["interpretation"].startswith("中間期の報告額（直近12か月ではない）。") == (
            period == "interim"
        )
    for packet in packets:
        if warning := packet.get("cash_flow_warning"):
            affected = ["operating_cash_flow_after_ppe_and_intangible"]
            if after_lease is not None:
                affected.append(after_lease_key)
            assert warning["affected_amounts"] == affected


@pytest.mark.parametrize(
    ("total_rows", "intangible_paid", "adopted", "expected_note", "source_variation"),
    [
        ((), True, 1831, "components", None),
        (("-1831",), True, 1831, "components", None),
        (("-16000",), True, 16000, "total", None),
        (("-1831", "-16000"), True, None, "partial", None),
        (("",), True, None, "partial", None),
        (("－",), True, None, "partial", None),
        (("1",), True, None, "partial", None),
        (("-",), True, 0, "total", None),
        (("-16000",), False, 16000, "total", None),
        (("-1831",), True, 1831, "partial", "other_source"),
        (("-1831",), True, 1831, "partial", "lost_source"),
        (("-1831",), True, 1831, "partial", "conflicting_fcf"),
    ],
)
def test_named_cash_notes_do_not_rebuild_rejected_total_from_components(
    tmp_path, capsys, total_rows, intangible_paid, adopted, expected_note, source_variation
):
    # Synthetic amounts model the independently reported aggregate and components.
    # The real extraction and saved L2 payload are the only source for the L3 note.
    context = "CurrentYearDuration"
    concept = "jppfs_cor:PurchaseOfPropertyPlantAndEquipmentAndIntangibleAssetsInvCF"
    rows = [
        ("jppfs_cor:NetCashProvidedByUsedInOperatingActivities", context, "15630"),
        ("jppfs_cor:PurchaseOfPropertyPlantAndEquipmentInvCF", context, "-1679"),
        ("jppfs_cor:RepaymentsOfLeaseObligationsFinCF", context, "-30"),
        ("jppfs_cor:DecreaseIncreaseInNotesAndAccountsReceivableTradeOpeCF", context, "100"),
        ("jppfs_cor:DecreaseIncreaseInInventoriesOpeCF", context, "-20"),
        ("jppfs_cor:IncreaseDecreaseInNotesAndAccountsPayableTradeOpeCF", context, "5"),
        *((concept, context, value) for value in total_rows),
    ]
    if intangible_paid:
        rows.append(("jppfs_cor:PurchaseOfIntangibleAssetsInvCF", context, "-152"))
    edinet = parse_csv_zip_metric_record(
        ticker="1234",
        doc_id="S100TEST",
        doc_type_code="120",
        content=_edinet_csv_zip(rows),
        submit_datetime="2026-06-26 15:30",
        period_start=date(2025, 4, 1),
        period_end=date(2026, 3, 31),
    )
    assert edinet.capex_ttm == adopted
    assert edinet.fcf_ttm == (15630 - adopted if adopted is not None else None)
    assert edinet.capex_ppe_reported == 1679
    assert edinet.capex_intangible_reported == (152 if intangible_paid else None)
    snapshot = build_financial_snapshot(
        None, (), edinet, DEFAULT_TTM_RULES, adjustment_events=(), asof_date=date(2026, 12, 31)
    )
    values = json.loads(json.dumps(financial_observation_payload(snapshot, edinet), default=str))
    if source_variation == "other_source":
        values["edinet_source_doc_id"] = "S100OTHER"
    elif source_variation == "lost_source":
        values["edinet_capex_source"] = None
    elif source_variation == "conflicting_fcf":
        values["edinet_reported_flows"]["amounts"]["free_cash_flow"] = 1
    evidence, packets = _read_named_cash_views(tmp_path, capsys, {"financial": values})
    after_key = "operating_cash_flow_after_ppe_and_intangible"
    lease_key = "operating_cash_flow_after_ppe_intangible_and_lease_repayments"
    wc_key = after_key + "_excluding_receivables_inventory_payables_effect"
    for view in [evidence, *packets]:
        if expected_note == "total":
            assert "reported_cash_after_ppe" not in view
            note = view["reported_cash_after_capex"]
            assert note["capex_ppe_and_intangible_reported"] == adopted
            assert "capex_ppe_reported" not in note
            assert "capex_intangible_reported" not in note
        else:
            assert "reported_cash_after_capex" not in view
            note = view["reported_cash_after_ppe"]
            assert note["operating_cash_flow_after_ppe"] == 13951
            assert note["capex_ppe_reported"] == 1679
            assert note["capex_intangible_reported"] == 152
        if expected_note == "partial":
            assert all(key not in note for key in (after_key, lease_key, wc_key))
        else:
            assert note[after_key] == 15630 - adopted
            assert note[lease_key] == 15600 - adopted
            assert note[wc_key] == 15545 - adopted
        if warning := view.get("cash_flow_warning"):
            for key in (after_key, lease_key, wc_key):
                assert (key in warning["affected_amounts"]) is (expected_note != "partial")


@pytest.mark.parametrize(
    ("doc_id", "ocf", "ppe", "intangible", "effects", "expected"),
    [
        # Adopted 12/25 production: 4577 working capital release / 7792 drain /
        # 5587 issuer-specific unavailable standard receivables and payables.
        (
            "S100YYNI",
            9_377_000_000,
            3_818_000_000,
            1_368_000_000,
            (1_334_000_000, 2_021_000_000, -874_000_000),
            (2_481_000_000, 1_710_000_000),
        ),
        (
            "S100ZOLA",
            1_192_063_000,
            461_914_000,
            10_259_000,
            (-144_053_000, -388_562_000, -95_637_000),
            (-628_252_000, 1_348_142_000),
        ),
        ("S100ZNOW", 505_582_000, 50_888_000, 223_941_000, (None, 34_291_000, None), None),
        ("zero", 100, 40, 10, (0, 0, 0), (0, 50)),
        ("invalid", 100, 40, 10, (False, 2, -5), None),
        ("invalid_string", 100, 40, 10, ("1", 2, -5), None),
    ],
)
def test_named_cash_views_report_symmetric_three_line_timing_sensitivity(
    tmp_path, capsys, doc_id, ocf, ppe, intangible, effects, expected
):
    financial = {
        "financial": {
            "edinet_source_doc_id": doc_id,
            "edinet_capex_source": "purchase_of_fixed_assets",
            "edinet_reported_flows": {
                "source_doc_id": doc_id,
                "amount_unit": "JPY",
                "period_kind": "annual",
                "consolidation_basis": "non_consolidated"
                if doc_id == "S100ZOLA"
                else "consolidated",
                "amounts": {
                    "operating_cash_flow": ocf,
                    "capex_ppe_reported": ppe,
                    "capex_intangible_reported": intangible,
                    "capex": ppe + intangible,
                    "free_cash_flow": ocf - ppe - intangible,
                    "ocf_receivables_cash_effect": effects[0],
                    "ocf_inventories_cash_effect": effects[1],
                    "ocf_payables_cash_effect": effects[2],
                },
            },
        }
    }
    evidence, packets = _read_named_cash_views(tmp_path, capsys, financial)
    effect_key = "reported_receivables_inventory_payables_cash_effect"
    subtotal_key = "operating_cash_flow_after_ppe_and_intangible_excluding_receivables_inventory_payables_effect"
    for view in [evidence, *packets]:
        note = view["reported_cash_after_ppe"]
        if expected is None:
            assert effect_key not in note
            assert subtotal_key not in note
        else:
            assert note[effect_key] == expected[0]
            assert note[subtotal_key] == expected[1]
            assert note["operating_cash_flow_after_ppe_and_intangible"] == ocf - ppe - intangible
            assert "契約資産との合算開示を含む" in note["interpretation"]
            assert "継続的な現金創出額の推定ではない" in note["interpretation"]
        assert (
            "operating_cash_flow_after_ppe_excluding_receivables_inventory_payables_effect"
            not in note
        )


@pytest.mark.parametrize(
    ("doc_id", "ocf", "ppe", "effects", "lease", "expected"),
    [
        # Fixed 12/27 issuer-model observations, not annualized or full FCF.
        # 9767: S100ZGQS; 7079: S100ZHAS; 550A: S100ZF0H; 7217: S100ZGM2.
        (
            "S100ZGQS",
            344_481_000,
            128_256_000,
            (287_274_000, -9_729_000, -190_507_000),
            -12_353_000,
            (87_038_000, 129_187_000),
        ),
        (
            "S100ZHAS",
            673_754_000,
            1_074_000,
            (202_210_000, -4_093_000, -11_868_000),
            -12_399_000,
            (186_249_000, 486_431_000),
        ),
        (
            "S100ZF0H",
            201_124_000,
            4_539_000,
            (152_692_000, -1_805_000, -6_022_000),
            None,
            (144_865_000, 51_720_000),
        ),
        (
            "S100ZGM2",
            629_454_000,
            227_677_000,
            (-36_320_000, -91_324_000, 138_543_000),
            None,
            (10_899_000, 390_878_000),
        ),
        ("zero", 100, 40, (0, 0, 0), 0, (0, 60)),
        ("negative_effects", 10, 40, (-10, -20, 5), -5, (-25, -5)),
        ("missing_receivables", 100, 40, (None, 0, -5), -5, None),
        ("missing_inventory", 100, 40, (10, None, -5), None, None),
        ("missing_payables", 100, 40, (10, 0, None), None, None),
        ("invalid", 100, 40, (False, 2, -5), None, None),
        ("invalid_string", 100, 40, ("1", 2, -5), None, None),
    ],
)
def test_ppe_only_cash_views_show_partial_three_line_timing_sensitivity(
    tmp_path, capsys, doc_id, ocf, ppe, effects, lease, expected
):
    amounts = {
        "operating_cash_flow": ocf,
        "capex_ppe_reported": ppe,
        "capex_intangible_reported": None,
        "capex": None,
        "free_cash_flow": None,
        "ocf_receivables_cash_effect": effects[0],
        "ocf_inventories_cash_effect": effects[1],
        "ocf_payables_cash_effect": effects[2],
        "financing_lease_repayments_cash_effect": lease,
    }
    financial = {
        "financial": {
            "edinet_reported_flows": {
                "source_doc_id": doc_id,
                "amount_unit": "JPY",
                "period_kind": "interim",
                "consolidation_basis": (
                    "non_consolidated" if doc_id in ("S100ZHAS", "S100ZF0H") else "consolidated"
                ),
                "amounts": amounts,
            },
        }
    }
    evidence, packets = _read_named_cash_views(tmp_path, capsys, financial)
    effect_key = "reported_receivables_inventory_payables_cash_effect"
    subtotal_key = "operating_cash_flow_after_ppe_excluding_receivables_inventory_payables_effect"
    for view in [evidence, *packets]:
        note = view["reported_cash_after_ppe"]
        assert note["source_doc_id"] == doc_id
        assert note["operating_cash_flow_after_ppe"] == ocf - ppe
        assert "capex_intangible_reported" not in note
        assert "operating_cash_flow_after_ppe_and_intangible" not in note
        assert (
            "operating_cash_flow_after_ppe_and_intangible_excluding_receivables_inventory_payables_effect"
            not in note
        )
        if lease is None:
            assert "operating_cash_flow_after_ppe_and_lease_repayments" not in note
        else:
            assert note["operating_cash_flow_after_ppe_and_lease_repayments"] == ocf - ppe + lease
        if expected is None:
            assert effect_key not in note
            assert subtotal_key not in note
        else:
            assert note[effect_key] == expected[0]
            assert note[subtotal_key] == expected[1]
            assert "無形固定資産の取得額は不明で未控除" in note["interpretation"]
            assert "継続的な現金創出額の推定ではない" in note["interpretation"]


@pytest.mark.parametrize(
    ("doc_id", "ocf", "ppe", "intangible", "inventory", "effects", "expected"),
    [
        # Fixed 12/30 JP production model: 3431, 1951, 1814. The source is
        # the reported interim period, not a reconstructed annual amount.
        (
            "S100ZFN5",
            3_444_000_000,
            2_773_000_000,
            None,
            None,
            (6_804_000_000, -715_000_000, -763_000_000),
            (5_326_000_000, -4_655_000_000),
        ),
        (
            "S100ZCIM",
            50_857_000_000,
            3_225_000_000,
            1_491_000_000,
            None,
            (93_978_000_000, -20_189_000_000, -2_694_000_000),
            (71_095_000_000, -24_954_000_000),
        ),
        (
            "S100ZB80",
            -9_208_000_000,
            42_000_000,
            60_000_000,
            None,
            (-7_381_000_000, -3_331_000_000, -1_309_000_000),
            (-12_021_000_000, 2_711_000_000),
        ),
        ("explicit_zero", 100, 40, 10, None, (0, 0, 0), (0, 50)),
        ("missing_inventory_key", 100, 40, 10, "absent", (10, -5, 20), None),
        ("known_inventory", 100, 40, 10, 0, (10, -5, 20), None),
        ("missing_advance", 100, 40, None, None, (10, -5, None), None),
        ("invalid_advance", 100, 40, 10, None, (10, -5, False), None),
    ],
)
def test_named_cash_views_construction_timing_without_inventory(
    tmp_path, capsys, doc_id, ocf, ppe, intangible, inventory, effects, expected
):
    capex = ppe + intangible if intangible is not None else None
    amounts = {
        "operating_cash_flow": ocf,
        "capex_ppe_reported": ppe,
        "capex_intangible_reported": intangible,
        "capex": capex,
        "free_cash_flow": ocf - capex if capex is not None else None,
        "ocf_receivables_cash_effect": effects[0],
        "ocf_payables_cash_effect": effects[1],
        "ocf_construction_advances_cash_effect": effects[2],
    }
    if inventory != "absent":
        amounts["ocf_inventories_cash_effect"] = inventory
    financial = {
        "financial": {
            "edinet_source_doc_id": doc_id,
            "edinet_capex_source": "purchase_of_fixed_assets" if capex is not None else None,
            "edinet_reported_flows": {
                "source_doc_id": doc_id,
                "amount_unit": "JPY",
                "period_kind": "interim",
                "consolidation_basis": "consolidated",
                "amounts": amounts,
            },
        }
    }
    # No business-type inference: the existing unknown-business warning must
    # include the newly exposed same-source timing subtotal too.
    evidence, packets = _read_named_cash_views(tmp_path, capsys, financial, sector=None)
    effect_key = "reported_receivables_payables_construction_advances_cash_effect"
    suffix = "_excluding_receivables_payables_construction_advances_effect"
    base_key = "operating_cash_flow_after_ppe"
    subtotal_key = base_key + ("_and_intangible" if capex is not None else "") + suffix
    for view in [evidence, *packets]:
        note = view["reported_cash_after_ppe"]
        assert note["source_doc_id"] == doc_id
        assert note[base_key] == ocf - ppe
        assert ("operating_cash_flow_after_ppe_and_intangible" in note) is (capex is not None)
        assert (subtotal_key in view["cash_flow_warning"]["affected_amounts"]) is (
            expected is not None
        )
        assert ("reported_receivables_inventory_payables_cash_effect" in note) is (inventory == 0)
        if expected is None:
            assert effect_key not in note
            assert subtotal_key not in note
            assert "未成工事受入金" not in note["interpretation"]
        else:
            assert note[effect_key] == expected[0]
            assert note[subtotal_key] == expected[1]
            assert "棚卸資産の増減額は未確認" in note["interpretation"]
            assert "未成工事支出金等" in note["interpretation"]
            assert "継続的な現金創出額の推定ではない" in note["interpretation"]
            if capex is None:
                assert "無形固定資産の取得額は不明で未控除" in note["interpretation"]


@pytest.mark.parametrize(
    ("sector", "reason"), [("銀行業", "bank_funding_flows"), (None, "business_model_unverified")]
)
@pytest.mark.parametrize("missing_receivables", [False, True])
@pytest.mark.parametrize("intangible", [None, 10])
def test_named_cash_views_three_line_timing_is_marked_for_funding_business(
    tmp_path, capsys, sector, reason, missing_receivables, intangible
):
    financial = {
        "financial": {
            "edinet_source_doc_id": "reported",
            "edinet_capex_source": "purchase_of_fixed_assets" if intangible is not None else None,
            "edinet_reported_flows": {
                "source_doc_id": "reported",
                "amount_unit": "JPY",
                "period_kind": "annual",
                "consolidation_basis": "consolidated",
                "amounts": {
                    "operating_cash_flow": 100,
                    "capex_ppe_reported": 40,
                    "capex_intangible_reported": intangible,
                    "capex": 40 + intangible if intangible is not None else None,
                    "free_cash_flow": 60 - intangible if intangible is not None else None,
                    "ocf_receivables_cash_effect": None if missing_receivables else 10,
                    "ocf_inventories_cash_effect": 0,
                    "ocf_payables_cash_effect": -5,
                },
            },
        }
    }
    evidence, packets = _read_named_cash_views(tmp_path, capsys, financial, sector=sector)
    key = (
        "operating_cash_flow_after_ppe_excluding_receivables_inventory_payables_effect"
        if intangible is None
        else "operating_cash_flow_after_ppe_and_intangible_excluding_receivables_inventory_payables_effect"
    )
    for view in [evidence, *packets]:
        warning = view["cash_flow_warning"]
        assert warning["reason"] == reason
        assert (key in warning["affected_amounts"]) is not missing_receivables
        assert (key in view["reported_cash_after_ppe"]) is not missing_receivables


def test_named_cash_views_three_line_timing_for_reported_combined_capex(tmp_path, capsys):
    financial = {
        "financial": {
            "edinet_source_doc_id": "combined",
            "edinet_capex_source": "purchase_of_fixed_assets",
            "edinet_reported_flows": {
                "source_doc_id": "combined",
                "amount_unit": "JPY",
                "period_kind": "interim",
                "consolidation_basis": "consolidated",
                "amounts": {
                    "operating_cash_flow": 100,
                    "capex": 50,
                    "free_cash_flow": 50,
                    "capex_ppe_reported": None,
                    "capex_intangible_reported": None,
                    "ocf_receivables_cash_effect": -10,
                    "ocf_inventories_cash_effect": 20,
                    "ocf_payables_cash_effect": 5,
                    "financing_lease_repayments_cash_effect": -7,
                },
            },
        }
    }
    evidence, packets = _read_named_cash_views(tmp_path, capsys, financial)
    for view in [evidence, *packets]:
        note = view["reported_cash_after_capex"]
        assert note["reported_receivables_inventory_payables_cash_effect"] == 15
        assert (
            note[
                "operating_cash_flow_after_ppe_and_intangible_excluding_receivables_inventory_payables_effect"
            ]
            == 35
        )
        assert note["operating_cash_flow_after_ppe_intangible_and_lease_repayments"] == 43
        assert note["interpretation"].startswith("中間期の報告額（直近12か月ではない）。")


@pytest.mark.parametrize(
    ("doc", "ocf", "ppe", "intangible", "capex", "submitted", "fiscal", "reason"),
    [
        # 2160: prior H1 CFO and investments, not the same basis as current 3Q assets.
        (
            "S100YX24",
            -1_606_000_000,
            156_000_000,
            2_358_000_000,
            2_514_000_000,
            "2026-08-14 16:01",
            ("2026-01-01", "2026-12-31"),
            "entity_scale_mismatch",
        ),
        # 6731: prior H1 PPE-only reported difference, current FY assets much smaller.
        (
            "S100Y3UM",
            -817_930_000,
            81_036_000,
            None,
            None,
            "2026-05-15 16:00",
            ("2025-10-01", "2026-09-30"),
            "entity_scale_mismatch",
        ),
        # 7466 and 2436 positive fixed-source controls (separate/combined equipment).
        (
            "S100ZDLR",
            2_026_000_000,
            226_000_000,
            166_000_000,
            392_000_000,
            "2026-11-10 16:45",
            ("2026-04-01", "2027-03-31"),
            None,
        ),
        (
            "S100YWEZ",
            808_371_000,
            None,
            None,
            69_670_000,
            "2026-08-13 16:09",
            ("2026-01-01", "2026-12-31"),
            None,
        ),
    ],
)
def test_named_cash_views_bind_filing_context_without_discarding_old_filing_amounts(
    tmp_path, capsys, doc, ocf, ppe, intangible, capex, submitted, fiscal, reason
):
    financial = {
        "financial": {
            "edinet_source_doc_id": doc,
            "edinet_failure_reasons": reason,
            "edinet_capex_source": "purchase_of_fixed_assets" if capex is not None else None,
            "edinet_reported_balances": {
                "source_doc_id": doc,
                "source_submit_datetime": submitted,
            },
            "edinet_reported_flows": {
                "source_doc_id": doc,
                "amount_unit": "JPY",
                "period_kind": "interim",
                "consolidation_basis": "consolidated",
                "filing_fiscal_period": {"start": fiscal[0], "end": fiscal[1]},
                "amounts": {
                    "operating_cash_flow": ocf,
                    "capex_ppe_reported": ppe,
                    "capex_intangible_reported": intangible,
                    "capex": capex,
                    "free_cash_flow": ocf - capex if capex is not None else None,
                },
            },
        }
    }
    evidence, packets = _read_named_cash_views(tmp_path, capsys, financial)
    key = "reported_cash_after_capex" if ppe is None else "reported_cash_after_ppe"
    for view in [evidence, *packets]:
        note = view[key]
        assert note["source_doc_id"] == doc
        assert note["filing_fiscal_period"] == {"start": fiscal[0], "end": fiscal[1]}
        assert note["source_submit_datetime"] == submitted
        assert "measurement_period" not in note  # It is not the document's fiscal-year metadata.
        assert ("総資産規模の照合不成立で現行財務の倍率に不採用" in note["interpretation"]) == bool(
            reason
        )
        if ppe is not None:
            assert note["operating_cash_flow_after_ppe"] == ocf - ppe
        if capex is not None:
            assert note["operating_cash_flow_after_ppe_and_intangible"] == ocf - capex


def test_named_cash_views_never_borrow_other_filing_clocks_or_rejection(tmp_path, capsys):
    financial = {
        "financial": {
            "edinet_source_doc_id": "other",
            "edinet_failure_reasons": "entity_scale_mismatch",
            "edinet_reported_balances": {
                "source_doc_id": "other",
                "source_submit_datetime": "2026-10-23 15:00",
            },
            "edinet_reported_flows": {
                "source_doc_id": "fixture",
                "period_kind": "annual",
                "consolidation_basis": "non_consolidated",
                "amount_unit": "JPY",
                "amounts": {"operating_cash_flow": 100, "capex_ppe_reported": 40},
            },
        }
    }
    evidence, packets = _read_named_cash_views(tmp_path, capsys, financial)
    for view in [evidence, *packets]:
        note = view["reported_cash_after_ppe"]
        assert note["operating_cash_flow_after_ppe"] == 60
        assert "source_submit_datetime" not in note
        assert "filing_fiscal_period" not in note
        assert "総資産規模の照合不成立" not in note["interpretation"]


@pytest.mark.parametrize(
    ("period", "scope", "ocf", "ppe", "intangible", "capex", "nci", "observed"),
    [
        # 7313: S100YCXB annual, equipment payments independently observed.
        (
            "annual",
            "consolidated",
            22_607_000_000,
            19_246_000_000,
            2_958_000_000,
            22_204_000_000,
            -5_861_000_000,
            True,
        ),
        # 4242: S100ZEN7 interim, consolidated cash after total equipment acquisition
        # turns negative after an actual distribution to noncontrolling owners.
        ("interim", "consolidated", 1_385_000_000, None, None, 678_000_000, -772_000_000, True),
        # 1951: S100ZCIM interim, strictly positive after the actual distribution.
        (
            "interim",
            "consolidated",
            50_857_000_000,
            3_225_000_000,
            1_491_000_000,
            4_716_000_000,
            -152_000_000,
            True,
        ),
        # 9543: S100YUT7 interim, only combined acquisition payments observed.
        ("interim", "consolidated", 5_891_000_000, None, None, 5_631_000_000, -535_000_000, True),
        ("interim", "consolidated", 20, 4, None, None, 0, True),
        ("interim", "consolidated", 20, 4, None, None, -5, True),
        ("annual", "consolidated", 20, 4, 3, 7, None, False),
        ("annual", "consolidated", 20, 4, 3, 7, 1, False),
        ("annual", "consolidated", 20, 4, 3, 7, False, False),
        ("annual", "non_consolidated", 20, 4, 3, 7, -5, False),
    ],
)
def test_named_cash_views_retain_reported_nci_dividend_and_separate_subtotal(
    tmp_path, capsys, period, scope, ocf, ppe, intangible, capex, nci, observed
):
    financial = {
        "financial": {
            "edinet_source_doc_id": "same-report",
            "edinet_capex_source": "purchase_of_fixed_assets" if capex is not None else None,
            "edinet_reported_flows": {
                "source_doc_id": "same-report",
                "amount_unit": "JPY",
                "period_kind": period,
                "consolidation_basis": scope,
                "amounts": {
                    "operating_cash_flow": ocf,
                    "capex_ppe_reported": ppe,
                    "capex_intangible_reported": intangible,
                    "capex": capex,
                    "free_cash_flow": ocf - capex if capex is not None else None,
                    "financing_noncontrolling_dividends_cash_effect": nci,
                    "financing_lease_repayments_cash_effect": -1,
                },
            },
        },
    }
    evidence, packets = _read_named_cash_views(tmp_path, capsys, financial)
    field = "financing_noncontrolling_dividends_cash_effect"
    key = "reported_cash_after_capex" if ppe is None else "reported_cash_after_ppe"
    for view in [evidence, *packets]:
        note = view[key]
        assert (field in note) is observed
        assert ("非支配株主への配当実支払" in note["interpretation"]) is observed
        if observed:
            assert note[field] == nci
        assert note["source_doc_id"] == "same-report"
        assert note["period_kind"] == period
        assert note["consolidation_basis"] == scope
        if ppe is not None:
            assert note["operating_cash_flow_after_ppe"] == ocf - ppe
        if capex is not None:
            assert note["operating_cash_flow_after_ppe_and_intangible"] == ocf - capex
            assert (
                note["operating_cash_flow_after_ppe_intangible_and_lease_repayments"]
                == ocf - capex - 1
            )
        subtotal = "operating_cash_flow_after_ppe_intangible_and_nci_dividends"
        eligible = observed and nci < 0 and capex is not None
        assert (subtotal in note) is eligible
        if eligible:
            assert note[subtotal] == ocf - capex + nci  # separate from lease; never subtract twice
            assert "親会社普通株主への帰属額や将来の支払額ではない" in note["interpretation"]
            if "cash_flow_warning" in view:
                assert subtotal in view["cash_flow_warning"]["affected_amounts"]
