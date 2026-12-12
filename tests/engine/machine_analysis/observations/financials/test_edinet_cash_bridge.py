"""固定EDINET→日次の参照→単銘柄調査。数値は原本を模倣した小さな対照。"""

import json
from datetime import UTC, datetime

import pytest
from tests.helpers.edinet_csv_zip import csv_archive
from tests.helpers.edinet_metrics import _edinet_document
from tests.helpers.edinet_native import native_edinet_store
from tests.helpers.model_generation import generation, publish_generation

from baibai_engine.cli.app import main
from baibai_engine.data_collection.providers.edinet.archive_native import NativeArchive
from baibai_engine.data_collection.providers.edinet.document_events import (
    canonicalize_document_events,
)
from baibai_engine.data_collection.providers.edinet.models import EdinetResponse
from baibai_engine.machine_analysis.generation.edinet_inputs import retain_edinet_input
from baibai_engine.machine_analysis.generation.financial_models import (
    generate_financial_and_price_models,
)
from baibai_engine.machine_analysis.models.company_financials.metrics.models import TTMRules
from baibai_engine.machine_analysis.models.company_growth.models import InputRelease
from baibai_engine.machine_analysis.observations.disclosures.edinet_document_store import (
    ObservedFilingHistory,
)
from baibai_engine.machine_analysis.observations.financials.edinet_cash_bridge import (
    read_cash_bridge,
    select_cash_bridge_sources,
)
from baibai_engine.machine_analysis.observations.financials.edinet_models import EdinetMetricRecord

AT = datetime(2026, 12, 10, tzinfo=UTC)
FY = "S100FI01"
H = "S100FI02"
KEYS = (
    "NetCashProvidedByUsedInOperatingActivitiesIFRS",
    "PurchaseOfPropertyPlantAndEquipmentInvCFIFRS",
    "PurchaseOfIntangibleAssetsInvCFIFRS",
)


def body(annual, *, deis=None, prior=("50", "-7", "-3"), prior_intangible_unit="JPY"):
    ids = {
        "SecurityCode": "12340",
        "EDINETCode": "E1234",
        "AccountingStandards": "IFRS",
        "WhetherConsolidatedFinancialStatementsArePrepared": "false",
    }
    ids.update(
        {"CurrentFiscalYearStartDate": "2025-05-01", "CurrentFiscalYearEndDate": "2026-04-30"}
        if annual
        else {
            "CurrentFiscalYearStartDate": "2026-05-01",
            "CurrentPeriodEndDate": "2026-10-31",
            "PreviousFiscalYearStartDate": "2025-05-01",
            "ComparativePeriodEndDate": "2025-10-31",
        }
    )
    ids.update(deis or {})
    rows = [("jpdei_cor:" + k + "DEI", "FilingDateInstant", "－", v) for k, v in ids.items()]
    periods = (
        {"CurrentYearDuration": ("120", "-15", "-5")}
        if annual
        else {"InterimDuration": ("70", "-12", "-3"), "Prior1InterimDuration": prior}
    )
    for ctx, values in periods.items():
        ctx += "_NonConsolidatedMember"
        rows.extend(
            (
                "jpigp_cor:" + tag,
                ctx,
                prior_intangible_unit if ctx.startswith("Prior1") and tag == KEYS[2] else "JPY",
                value,
            )
            for tag, value in zip(KEYS, values, strict=True)
        )
        rows.append(("jppfs_cor:NetCashProvidedByUsedInOperatingActivities", ctx, "JPY", "9999"))
    return csv_archive(
        "要素ID\tコンテキストID\tユニットID\t値\n" + "\n".join("\t".join(r) for r in rows)
    )


def saved(tmp_path, monkeypatch, **case):
    store, lists, native = native_edinet_store(tmp_path, monkeypatch)
    fixed = native.publish(
        NativeArchive.from_response(doc, 5, EdinetResponse(AT, raw))
        for doc, raw in [(FY, body(True)), (H, body(False, **case))]
    )
    annual = {
        **_edinet_document(ticker="12340", doc_id=FY),
        "docInfoEditStatus": "0",
        "periodStart": "2025-05-01",
        "periodEnd": "2026-04-30",
        "submitDateTime": "2026-07-01 15:00",
        "edinetCode": "E1234",
    }
    record = EdinetMetricRecord(
        ticker="1234",
        source_doc_id=H,
        document_type="160",
        source_submit_datetime="2026-12-05 15:00",
        consolidation_basis="non_consolidated",
    )

    def select(others=(), cutoff=AT):
        filings, events = canonicalize_document_events([annual, *others], origin_start=None)
        history = ObservedFilingHistory(cutoff.date(), filings, events)
        return select_cash_bridge_sources(history, {"1234": record}, fixed, cutoff)

    return store, lists, fixed, select


def test_distinct_prior_year_edit_preserves_the_cash_bridge(tmp_path, monkeypatch):
    _, _, archives, select = saved(tmp_path, monkeypatch)
    edit = {
        **_edinet_document(ticker="12340", doc_id="S100FI00"),
        "docInfoEditStatus": "1",
        "periodStart": "2024-05-01",
        "periodEnd": "2025-04-30",
        "opeDateTime": "2026-12-08 10:00",
    }
    overlap = {**edit, "periodEnd": "2025-05-01"}
    assert select([overlap]) == {}
    assert select([{**edit, "periodEnd": None}]) == {}
    assert select([{**overlap, "secCode": "56780"}]) == select()
    assert select([{**edit, "docInfoEditStatus": "0", "withdrawalStatus": "1"}]) == {}
    pair = select([edit])["1234"]
    assert pair == select()["1234"]
    result = read_cash_bridge("1234", pair, archives, cutoff=AT)
    assert result is not None
    assert result["arithmetic_fcf"] == 115


def test_generation_and_opportunity_evidence_read_only_two_pinned_originals(
    tmp_path, monkeypatch, capsys
):
    store, lists, archives, select = saved(tmp_path, monkeypatch)
    snapshot = retain_edinet_input(store, lists.freeze(False), archives, selected_at=AT)
    reads = []
    get = store.get_bytes

    def tracked(key):
        if key.endswith(".zip"):
            reads.append(key)
        return get(key)

    monkeypatch.setattr(store, "get_bytes", tracked)
    sources = select()["1234"]
    assert not reads
    release = InputRelease(release_id="test", manifest_sha256="a" * 64)
    rules = TTMRules(
        full_year_min_days=330,
        full_year_max_days=370,
        period_length_tolerance_ratio=0.1,
        period_end_tolerance_days=45,
    )
    kwargs = dict(
        ticker="1234",
        documents=(),
        adjusted_bars=(),
        adjustment_events=(),
        trading_dates=(),
        expected_price_date=None,
        sector=None,
        as_of=AT.date(),
        input_release=release,
        ttm_rules=rules,
    )
    base = generate_financial_and_price_models(**kwargs)
    financial, *other = generate_financial_and_price_models(**kwargs, cash_bridge_sources=sources)
    assert other == list(base[1:])
    assert {
        k: v for k, v in financial.payload["financial"].items() if k != "cash_bridge_sources"
    } == base[0].payload["financial"]
    g = generation()
    g = g.model_copy(
        update={
            "evaluation_time": AT,
            "as_of": AT.date(),
            "inputs": {**g.inputs, "edinet": snapshot},
            "models": (financial,),
        }
    )
    db = tmp_path / "runs.sqlite"
    publish_generation(g, path=db)
    args = [
        "opportunity",
        "evidence",
        "--market",
        "JP",
        "--subject",
        "1234",
        "--runs-path",
        str(db),
        "--generation-id",
        g.generation_id,
        "--model",
        "company_financials",
    ]
    opened = []

    def connect(**_):
        opened.append(True)
        return store

    monkeypatch.setattr("baibai_engine.storage.objects.r2.Boto3R2Store", connect)
    assert main(args) == 0
    before = json.loads(capsys.readouterr().out)
    assert not opened
    assert not reads
    assert main([*args, "--edinet-cash-flow"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["observation"] == before["observation"]
    cf = out["supplemental_edinet_cash_flow"]
    assert (
        cf["operating_cash_flow"],
        cf["ppe_acquisitions"],
        cf["intangible_acquisitions"],
        cf["arithmetic_fcf"],
    ) == (140, 20, 5, 115)
    assert [cf["ttm_start"], cf["ttm_end"]] == ["2025-11-01", "2026-10-31"]
    assert set(cf["sources"]) == {"annual", "interim"}
    assert len(reads) == 2
    # A missing retained object affects only this requested supplement, not other observations.
    store.delete_object(reads[0])
    assert main([*args, "--edinet-cash-flow"]) == 0
    after = json.loads(capsys.readouterr().out)
    assert after["supplemental_edinet_cash_flow"] is None
    assert after["edinet_cash_flow_unavailable"] == "retained_source_read_failed"
    assert after["observation"] == before["observation"]
    assert select(cutoff=datetime(2026, 12, 1, tzinfo=UTC)) == {}
    previous_year = {
        **_edinet_document(ticker="12340", doc_id="S100FI00"),
        "docInfoEditStatus": "0",
        "periodStart": "2024-05-01",
        "periodEnd": "2025-04-30",
        "submitDateTime": "2025-07-01 15:00",
        "edinetCode": "E1234",
    }
    assert select([previous_year])["1234"] == sources
    corrected = {
        **_edinet_document(ticker="12340", doc_id="S100FI03", doc_type="130"),
        "parentDocID": FY,
        "docInfoEditStatus": "0",
        "submitDateTime": "2026-12-07 10:00",
    }
    assert select([corrected, previous_year]) == {}


@pytest.mark.parametrize(
    ("change", "partial"),
    [
        ({"deis": {"ComparativePeriodEndDate": "2025-08-31"}}, False),
        ({"deis": {"WhetherConsolidatedFinancialStatementsArePrepared": "true"}}, False),
        ({"deis": {"EDINETCode": "OTHER"}}, False),
        ({"prior": ("50", "-7", "－")}, True),
        ({"prior": ("50", "-7", "")}, True),
        ({"prior": ("50", "-7", "-"), "prior_intangible_unit": "USD"}, True),
        ({"prior": ("50", "-7", "-"), "prior_intangible_unit": "-"}, True),
        ({"prior": ("50", "-7", "-80")}, True),
    ],
)
def test_unproven_period_entity_scope_or_component_never_becomes_fcf(
    tmp_path, monkeypatch, change, partial
):
    _, _, archives, select = saved(tmp_path, monkeypatch, **change)
    result = read_cash_bridge("1234", select()["1234"], archives, cutoff=AT)
    if partial:
        assert result["intangible_acquisitions"] is None
        assert result["arithmetic_fcf"] is None
        assert result["operating_cash_flow"] == 140
        assert result["ppe_acquisitions"] == 20
    else:
        assert result is None


@pytest.mark.parametrize("reported_zero", ["0", "-"])
def test_cash_bridge_keeps_reported_zero_separate_from_missing(
    tmp_path, monkeypatch, reported_zero
):
    _, _, archives, select = saved(tmp_path, monkeypatch, prior=("50", "-7", reported_zero))
    result = read_cash_bridge("1234", select()["1234"], archives, cutoff=AT)
    assert result["periods"]["comparative_interim"]["amounts"]["intangible_acquisitions"] == 0
    assert result["intangible_acquisitions"] == 8
    assert result["arithmetic_fcf"] == 112
