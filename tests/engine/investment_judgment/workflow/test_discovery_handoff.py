"""候補にない指定銘柄でも、同じ世代の観測から調べられる。"""

import json
from datetime import UTC, datetime, timedelta

import pytest
from tests.helpers.model_generation import generation, indexed_fixture_selection, publish_generation

from baibai_engine.cli.investment_judgment import main
from baibai_engine.cli.opportunity import main as opportunity_main
from baibai_engine.investment_judgment.workflow.selection import ResearchRequest
from baibai_engine.investment_judgment.workflow.selection_query import (
    load_generated_selection_context,
)
from baibai_engine.machine_analysis.generation.contracts import GeneratedModel
from baibai_engine.machine_analysis.screening.selection_store import ScreeningSelectionStore


def test_named_company_read_keeps_negative_profit_distinct_from_unknown_cash(tmp_path):
    runs, app = tmp_path / "runs", tmp_path / "app"
    source = generation().model_copy(
        update={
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
    index_id, published = indexed_fixture_selection(source, ("1234",))
    ScreeningSelectionStore(runs).publish(index_id, published)
    assert published.universe_tickers == ("1234",)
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
    financial = result["model_inputs"]["securities"]["9999"]["company_financials"]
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
        (100, 40, None, -7, 60, None, None),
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
    runs = tmp_path / "runs"
    is_asahi_net_example = operating_cash == 1_416_000_000
    source = {1_416_000_000: "S100ZFIH", 2_026_000_000: "S100ZDLR"}.get(
        operating_cash, "interim-fixture"
    )
    basis = "non_consolidated" if is_asahi_net_example else "consolidated"
    financial = {
        "financial": {
            "fcf_yield": None,
            "edinet_reported_flows": {
                "source_doc_id": source,
                "amount_unit": "JPY",
                "period_kind": "interim",
                "consolidation_basis": basis,
                "amounts": {
                    "operating_cash_flow": operating_cash,
                    "capex_ppe_reported": ppe_paid,
                    "capex_intangible_reported": intangible_paid,
                    "financing_lease_repayments_cash_effect": lease,
                },
            },
        }
    }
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
                            "sector_33": "石油・石炭製品",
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
    assert evidence["company_financials"] == financial
    note = evidence.get("reported_cash_after_ppe")
    after_lease_key = "operating_cash_flow_after_ppe_intangible_and_lease_repayments"
    lease_key = "financing_lease_repayments_cash_effect"
    if after_lease is None:
        assert note is None or (after_lease_key not in note and lease_key not in note)
    else:
        assert note[lease_key] == lease
        assert note[after_lease_key] == after_lease
        assert "借入金・社債の元本" in note["interpretation"]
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
    for model_args in ([], ["--model", "company_financials"]):
        assert opportunity_main([*evidence_args, *model_args]) == 0
        packet = json.loads(capsys.readouterr().out)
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
        if after_both is None:
            assert "capex_intangible_reported" not in note
            assert "operating_cash_flow_after_ppe_and_intangible" not in note
        else:
            assert note["capex_intangible_reported"] == intangible_paid
            assert note["operating_cash_flow_after_ppe_and_intangible"] == after_both
            assert "開示された有形・無形取得控除後の営業CF" in note["interpretation"]
    assert runs.read_bytes() == before
