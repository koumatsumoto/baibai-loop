"""固定EDINET→日次の参照→単銘柄調査。数値は原本を模倣した小さな対照。"""

import json
from csv import DictReader
from datetime import UTC, date, datetime, timedelta
from html import escape
from pathlib import Path

import pytest
from tests.helpers.edinet_csv_zip import csv_archive
from tests.helpers.edinet_metrics import _edinet_document
from tests.helpers.edinet_native import native_edinet_store
from tests.helpers.edinet_research_sources import source_zip
from tests.helpers.model_generation import fixture_plan, generation, publish_generation

from baibai_engine.cli.app import main
from baibai_engine.data_collection.providers.edinet.archive_native import NativeArchive
from baibai_engine.data_collection.providers.edinet.document_events import (
    canonicalize_document_events,
)
from baibai_engine.data_collection.providers.edinet.models import EdinetResponse
from baibai_engine.machine_analysis.generation.contracts import GeneratedModel
from baibai_engine.machine_analysis.generation.edinet_inputs import retain_edinet_input
from baibai_engine.machine_analysis.generation.financial_models import (
    generate_financial_and_price_models,
)
from baibai_engine.machine_analysis.models.company_financials.metrics.models import TTMRules
from baibai_engine.machine_analysis.models.company_growth.models import InputRelease
from baibai_engine.machine_analysis.observations.disclosures.edinet_document_store import (
    ObservedFilingHistory,
)
from baibai_engine.machine_analysis.observations.financials import edinet_cash_bridge as owner
from baibai_engine.machine_analysis.observations.financials.edinet_cash_bridge import (
    CashBridgeSources,
    Filing,
    read_cash_bridge,
    select_cash_bridge_sources,
)
from baibai_engine.machine_analysis.observations.financials.edinet_models import (
    EDINET_POST_PERIOD_ISSUE_ELEMENT,
    EdinetMetricRecord,
)

AT = datetime(2026, 12, 10, tzinfo=UTC)
FY = "S100FI01"
H = "S100FI02"
KEYS = (
    "NetCashProvidedByUsedInOperatingActivitiesIFRS",
    "PurchaseOfPropertyPlantAndEquipmentInvCFIFRS",
    "PurchaseOfIntangibleAssetsInvCFIFRS",
)


def body(
    annual,
    *,
    standard="IFRS",
    basis="non_consolidated",
    deis=None,
    prior=("50", "-7", "-3"),
    prior_intangible_unit="JPY",
    cash_facts=None,
    extra_rows=(),
    item_labels=None,
):
    ids = {
        "SecurityCode": "12340",
        "EDINETCode": "E1234",
        "AccountingStandards": standard,
        "WhetherConsolidatedFinancialStatementsArePrepared": "true"
        if basis == "consolidated"
        else "false",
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
    prefix = "jpigp_cor:" if standard == "IFRS" else "jppfs_cor:"
    keys = KEYS if standard == "IFRS" else tuple(k.removesuffix("IFRS") for k in KEYS)
    for name, values in periods.items():
        ctx = name + ("_NonConsolidatedMember" if basis == "non_consolidated" else "")
        rows.extend(
            (
                prefix + tag,
                ctx,
                prior_intangible_unit if ctx.startswith("Prior1") and tag == keys[2] else "JPY",
                value,
            )
            for tag, value in zip(keys, values, strict=True)
        )
        other = (
            "jppfs_cor:NetCashProvidedByUsedInOperatingActivities"
            if standard == "IFRS"
            else "jpigp_cor:NetCashProvidedByUsedInOperatingActivitiesIFRS"
        )
        rows.append((other, ctx, "JPY", "9999"))
        rows.extend(
            (tag, ctx, unit, value) for tag, unit, value in (cash_facts or {}).get(name, ())
        )
    rows.extend(extra_rows)
    if item_labels is not None:
        return csv_archive(
            "要素ID\t項目名\tコンテキストID\tユニットID\t値\n"
            + "\n".join("\t".join((r[0], item_labels.get(r[0], ""), *r[1:])) for r in rows)
        )
    return csv_archive(
        "要素ID\tコンテキストID\tユニットID\t値\n" + "\n".join("\t".join(r) for r in rows)
    )


def saved(
    tmp_path,
    monkeypatch,
    *,
    standard="IFRS",
    basis="non_consolidated",
    annual_case=None,
    receipt_at=AT,
    annual_receipt_at=None,
    receipt_time_known=True,
    **case,
):
    store, lists, native = native_edinet_store(tmp_path, monkeypatch)
    archives = []
    for doc, raw in (
        (FY, body(True, standard=standard, basis=basis, **(annual_case or {}))),
        (H, body(False, standard=standard, basis=basis, **case)),
    ):
        item = NativeArchive.from_response(
            doc,
            5,
            EdinetResponse(
                annual_receipt_at if doc == FY and annual_receipt_at else receipt_at, raw
            ),
        )
        if not receipt_time_known:
            item = NativeArchive(item.metadata.model_copy(update={"received_at_utc": None}), raw)
        archives.append(item)
    fixed = native.publish(archives)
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
        consolidation_basis=basis,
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
    result = read_cash_bridge("1234", pair, archives, basis="non_consolidated", cutoff=AT)
    assert result is not None
    assert result["arithmetic_fcf"] == 115


def test_conflicting_latest_annual_family_does_not_create_old_cash_bridge(tmp_path, monkeypatch):
    _, _, native = native_edinet_store(tmp_path, monkeypatch)
    older_id = "S100FI00"
    fixed = native.publish(
        [
            NativeArchive.from_response(doc, 5, EdinetResponse(AT, body(annual)))
            for doc, annual in ((older_id, True), (FY, True), (H, False))
        ]
    )
    annual = {
        **_edinet_document(ticker="12340", doc_id=FY),
        "docInfoEditStatus": "0",
        "periodStart": "2025-05-01",
        "periodEnd": "2026-04-30",
        "submitDateTime": "2026-07-01 15:00",
        "edinetCode": "E1234",
    }
    older = {
        **annual,
        "docID": older_id,
        "periodStart": "2024-05-01",
        "periodEnd": "2025-04-30",
        "submitDateTime": "2025-07-01 15:00",
    }
    conflicting = {
        **annual,
        "docID": "S100FI03",
        "docTypeCode": "130",
        "parentDocID": FY,
        "submitDateTime": "2026-07-02 15:00",
        "secCode": "56780",
        "edinetCode": "E5678",
    }
    record = EdinetMetricRecord(
        ticker="1234",
        source_doc_id=H,
        document_type="160",
        source_submit_datetime="2026-12-05 15:00",
        consolidation_basis="non_consolidated",
    )

    def select(*docs):
        history = ObservedFilingHistory(AT.date(), list(docs), ())
        return select_cash_bridge_sources(history, {"1234": record}, fixed, AT)

    # Both archives can genuinely be selected when each is the latest input.
    assert select(older)["1234"].annual.doc_id == older_id
    assert select(older, annual)["1234"].annual.doc_id == FY
    assert select(older, annual, conflicting) == {}


def test_multi_subject_cash_reuses_fixed_metadata_and_preserves_each_issuer(
    tmp_path, monkeypatch, capsys
):
    from baibai_engine.storage.objects.r2 import LakePublishError, R2Error, R2OperationStopped

    # One pair, two annual originals (source-derived amount rows), and a
    # planned but ungenerated issuer. Dates/identity metadata are fixture clocks.
    store, lists, native = native_edinet_store(tmp_path, monkeypatch)
    items = [
        NativeArchive.from_response(
            doc,
            5,
            EdinetResponse(
                AT,
                body(
                    annual,
                    deis=None
                    if annual
                    else {
                        "CurrentFiscalYearEndDate": "2027-04-30",
                        "TypeOfCurrentPeriod": "HY",
                    },
                ),
            ),
        )
        for doc, annual in ((FY, True), (H, False))
    ]
    pair = CashBridgeSources(
        annual=Filing(
            doc_id=FY, sha256=items[0].metadata.sha256, submitted_at=AT - timedelta(days=100)
        ),
        interim=Filing(
            doc_id=H, sha256=items[1].metadata.sha256, submitted_at=AT - timedelta(days=2)
        ),
    )
    models = [
        GeneratedModel(
            model_id="company_financials",
            subject="1234",
            calculation_revision="test",
            payload={
                "financial": {
                    "cash_bridge_sources": pair.model_dump(mode="json"),
                    "consolidation_basis": "non_consolidated",
                    "edinet_document_type": "160",
                    "edinet_source_doc_id": H,
                    "edinet_source_submit_datetime": pair.interim.submitted_at.isoformat(),
                    "edinet_reported_flows": {
                        "source_doc_id": H,
                        "consolidation_basis": "non_consolidated",
                        "period_kind": "interim",
                        "filing_fiscal_period": {"start": "2026-05-01", "end": "2027-04-30"},
                    },
                }
            },
        )
    ]
    for ticker, doc, standard in (("8150", "S100YCKF", "Japan GAAP"), ("6803", "S100YG7Z", "IFRS")):
        start, end = "2025-04-01", "2026-03-31"
        raw = _quoted_statement_excerpt(
            doc,
            identity={
                "EDINETCode": "E00000",
                "SecurityCode": ticker + "0",
                "AccountingStandards": standard,
                "WhetherConsolidatedFinancialStatementsArePrepared": "true",
            },
            periods={"CurrentFiscalYearStartDate": start, "CurrentFiscalYearEndDate": end},
        )
        items.append(NativeArchive.from_response(doc, 5, EdinetResponse(AT, raw)))
        models.append(
            GeneratedModel(
                model_id="company_financials",
                subject=ticker,
                calculation_revision="test",
                payload={
                    "financial": {
                        "edinet_document_type": "120",
                        "edinet_source_doc_id": doc,
                        "edinet_source_submit_datetime": "2026-12-09 12:00",
                        "edinet_reported_flows": {
                            "source_doc_id": doc,
                            "consolidation_basis": "consolidated",
                            "period_kind": "annual",
                            "filing_fiscal_period": {"start": start, "end": end},
                        },
                    }
                },
            )
        )
    fixed = native.publish(items)
    snapshot = retain_edinet_input(store, lists.freeze(False), fixed, selected_at=AT)
    g = generation()
    g = g.model_copy(
        update={
            "as_of": AT.date(),
            "evaluation_time": AT,
            "inputs": {**g.inputs, "edinet": snapshot},
            "subject_plan": fixture_plan(models, stocks=("3456",)),
            "models": tuple(models),
        }
    )
    db = tmp_path / "runs.sqlite"
    publish_generation(g, path=db)
    opened = []

    def connect(**_):
        opened.append(True)
        return store

    monkeypatch.setattr("baibai_engine.storage.objects.r2.Boto3R2Store", connect)
    args = [
        "opportunity",
        "evidence",
        "--market",
        "JP",
        "--runs-path",
        str(db),
        "--generation-id",
        g.generation_id,
        "--model",
        "company_financials",
        "--edinet-cash-flow",
    ]
    subjects = ["8150", "3456", "1234", "6803"]
    batch_args = [*args, *(option for ticker in subjects for option in ("--subject", ticker))]

    def metadata_keys():
        return [key for key in store.get_keys if key.startswith("fixed-inputs/edinet/")]

    def archive_keys():
        return [key for key in store.get_keys if key.endswith(".zip")]

    store.get_keys.clear()
    singles = {}
    for ticker in ("1234", "6803", "8150"):
        assert main([*args, "--subject", ticker]) == 0
        singles[ticker] = json.loads(capsys.readouterr().out)
    assert len(opened) == 3
    assert len(metadata_keys()) == 9
    old_archive_keys = archive_keys()
    assert len(old_archive_keys) == len(set(old_archive_keys)) == 4
    assert singles["1234"]["supplemental_edinet_cash_flow"]["arithmetic_fcf"] == 115
    assert (
        singles["8150"]["reported_edinet_annual_cash_flow"]["period"][
            "reported_software_acquisition_facts"
        ][0]["amount_jpy"]
        == -247_000_000
    )

    opened.clear()
    store.get_keys.clear()
    assert main(batch_args) == 0
    batch = json.loads(capsys.readouterr().out)
    rows = batch.pop("observations")
    assert [row["subject"] for row in rows] == subjects
    for row in rows:
        if row["subject"] == "3456":
            assert row == {"subject": "3456", "observation": None, "reason": "no_saved_observation"}
        else:
            assert {**batch, **{k: v for k, v in row.items() if k != "subject"}} == singles[
                row["subject"]
            ]
    assert len(opened) == 1
    assert len(metadata_keys()) == 3
    assert archive_keys() == old_archive_keys

    # The local mirror keeps the same fixed immutable bytes, but no live heads.
    mirror = tmp_path / "mirror"
    for key, value in store.values.items():
        if key.startswith("fixed-inputs/edinet/") or key.endswith(".zip"):
            destination = mirror / key
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(value.body)
    local = ["--edinet-mirror", str(mirror)]

    def forbid_r2(**_):
        raise AssertionError("explicit local evidence must not construct an R2 store")

    with monkeypatch.context() as patch:
        patch.setattr("baibai_engine.storage.objects.r2.Boto3R2Store", forbid_r2)
        assert main([*batch_args, *local]) == 0
        assert json.loads(capsys.readouterr().out) == {**batch, "observations": rows}
        assert main([*args, "--subject", "1234", *local]) == 0
        assert json.loads(capsys.readouterr().out) == singles["1234"]
        args_without_model = [a for a in args if a not in ("--model", "company_financials")]
        assert main([*args_without_model, "--subject", "1234", *local]) == 0
        full = json.loads(capsys.readouterr().out)
        assert (
            full["supplemental_edinet_cash_flow"]
            == singles["1234"]["supplemental_edinet_cash_flow"]
        )

        # A missing, then a corrupt issuer body must not discard a different issuer.
        missing_path = mirror / old_archive_keys[0]
        retained_body = missing_path.read_bytes()
        for corrupt in (False, True):
            if corrupt:
                missing_path.write_bytes(b"wrong")
            else:
                missing_path.unlink()
            assert main([*batch_args, *local]) == 0
            unavailable = {
                row["subject"]: row for row in json.loads(capsys.readouterr().out)["observations"]
            }
            assert (
                unavailable["1234"]["edinet_cash_flow_unavailable"] == "retained_source_read_failed"
            )
            assert (
                unavailable["8150"]["reported_edinet_annual_cash_flow"]
                == singles["8150"]["reported_edinet_annual_cash_flow"]
            )
            assert unavailable["1234"]["observation"] == singles["1234"]["observation"]
        missing_path.write_bytes(retained_body)

        selection_path = (
            mirror
            / f"fixed-inputs/edinet/v1/selections/{snapshot.descriptor['selection_sha256']}.json"
        )
        selection_path.unlink()
        assert main([*batch_args, *local]) == 0
        failed = json.loads(capsys.readouterr().out)["observations"]
        assert all(
            row["edinet_cash_flow_unavailable"] == "retained_source_read_failed"
            for row in failed
            if row["subject"] != "3456"
        )
        assert all(
            row["observation"] == singles[row["subject"]]["observation"]
            for row in failed
            if row["subject"] != "3456"
        )
        no_source = [argument for argument in args if argument != "--edinet-cash-flow"]
        assert main([*no_source, "--subject", "1234", *local]) == 1
        assert "--edinet-mirror requires an EDINET source read" in capsys.readouterr().err

    # A stop on the preceding annual body retains the already verified
    # current interim and must not attempt the next issuer.
    from baibai_engine.data_collection.providers.edinet.archive_native import _body_key

    for error in (
        R2OperationStopped("fixture annual stopped"),
        R2Error("fixture annual forbidden", http_status=403),
        R2Error("fixture annual throttled", http_status=429),
    ):
        attempts = []
        get_body = store.get_bytes

        def stop_annual(key, attempts=attempts, error=error, get_body=get_body):
            if key.endswith(".zip"):
                attempts.append(key)
            if key == _body_key(pair.annual.sha256):
                raise error
            return get_body(key)

        with monkeypatch.context() as patch:
            patch.setattr(store, "get_bytes", stop_annual)
            assert main([*args, "--subject", "1234", "--subject", "8150"]) == 0
            stopped = {
                row["subject"]: row for row in json.loads(capsys.readouterr().out)["observations"]
            }
            assert attempts == [_body_key(pair.interim.sha256), _body_key(pair.annual.sha256)]
            current = stopped["1234"]
            assert current["supplemental_edinet_cash_flow"] is None
            assert current["edinet_cash_flow_unavailable"] == "retained_source_read_failed"
            assert (
                current["reported_edinet_interim_cash_flow"]["source"]["sha256"]
                == pair.interim.sha256
            )
            assert stopped["8150"]["edinet_cash_flow_unavailable"] == "retained_source_read_failed"
            assert stopped["8150"]["observation"] == singles["8150"]["observation"]

    # An ordinary missing issuer body is local to that issuer, not a new read
    # of the fixed metadata or an excuse to drop the other local observations.
    store.delete_object(old_archive_keys[0])
    store.get_keys.clear()
    assert main(batch_args) == 0
    missing = {row["subject"]: row for row in json.loads(capsys.readouterr().out)["observations"]}
    assert missing["1234"]["edinet_cash_flow_unavailable"] == "retained_source_read_failed"
    assert (
        missing["8150"]["reported_edinet_annual_cash_flow"]
        == singles["8150"]["reported_edinet_annual_cash_flow"]
    )
    assert len(metadata_keys()) == 3

    # Explicit owner stop must prevent later issuers' archive IO. A fixed
    # metadata failure is likewise not retried for every eligible issuer.
    get, get_meta = store.get_bytes, store.get_bytes_with_metadata
    for stop_metadata, failure in (
        (False, R2OperationStopped("fixture authorization stop")),
        (False, R2Error("fixture authorization rejected", http_status=403)),
        (False, R2Error("fixture throttle", http_status=429)),
        (True, LakePublishError("fixture invalid fixed metadata")),
    ):
        attempts = []

        def stopped(key, attempts=attempts, failure=failure):
            attempts.append(key)
            raise failure

        with monkeypatch.context() as patch:
            if stop_metadata:
                patch.setattr(store, "get_bytes_with_metadata", stopped)
            else:
                patch.setattr(store, "get_bytes", stopped)
            store.get_keys.clear()
            assert main(batch_args) == 0
            stopped_rows = json.loads(capsys.readouterr().out)["observations"]
            assert len(attempts) == 1
            assert all(
                row["edinet_cash_flow_unavailable"] == "retained_source_read_failed"
                for row in stopped_rows
                if row["subject"] != "3456"
            )
            assert all(
                row["observation"] == singles[row["subject"]]["observation"]
                for row in stopped_rows
                if row["subject"] != "3456"
            )
        assert store.get_bytes == get
        assert store.get_bytes_with_metadata == get_meta


@pytest.mark.parametrize(
    ("standard", "basis"), [("IFRS", "non_consolidated"), ("Japan GAAP", "consolidated")]
)
def test_generation_and_opportunity_evidence_read_only_two_pinned_originals(
    tmp_path, monkeypatch, capsys, standard, basis
):
    suffix = "_NonConsolidatedMember" if basis == "non_consolidated" else ""
    cash_concept = (
        "jpigp_cor:CashAndCashEquivalentsIFRS"
        if standard == "IFRS"
        else "jppfs_cor:CashAndCashEquivalents"
    )
    allocation = (
        (_BUSINESS_ACQUISITION, "business_acquisition", "investing")
        if standard == "IFRS"
        else (_BOND_REDEMPTION, "bond_redemption", "financing")
    )
    store, lists, archives, select = saved(
        tmp_path,
        monkeypatch,
        standard=standard,
        basis=basis,
        annual_case={"extra_rows": [(cash_concept, "CurrentYearInstant" + suffix, "JPY", "350")]},
        extra_rows=[
            (cash_concept, "InterimInstant" + suffix, "JPY", "425"),
            (allocation[0], "InterimDuration" + suffix, "JPY", "-60"),
            (_SOFTWARE, "InterimDuration" + suffix, "JPY", "-7"),
            (
                _COMBINED_IFRS if standard == "IFRS" else _COMBINED_JGAAP,
                "InterimDuration" + suffix,
                "JPY",
                "-15",
            ),
            (
                "jpigp_cor:IncreaseDecreaseInTradePayablesOpeCFIFRS",
                "InterimDuration" + suffix,
                "JPY",
                "83",
            ),
            (_JP_CONTRACTS, "InterimDuration" + suffix, "JPY", "73"),
            # S100ZFN2 (6424) native type-5 signed amounts and literal dash.
            # Reduced fixture dates/issuer; not the actual source ZIP.
            (_TREASURY_PURCHASE, "InterimDuration" + suffix, "JPY", "-433765000"),
            (_TREASURY_DISPOSAL, "InterimDuration" + suffix, "JPY", "228330000"),
            (_TREASURY_PURCHASE, "Prior1InterimDuration" + suffix, "JPY", "－"),
            (_TREASURY_DISPOSAL, "Prior1InterimDuration" + suffix, "JPY", "－"),
        ],
    )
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
        edinet=EdinetMetricRecord(ticker="1234", consolidation_basis=basis),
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
    assert cf["accounting_standard"] == standard
    assert cf["consolidation_basis"] == basis
    assert (
        cf["operating_cash_flow"],
        cf["ppe_acquisitions"],
        cf["intangible_acquisitions"],
        cf["arithmetic_fcf"],
    ) == (140, 20, 5, 115)
    assert [cf["ttm_start"], cf["ttm_end"]] == ["2025-11-01", "2026-10-31"]
    assert set(cf["sources"]) == {"annual", "interim"}
    balances = cf["reported_cash_balance_evidence"]
    assert balances["annual"]["measurement_date"] == "2026-04-30"
    assert balances["interim"]["measurement_date"] == "2026-10-31"
    assert balances["interim"]["facts"] == [
        {
            "kind": "cash_and_cash_equivalents",
            "source_concept": cash_concept,
            "source_context": "InterimInstant" + suffix,
            "amount_jpy": 425,
        }
    ]
    interim = cf["periods"]["interim"]
    if standard == "Japan GAAP":
        assert interim["reported_financing_cash_facts"] == [
            _financing_fact(_TREASURY_PURCHASE, "InterimDuration", -433_765_000),
            _financing_fact(_TREASURY_DISPOSAL, "InterimDuration", 228_330_000),
        ]
    else:
        assert "reported_financing_cash_facts" not in interim
    assert "reported_financing_cash_facts" not in cf["periods"]["comparative_interim"]
    assert interim["reported_capital_allocation_facts"] == [
        _allocation_fact(
            allocation[0], "InterimDuration" + suffix, -60, allocation[1], allocation[2]
        )
    ]
    assert interim["reported_combined_equipment_facts"] == [
        _combined_equipment_fact(
            _COMBINED_IFRS if standard == "IFRS" else _COMBINED_JGAAP,
            "InterimDuration" + suffix,
            -15,
        )
    ]
    assert "reported_capital_allocation_facts" not in cf["periods"]["annual"]
    if standard == "Japan GAAP":
        assert interim["reported_software_acquisition_facts"] == [
            _software_fact("InterimDuration" + suffix, -7)
        ]
    else:
        assert "reported_software_acquisition_facts" not in interim
    if standard == "IFRS":
        assert interim["reported_working_capital_facts"] == [
            {
                "source_concept": "jpigp_cor:IncreaseDecreaseInTradePayablesOpeCFIFRS",
                "source_context": "InterimDuration" + suffix,
                "amount_jpy": 83,
            }
        ]
        assert (
            interim["working_capital_read_semantics"] == "reported_lines_not_additive_or_normalized"
        )
    else:
        assert interim["reported_working_capital_facts"] == [
            _working_capital_fact(_JP_CONTRACTS, "InterimDuration" + suffix, 73)
        ]
    assert "reported_working_capital_ttm_evidence" not in cf
    assert "reported_working_capital_facts" not in cf["periods"]["annual"]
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
        ({"prior": ("50", "-7", "3")}, True),
    ],
)
def test_unproven_period_entity_scope_or_component_never_becomes_fcf(
    tmp_path, monkeypatch, change, partial
):
    _, _, archives, select = saved(tmp_path, monkeypatch, **change)
    result = read_cash_bridge(
        "1234", select()["1234"], archives, basis="non_consolidated", cutoff=AT
    )
    if partial:
        assert result["intangible_acquisitions"] is None
        assert result["arithmetic_fcf"] is None
        assert result["operating_cash_flow"] == 140
        assert result["ppe_acquisitions"] == 20
    else:
        assert result is None


@pytest.mark.parametrize(
    ("prior", "expected_cfo", "expected_ppe", "expected_intangible", "expected_fcf"),
    [
        (("50", "-7", "-3"), 140, 20, 5, 115),
        (("50", "-7", "-5"), 140, 20, 3, 117),
        (("50", "-7", "-6"), 140, 20, None, None),
        (("50", "-7", "-8"), 140, 20, None, None),
        (("50", "-7", "-9"), 140, 20, None, None),
        (("50", "-15", "-3"), 140, 12, 5, 123),
        (("50", "-16", "-3"), 140, None, 5, None),
        (("50", "-27", "-3"), 140, None, 5, None),
        (("50", "-28", "-3"), 140, None, 5, None),
        # A negative derived second-half operating cash flow is valid signed cash.
        (("150", "-7", "-3"), 40, 20, 5, 15),
    ],
)
def test_cash_bridge_does_not_mask_negative_preceding_half_acquisition(
    tmp_path, monkeypatch, prior, expected_cfo, expected_ppe, expected_intangible, expected_fcf
):
    _, _, archives, select = saved(tmp_path, monkeypatch, prior=prior)
    result = read_cash_bridge(
        "1234", select()["1234"], archives, basis="non_consolidated", cutoff=AT
    )
    assert result is not None
    asserted = (
        result["operating_cash_flow"],
        result["ppe_acquisitions"],
        result["intangible_acquisitions"],
        result["arithmetic_fcf"],
    )
    assert asserted == (expected_cfo, expected_ppe, expected_intangible, expected_fcf)
    periods = result["periods"]
    assert periods["annual"]["amounts"] == {
        "operating_cash_flow": 120,
        "ppe_acquisitions": 15,
        "intangible_acquisitions": 5,
    }
    assert periods["interim"]["amounts"] == {
        "operating_cash_flow": 70,
        "ppe_acquisitions": 12,
        "intangible_acquisitions": 3,
    }
    assert periods["comparative_interim"]["amounts"] == {
        "operating_cash_flow": int(prior[0]),
        "ppe_acquisitions": abs(int(prior[1])),
        "intangible_acquisitions": abs(int(prior[2])),
    }


@pytest.mark.parametrize("reported_zero", ["0", "-"])
def test_cash_bridge_keeps_reported_zero_separate_from_missing(
    tmp_path, monkeypatch, reported_zero
):
    _, _, archives, select = saved(tmp_path, monkeypatch, prior=("50", "-7", reported_zero))
    result = read_cash_bridge(
        "1234", select()["1234"], archives, basis="non_consolidated", cutoff=AT
    )
    assert result["periods"]["comparative_interim"]["amounts"]["intangible_acquisitions"] == 0
    assert result["intangible_acquisitions"] == 8
    assert result["arithmetic_fcf"] == 112


JGAAP = "jppfs_cor:"
IFRS = "jpigp_cor:"
TAX_PAID = JGAAP + "IncomeTaxesPaidOpeCF"
TAX_REFUND = JGAAP + "IncomeTaxesRefundOpeCF"
TAX_NET = JGAAP + "IncomeTaxesPaidRefundOpeCF"
RECEIPTS = JGAAP + "InterestAndDividendsIncomeReceivedOpeCFInvCF"
INTEREST = JGAAP + "InterestExpensesPaidOpeCFFinCF"


def _facts(values):
    return [(concept, "JPY", value) for concept, value in values.items()]


def _ttm_facts(result):
    return {
        row["source_concept"]: (row["amount_jpy"], row["role"])
        for row in result["reported_cash_ttm_evidence"]
    }


def test_jgaap_standalone_same_concept_and_scope(tmp_path, monkeypatch):
    _, _, archives, select = saved(
        tmp_path,
        monkeypatch,
        standard="Japan GAAP",
        annual_case={
            "cash_facts": {
                "CurrentYearDuration": _facts(
                    {TAX_PAID: "-40", TAX_REFUND: "3", RECEIPTS: "5", INTEREST: "-8"}
                )
            },
            "extra_rows": [(TAX_PAID, "CurrentYearDuration", "JPY", "999")],
        },
        cash_facts={
            "InterimDuration": _facts(
                {TAX_PAID: "-22", TAX_REFUND: "-", RECEIPTS: "4", INTEREST: "-3"}
            ),
            "Prior1InterimDuration": _facts(
                {TAX_PAID: "-18", TAX_REFUND: "1", RECEIPTS: "2", INTEREST: "-4"}
            ),
        },
        extra_rows=[
            (
                IFRS + "IncomeTaxesPaidOpeCFIFRS",
                "InterimDuration_NonConsolidatedMember",
                "JPY",
                "999",
            )
        ],
    )
    result = read_cash_bridge(
        "1234", select()["1234"], archives, basis="non_consolidated", cutoff=AT
    )
    assert result["accounting_standard"] == "Japan GAAP"
    assert result["consolidation_basis"] == "non_consolidated"
    assert result["arithmetic_fcf"] == 115
    assert _ttm_facts(result) == {
        TAX_PAID: (-44, "operating"),
        TAX_REFUND: (2, "operating"),
        RECEIPTS: (7, "operating_or_investing"),
        INTEREST: (-7, "operating_or_financing"),
    }
    current = result["periods"]["interim"]["reported_cash_facts"]
    assert next(f for f in current if f["source_concept"] == TAX_REFUND)["amount_jpy"] == 0
    assert {f["source_context"] for f in current} == {"InterimDuration_NonConsolidatedMember"}


def test_ifrs_consolidated_role_change_is_not_an_exact_total(tmp_path, monkeypatch):
    fin = IFRS + "InterestPaidFinCFIFRS"
    op = IFRS + "InterestPaidOpeCFIFRS"
    recv = IFRS + "InterestReceivedOpeCFIFRS"
    div = IFRS + "DividendsReceivedOpeCFIFRS"
    shared = IFRS + "InterestAndDividendsReceivedInvCFIFRS"
    _, _, archives, select = saved(
        tmp_path,
        monkeypatch,
        basis="consolidated",
        annual_case={
            "cash_facts": {
                "CurrentYearDuration": _facts({fin: "-12", recv: "4", div: "3", shared: "7"})
            },
            "extra_rows": [(recv, "CurrentYearDuration_NonConsolidatedMember", "JPY", "999")],
        },
        cash_facts={
            "InterimDuration": _facts({op: "-8", recv: "5", div: "2", shared: "3"}),
            "Prior1InterimDuration": _facts({fin: "-4", recv: "2", div: "1", shared: "1"}),
        },
    )
    pair = select()["1234"]
    result = read_cash_bridge("1234", pair, archives, basis="consolidated", cutoff=AT)
    assert result["arithmetic_fcf"] == 115
    assert _ttm_facts(result) == {
        recv: (7, "operating"),
        div: (4, "operating"),
        shared: (9, "investing"),
    }
    assert {
        row["source_concept"] for row in result["periods"]["interim"]["reported_cash_facts"]
    } == {op, recv, div, shared}
    assert read_cash_bridge("1234", pair, archives, basis="non_consolidated", cutoff=AT) is None


@pytest.mark.parametrize(
    ("extra_rows", "unavailable"),
    [
        ([(TAX_PAID, "InterimDuration", "JPY", "-23")], TAX_PAID),
        ([(RECEIPTS, "Prior1InterimDuration", "USD", "2")], RECEIPTS),
        ([(INTEREST, "InterimDuration", "JPY", "－")], INTEREST),
    ],
)
def test_cash_fact_conflict_is_local_to_the_concept(tmp_path, monkeypatch, extra_rows, unavailable):
    _, _, archives, select = saved(
        tmp_path,
        monkeypatch,
        standard="Japan GAAP",
        basis="consolidated",
        annual_case={
            "cash_facts": {
                "CurrentYearDuration": _facts({TAX_PAID: "-40", RECEIPTS: "5", INTEREST: "-8"})
            }
        },
        cash_facts={
            "InterimDuration": _facts({TAX_PAID: "-22", RECEIPTS: "4", INTEREST: "-3"}),
            "Prior1InterimDuration": _facts({TAX_PAID: "-18", RECEIPTS: "2", INTEREST: "-4"}),
        },
        extra_rows=extra_rows,
    )
    result = read_cash_bridge("1234", select()["1234"], archives, basis="consolidated", cutoff=AT)
    expected = {
        TAX_PAID: (-44, "operating"),
        RECEIPTS: (7, "operating_or_investing"),
        INTEREST: (-7, "operating_or_financing"),
    }
    del expected[unavailable]
    assert _ttm_facts(result) == expected
    assert result["arithmetic_fcf"] == 115


def test_accounting_standard_change_or_invalid_declaration_is_not_a_bridge(tmp_path, monkeypatch):
    _, _, archives, select = saved(
        tmp_path,
        monkeypatch,
        standard="Japan GAAP",
        basis="consolidated",
        deis={"AccountingStandards": "IFRS"},
    )
    assert (
        read_cash_bridge("1234", select()["1234"], archives, basis="consolidated", cutoff=AT)
        is None
    )


def test_receipt_availability_uses_fixed_storage_day_without_guessing_timestamp(
    tmp_path, monkeypatch
):
    _, _, archives, select = saved(tmp_path, monkeypatch, receipt_time_known=False)
    assert (
        read_cash_bridge("1234", select()["1234"], archives, basis="non_consolidated", cutoff=AT)[
            "arithmetic_fcf"
        ]
        == 115
    )


@pytest.mark.parametrize(
    ("delta", "receipt_time_known"), [(timedelta(hours=1), True), (timedelta(days=1), False)]
)
def test_future_receipt_is_not_read_even_when_doc_submission_is_known(
    tmp_path, monkeypatch, delta, receipt_time_known
):
    store, _, archives, select = saved(
        tmp_path, monkeypatch, receipt_at=AT + delta, receipt_time_known=receipt_time_known
    )
    assert select() == {}
    pair = select(cutoff=AT + timedelta(days=2))["1234"]
    reads = []
    get = store.get_bytes

    def tracked(key):
        if key.endswith(".zip"):
            reads.append(key)
        return get(key)

    monkeypatch.setattr(store, "get_bytes", tracked)
    assert read_cash_bridge("1234", pair, archives, basis="non_consolidated", cutoff=AT) is None
    assert not reads


@pytest.mark.parametrize(
    ("ticker", "annual", "interim", "expected", "cash_result"),
    [
        (
            "1826",
            "S100YILD",
            "S100ZE2Y",
            {TAX_NET: -524000000, RECEIPTS: 14000000, INTEREST: -31000000},
            (7_953_000_000, 22_000_000, None, None),
        ),
        (
            "8769",
            "S100YKPM",
            "S100ZHCM",
            {TAX_NET: -156618000, RECEIPTS: 24547000, INTEREST: -20019000},
            (1_861_967_000, 23_644_000, 734_315_000, 1_104_008_000),
        ),
        (
            "9534",
            "S100YGOL",
            "S100ZEYP",
            {RECEIPTS: 231000000, INTEREST: -400000000},
            (23_273_000_000, 14_964_000_000, 2_573_000_000, 5_736_000_000),
        ),
        (
            "9537",
            "S100YIW6",
            "S100ZEJJ",
            {TAX_PAID: -898469000, RECEIPTS: 195549000},
            (7_932_870_000, 6_415_190_000, 242_863_000, 1_274_817_000),
        ),
    ],
)
def test_original_jgaap_period_evidence_excerpts(
    tmp_path, monkeypatch, ticker, annual, interim, expected, cash_result
):
    # Exact relevant native rows and their original document identities; the
    # fixture archive is a reduced copy, not the native original ZIP digest.
    _, _, native = native_edinet_store(tmp_path, monkeypatch)
    directory = Path(__file__).parents[4] / "fixtures" / "edinet" / "cash_bridge"
    originals = []
    filings = []
    for doc in (annual, interim):
        text = (directory / (doc + ".tsv")).read_text(encoding="utf-8")
        date_line = next(
            line
            for line in text.splitlines()
            if line.startswith("jpcrp_cor:FilingDateCoverPage	")
        )
        # The filing cover-page date proves period chronology, not the filing time.
        filed_on = date_line.split("	")[-1]
        raw = csv_archive(text)
        item = NativeArchive.from_response(doc, 5, EdinetResponse(AT, raw))
        originals.append(item)
        filings.append(
            Filing(
                doc_id=doc,
                sha256=item.metadata.sha256,
                submitted_at=datetime.fromisoformat(filed_on).replace(tzinfo=UTC),
            )
        )
    fixed = native.publish(originals)
    result = read_cash_bridge(
        ticker,
        CashBridgeSources(annual=filings[0], interim=filings[1]),
        fixed,
        basis="consolidated",
        cutoff=AT,
    )
    assert result["accounting_standard"] == "Japan GAAP"
    assert result["consolidation_basis"] == "consolidated"
    assert {k: v[0] for k, v in _ttm_facts(result).items()} == expected
    assert (result["ttm_start"], result["ttm_end"]) == ("2025-10-01", "2026-09-30")
    assert (
        result["operating_cash_flow"],
        result["ppe_acquisitions"],
        result["intangible_acquisitions"],
        result["arithmetic_fcf"],
    ) == cash_result
    if ticker == "9534":
        facts = result["periods"]["annual"]["reported_cash_facts"]
        assert {f["source_concept"] for f in facts} >= {TAX_PAID, TAX_REFUND}
        assert TAX_NET not in _ttm_facts(result)
    if ticker == "9537":
        assert INTEREST not in _ttm_facts(result)


_BUSINESS_ACQUISITION = "jpigp_cor:PaymentsForAcquisitionOfBusinessesInvCFIFRS"
_NCI_ACQUISITION = (
    "jpigp_cor:PaymentsForAcquisitionOfInterestsInSubsidiariesFromNonControllingInterestsFinCFIFRS"
)
_BOND_REDEMPTION = "jppfs_cor:RedemptionOfBondsFinCF"


def _allocation_fact(concept, context, amount, kind, role):
    return {
        "source_concept": concept,
        "source_context": context,
        "amount_jpy": amount,
        "kind": kind,
        "role": role,
    }


def _quoted_statement_excerpt(doc, *, identity, periods):
    # Use exact native type=5 rows from the repository's documented originals.
    # These reduced fixture ZIPs are not the native original ZIPs; the DEI
    # needed by the bridge is supplied as a fixture from the checked periods.
    path = Path(__file__).parents[4] / "fixtures" / "edinet" / (doc + ".tsv")
    with path.open(encoding="utf-8-sig") as handle:
        rows = [
            tuple(row[k] for k in ("要素ID", "コンテキストID", "ユニットID", "値"))
            for row in DictReader(handle, delimiter="\t")
        ]
    extra = [
        ("jpdei_cor:" + k + "DEI", "FilingDateInstant", "－", value)
        for k, value in {**identity, **periods}.items()
    ]
    return csv_archive(
        "要素ID\tコンテキストID\tユニットID\t値\n"
        + "\n".join("\t".join(r) for r in (*rows, *extra))
    )


@pytest.mark.parametrize(
    ("case", "has_bounds", "has_cash", "reads_expected"),
    [
        ("complete", True, True, 2),
        ("annual_absent", True, False, 1),
        ("selected_interim_only", True, False, 1),
        ("annual_hash_mismatch", True, False, 1),
        ("annual_period_mismatch", True, False, 2),
        ("annual_body_missing", True, False, 2),
        ("interim_comparative_absent", True, False, 1),
        ("interim_hash_mismatch", False, False, 0),
        ("interim_future", False, False, 0),
        ("interim_body_missing", False, False, 1),
        ("interim_period_conflict", False, False, 1),
    ],
)
def test_actual_nalnet_interim_voting_bounds_are_independent_of_cash_flows(
    tmp_path, monkeypatch, capsys, case, has_bounds, has_cash, reads_expected
):
    # S100ZHOQ contains exact type=5 voting-rights and share-count excerpts.
    # The annual archive is a synthetic comparison fixture, not S100YGEJ.
    store, lists, native = native_edinet_store(tmp_path, monkeypatch)
    identity = {"EDINETCode": "E39158", "SecurityCode": "58700"}
    annual = body(
        True,
        standard="Japan GAAP",
        deis={
            **identity,
            "CurrentFiscalYearStartDate": "2025-04-01",
            "CurrentFiscalYearEndDate": (
                "2026-02-28" if case == "annual_period_mismatch" else "2026-03-31"
            ),
        },
    )
    periods = {
        "CurrentFiscalYearStartDate": "2026-04-01",
        "PreviousFiscalYearStartDate": "2025-04-01",
    }
    if case != "interim_comparative_absent":
        periods["ComparativePeriodEndDate"] = "2025-09-30"
    if case == "interim_period_conflict":
        periods["CurrentPeriodEndDate"] = "2026-09-29"
    interim = _quoted_statement_excerpt("S100ZHOQ", identity=identity, periods=periods)
    originals = [
        NativeArchive.from_response(doc, 5, EdinetResponse(AT, raw))
        for doc, raw in ((FY, annual), ("S100ZHOQ", interim))
    ]
    archives = native.publish(
        originals[1:] if case in {"annual_absent", "selected_interim_only"} else originals
    )
    snapshot = retain_edinet_input(store, lists.freeze(False), archives, selected_at=AT)
    sources = CashBridgeSources(
        annual=Filing(
            doc_id=FY,
            sha256="f" * 64 if case == "annual_hash_mismatch" else originals[0].metadata.sha256,
            submitted_at=datetime.fromisoformat("2026-06-24T03:27:00Z"),
        ),
        interim=Filing(
            doc_id="S100ZHOQ",
            sha256="f" * 64 if case == "interim_hash_mismatch" else originals[1].metadata.sha256,
            submitted_at=(
                AT + timedelta(seconds=1)
                if case == "interim_future"
                else datetime.fromisoformat("2026-11-13T06:35:00Z")
            ),
        ),
    )
    financial = GeneratedModel(
        model_id="company_financials",
        subject="5870",
        calculation_revision="retained-fixture",
        payload={
            "financial": {
                **(
                    {
                        "edinet_document_type": "160",
                        "edinet_source_doc_id": "S100ZHOQ",
                        "edinet_source_submit_datetime": "2026-11-13T15:35:00+09:00",
                        "edinet_reported_flows": {
                            "source_doc_id": "S100ZHOQ",
                            "period_kind": "interim",
                            "consolidation_basis": "non_consolidated",
                            "filing_fiscal_period": {"start": "2026-04-01", "end": "2027-03-31"},
                        },
                    }
                    if case == "selected_interim_only"
                    else {"cash_bridge_sources": sources.model_dump(mode="json")}
                ),
                "consolidation_basis": "non_consolidated",
            }
        },
    )
    g = generation()
    g = g.model_copy(
        update={
            "as_of": AT.date(),
            "evaluation_time": AT,
            "inputs": {**g.inputs, "edinet": snapshot},
            "subject_plan": fixture_plan((financial,)),
            "models": (financial,),
        }
    )
    db = tmp_path / "runs.sqlite"
    publish_generation(g, path=db)
    reads = []
    get = store.get_bytes

    def tracked(key):
        if key.endswith(".zip"):
            reads.append(key)
        return get(key)

    monkeypatch.setattr(store, "get_bytes", tracked)
    monkeypatch.setattr("baibai_engine.storage.objects.r2.Boto3R2Store", lambda **_: store)
    if case in {"annual_body_missing", "interim_body_missing"}:
        missing = sources.annual if case == "annual_body_missing" else sources.interim
        from baibai_engine.data_collection.providers.edinet.archive_native import _body_key

        store.delete_object(_body_key(missing.sha256))

    args = [
        "opportunity",
        "evidence",
        "--market",
        "JP",
        "--subject",
        "5870",
        "--runs-path",
        str(db),
        "--generation-id",
        g.generation_id,
        "--model",
        "company_financials",
    ]
    assert main(args) == 0
    before = json.loads(capsys.readouterr().out)
    assert not reads
    assert "reported_ordinary_share_bounds" not in before
    assert main([*args, "--edinet-cash-flow"]) == 0
    after = json.loads(capsys.readouterr().out)
    assert after["observation"] == before["observation"]
    assert len(reads) == len(set(reads)) == reads_expected
    assert ("reported_ordinary_share_bounds" in after) is has_bounds
    if has_bounds:
        bounds = after["reported_ordinary_share_bounds"]
        assert bounds["source_doc_id"] == "S100ZHOQ"
        assert bounds["source_archive_sha256"] == sources.interim.sha256
        assert bounds["measurement_date"] == "2026-09-30"
        assert bounds["filing_date"] == "2026-11-13"
        assert bounds["source_received_at_utc"] == "2026-12-10T00:00:00Z"
        assert datetime.fromisoformat(bounds["source_submitted_at"]) == sources.interim.submitted_at
        if case != "selected_interim_only":
            assert bounds["source_submitted_at"] == "2026-11-13T06:35:00Z"
        assert (
            bounds["ordinary_shares_ex_treasury_lower_bound"],
            bounds["ordinary_shares_ex_treasury_upper_bound"],
        ) == (5_329_200, 5_332_100)
        assert bounds["reported_odd_lot_ordinary_shares"] == 2900
        assert "treasury_shares" not in bounds
    cash = after["supplemental_edinet_cash_flow"]
    assert (cash is not None) is has_cash
    if has_cash:
        assert cash["arithmetic_fcf"] is None
        assert "reported_ordinary_share_bounds" not in cash
        assert "reported_ordinary_share_bounds" not in cash["periods"]["interim"]
        assert cash["periods"]["interim"]["reported_financing_cash_facts"] == [
            _financing_fact(_LEASE, "InterimDuration_NonConsolidatedMember", -1_478_000)
        ]
        assert cash["periods"]["comparative_interim"]["reported_financing_cash_facts"] == [
            _financing_fact(_LEASE, "Prior1InterimDuration_NonConsolidatedMember", -1_320_000)
        ]
        assert "reported_financing_cash_facts" not in cash["periods"]["annual"]
        for key, context, receivables, contracts in (
            ("interim", "InterimDuration_NonConsolidatedMember", 81_105_000, 54_501_000),
            (
                "comparative_interim",
                "Prior1InterimDuration_NonConsolidatedMember",
                50_956_000,
                118_172_000,
            ),
        ):
            facts = cash["periods"][key]["reported_working_capital_facts"]
            assert _working_capital_fact(_JP_COMBINED_RECEIVABLES, context, receivables) in facts
            assert _working_capital_fact(_JP_CONTRACTS, context, contracts) in facts
        assert cash == read_cash_bridge(
            "5870", sources, archives, basis="non_consolidated", cutoff=AT
        )
    elif case == "selected_interim_only":
        assert after["reported_edinet_interim_cash_flow"]["period"][
            "reported_financing_cash_facts"
        ] == [_financing_fact(_LEASE, "InterimDuration_NonConsolidatedMember", -1_478_000)]
        assert "reported_ordinary_share_bounds" not in after["reported_edinet_interim_cash_flow"]
    elif case.endswith("body_missing"):
        assert after["edinet_cash_flow_unavailable"] == "retained_source_read_failed"


_COMBINED_JGAAP = "jppfs_cor:PurchaseOfPropertyPlantAndEquipmentAndIntangibleAssetsInvCF"
_COMBINED_IFRS = "jpigp_cor:PurchaseOfPropertyPlantAndEquipmentAndIntangibleAssetsInvCFIFRS"
_NONCURRENT_ASSET_PURCHASE = "jppfs_cor:PurchaseOfNoncurrentAssetsInvCF"


def _combined_equipment_fact(concept, context, amount):
    return {
        "source_concept": concept,
        "source_context": context,
        "amount_jpy": amount,
        "role": "investing",
        "read_semantics": "reported_combined_line_not_additive_or_ttm",
    }


@pytest.mark.parametrize(
    ("doc", "ticker", "standard", "annual", "dates", "concept", "expected"),
    [
        (
            "S100YU8C",
            "5946",
            "Japan GAAP",
            False,
            {
                "CurrentFiscalYearStartDate": "2026-01-01",
                "CurrentPeriodEndDate": "2026-06-30",
                "PreviousFiscalYearStartDate": "2025-01-01",
                "ComparativePeriodEndDate": "2025-06-30",
            },
            _COMBINED_JGAAP,
            [
                ("InterimDuration", 4_857_000_000, -1_136_000_000),
                ("Prior1InterimDuration", 4_872_000_000, -769_000_000),
            ],
        ),
        (
            "S100YG7Z",
            "6803",
            "IFRS",
            True,
            {
                "CurrentFiscalYearStartDate": "2025-04-01",
                "CurrentFiscalYearEndDate": "2026-03-31",
            },
            _COMBINED_IFRS,
            [("CurrentYearDuration", 1_610_000_000, -151_000_000)],
        ),
    ],
)
def test_actual_combined_equipment_lines_remain_in_their_reported_periods(
    doc, ticker, standard, annual, dates, concept, expected
):
    # Exact amount, concept and context from documented type=5 excerpts.
    # Identity and DEI dates are test inputs, not the original receipt.
    original = _quoted_statement_excerpt(
        doc,
        identity={
            "EDINETCode": "E00000",
            "SecurityCode": ticker + "0",
            "AccountingStandards": standard,
            "WhetherConsolidatedFinancialStatementsArePrepared": "true",
        },
        periods=dates,
    )
    source = Filing(doc_id=doc, sha256="a" * 64, submitted_at=AT)
    parsed = owner._periods(
        owner.read_csv_zip_rows(original), ticker, source, annual=annual, basis="consolidated"
    )
    assert parsed is not None
    periods = [owner._period_payload(period) for period in parsed[2]]
    assert len(periods) == len(expected)
    for period, (context, cfo, acquisition) in zip(periods, expected, strict=True):
        assert period["amounts"] == {
            "operating_cash_flow": cfo,
            "ppe_acquisitions": None,
            "intangible_acquisitions": None,
        }
        assert period["reported_combined_equipment_facts"] == [
            _combined_equipment_fact(concept, context, acquisition)
        ]
        assert "reported_combined_equipment_amounts" not in period


@pytest.mark.parametrize(
    ("standard", "basis"),
    [("Japan GAAP", "consolidated"), ("IFRS", "non_consolidated")],
)
def test_combined_equipment_evidence_is_not_an_additional_acquisition_operand(
    tmp_path, monkeypatch, standard, basis
):
    concept = _COMBINED_JGAAP if standard == "Japan GAAP" else _COMBINED_IFRS
    other = _COMBINED_IFRS if standard == "Japan GAAP" else _COMBINED_JGAAP
    suffix = "_NonConsolidatedMember" if basis == "non_consolidated" else ""
    other_suffix = "" if suffix else "_NonConsolidatedMember"
    _, _, archives, select = saved(
        tmp_path,
        monkeypatch,
        standard=standard,
        basis=basis,
        annual_case={
            "extra_rows": [(concept, "CurrentYearDuration" + suffix, "JPY", "-20")],
        },
        extra_rows=[
            (concept, "InterimDuration" + suffix, "JPY", "-15"),
            (concept, "InterimDuration" + suffix, "JPY", "-15"),
            (other, "InterimDuration" + suffix, "JPY", "-999"),  # other standard
            (concept, "InterimDuration" + other_suffix, "JPY", "-999"),  # other scope
            (concept, "InterimInstant" + suffix, "JPY", "-999"),  # not a duration
            (concept, "Prior1InterimDuration" + suffix, "JPY", "－"),  # nil
        ],
    )
    result = read_cash_bridge("1234", select()["1234"], archives, basis=basis, cutoff=AT)
    assert result is not None
    assert result["arithmetic_fcf"] == 115
    for name, context, amount in (
        ("annual", "CurrentYearDuration", -20),
        ("interim", "InterimDuration", -15),
    ):
        assert result["periods"][name]["reported_combined_equipment_facts"] == [
            _combined_equipment_fact(concept, context + suffix, amount)
        ]
    assert "reported_combined_equipment_facts" not in result["periods"]["comparative_interim"]
    assert "reported_combined_equipment_facts" not in result


@pytest.mark.parametrize("concept", [_COMBINED_JGAAP, _NONCURRENT_ASSET_PURCHASE])
@pytest.mark.parametrize(
    ("extra", "should_report"),
    [
        ([("JPY", "-")], True),  # half-width dash: EDINET numeric zero
        ([("JPY", "－")], False),  # full-width nil
        ([("JPY", "-9"), ("JPY", "-10")], False),
        ([("JPY", "-9"), ("USD", "-9")], False),
    ],
)
def test_combined_acquisition_lines_preserve_zero_and_do_not_fill_invalid_facts(
    tmp_path, monkeypatch, extra, should_report, concept
):
    _, _, archives, select = saved(
        tmp_path,
        monkeypatch,
        standard="Japan GAAP",
        basis="consolidated",
        extra_rows=[(concept, "InterimDuration", unit, value) for unit, value in extra],
    )
    result = read_cash_bridge("1234", select()["1234"], archives, basis="consolidated", cutoff=AT)
    assert result is not None
    period = result["periods"]["interim"]
    combined = concept == _COMBINED_JGAAP
    key = (
        "reported_combined_equipment_facts"
        if combined
        else "reported_noncurrent_asset_acquisition_facts"
    )
    assert (key in period) is should_report
    if should_report:
        assert period[key] == [
            _combined_equipment_fact(concept, "InterimDuration", 0)
            if combined
            else _noncurrent_asset_fact("InterimDuration", 0)
        ]
    assert result["arithmetic_fcf"] == 115


def _noncurrent_asset_fact(context, amount):
    return {
        "source_concept": _NONCURRENT_ASSET_PURCHASE,
        "source_context": context,
        "amount_jpy": amount,
        "role": "investing",
        "read_semantics": "reported_fixed_asset_line_not_ppe_intangible_total_or_additive_or_ttm",
    }


@pytest.mark.parametrize(
    ("doc_id", "ticker", "begin", "end", "prior_begin", "prior_end", "cfo", "purchases", "ppe"),
    [
        (
            "S100Z4Y8",
            "8217",
            "2026-02-21",
            "2026-08-20",
            "2025-02-21",
            "2025-08-20",
            (3_471_000_000, 4_562_000_000),
            (-1_600_000_000, -2_852_000_000),
            (None, None),
        ),
        (
            "S100ZEAO",
            "3641",
            "2026-04-01",
            "2026-09-30",
            "2025-04-01",
            "2025-09-30",
            (-273_000_000, 619_000_000),
            (None, None),
            (-2_000_000, -1_000_000),
        ),
    ],
)
def test_reported_noncurrent_asset_purchase_preserves_actual_scope(
    doc_id, ticker, begin, end, prior_begin, prior_end, cfo, purchases, ppe
):
    # Source-derived investing CF excerpts (EDINET original p13 in each filing);
    # identity DEI and fabricated ZIP/receipt below are test inputs, not production.
    deis = {
        "EDINETCode": "E00000",
        "SecurityCode": ticker + "0",
        "AccountingStandards": "Japan GAAP",
        "WhetherConsolidatedFinancialStatementsArePrepared": "true",
        "CurrentFiscalYearStartDate": begin,
        "CurrentPeriodEndDate": end,
        "PreviousFiscalYearStartDate": prior_begin,
        "ComparativePeriodEndDate": prior_end,
    }
    rows = [
        ("jpdei_cor:" + key + "DEI", "FilingDateInstant", "－", value)
        for key, value in deis.items()
    ]
    for i, context in enumerate(("InterimDuration", "Prior1InterimDuration")):
        rows.append(
            ("jppfs_cor:NetCashProvidedByUsedInOperatingActivities", context, "JPY", str(cfo[i]))
        )
        if purchases[i] is not None:
            rows.append((_NONCURRENT_ASSET_PURCHASE, context, "JPY", str(purchases[i])))
        if ppe[i] is not None:
            rows.append(
                ("jppfs_cor:PurchaseOfPropertyPlantAndEquipmentInvCF", context, "JPY", str(ppe[i]))
            )
    raw = csv_archive(
        "要素ID\tコンテキストID\tユニットID\t値\n" + "\n".join("\t".join(row) for row in rows)
    )
    source = Filing(doc_id=doc_id, sha256="a" * 64, submitted_at=AT)
    parsed = owner._periods(
        owner.read_csv_zip_rows(raw), ticker, source, annual=False, basis="consolidated"
    )
    assert parsed is not None
    periods = [owner._period_payload(period) for period in parsed[2]]
    for i, period in enumerate(periods):
        assert period["amounts"] == {
            "operating_cash_flow": cfo[i],
            "ppe_acquisitions": -ppe[i] if ppe[i] is not None else None,
            "intangible_acquisitions": None,
        }
        if purchases[i] is not None:
            assert period["reported_noncurrent_asset_acquisition_facts"] == [
                _noncurrent_asset_fact(period["context"], purchases[i])
            ]
        else:
            assert "reported_noncurrent_asset_acquisition_facts" not in period
        assert "reported_combined_equipment_facts" not in period
        assert "reported_noncurrent_asset_acquisition_amounts" not in period


@pytest.mark.parametrize(
    ("standard", "basis"),
    [("Japan GAAP", "consolidated"), ("Japan GAAP", "non_consolidated"), ("IFRS", "consolidated")],
)
def test_noncurrent_acquisitions_are_not_an_additional_cash_operand(
    tmp_path, monkeypatch, standard, basis
):
    suffix = "_NonConsolidatedMember" if basis == "non_consolidated" else ""
    other_scope = "" if suffix else "_NonConsolidatedMember"
    annual, current, prior = (
        "CurrentYearDuration" + suffix,
        "InterimDuration" + suffix,
        "Prior1InterimDuration" + suffix,
    )
    comparative_annual = "Prior1YearDuration" + suffix
    concept = _NONCURRENT_ASSET_PURCHASE
    _, _, archives, select = saved(
        tmp_path,
        monkeypatch,
        standard=standard,
        basis=basis,
        annual_case={
            "deis": {
                "PreviousFiscalYearStartDate": "2024-05-01",
                "PreviousFiscalYearEndDate": "2025-04-30",
            },
            "extra_rows": [
                (concept, annual, "JPY", "-30"),
                (concept, comparative_annual, "JPY", "-22"),
            ],
        },
        deis={"CurrentFiscalYearEndDate": "2027-04-30"},
        extra_rows=[
            (concept, current, "JPY", "-18"),
            (concept, current, "JPY", "-18"),
            (_COMBINED_JGAAP, current, "JPY", "-15"),
            (concept, prior, "JPY", "0"),
            (concept, "InterimDuration" + other_scope, "JPY", "-999"),
            (concept, "InterimInstant" + suffix, "JPY", "-999"),
            ("issuer:PurchaseOfNoncurrentAssetsInvCF", current, "JPY", "-999"),
        ],
    )
    sources = select()["1234"]
    result = read_cash_bridge("1234", sources, archives, basis=basis, cutoff=AT)
    assert result is not None
    assert result["arithmetic_fcf"] == 115
    key = "reported_noncurrent_asset_acquisition_facts"
    assert key not in result
    annual_only = owner.read_annual_cash_research(
        "1234",
        archives,
        doc_id=sources.annual.doc_id,
        submitted_at=sources.annual.submitted_at,
        expected_period=(date(2025, 5, 1), date(2026, 4, 30)),
        basis=basis,
        cutoff=AT,
    )
    interim_only = dict(
        owner.read_selected_interim_research(
            "1234",
            owner.SelectedEdinetResearchReader(archives, sources.interim.doc_id),
            doc_id=sources.interim.doc_id,
            submitted_at=sources.interim.submitted_at,
            expected_period=(date(2026, 5, 1), date(2027, 4, 30)),
            basis=basis,
            cutoff=AT,
        )
    ).get("interim_cash_flow")
    assert annual_only is not None
    assert interim_only is not None
    for period, context, amount in (
        (result["periods"]["annual"], annual, -30),
        (result["periods"]["interim"], current, -18),
        (result["periods"]["comparative_interim"], prior, 0),
        (annual_only["period"], annual, -30),
        (interim_only["period"], current, -18),
    ):
        if standard == "Japan GAAP":
            assert period[key] == [_noncurrent_asset_fact(context, amount)]
        else:
            assert key not in period
    if standard == "Japan GAAP":
        assert annual_only["comparative_annual"][key] == [
            _noncurrent_asset_fact(comparative_annual, -22)
        ]
        assert result["periods"]["interim"]["reported_combined_equipment_facts"] == [
            _combined_equipment_fact(_COMBINED_JGAAP, current, -15)
        ]
    else:
        assert "comparative_annual" not in annual_only


_SOFTWARE = "jppfs_cor:PurchaseOfSoftwareInvCF"


def _software_fact(context, amount):
    return {
        "source_concept": _SOFTWARE,
        "source_context": context,
        "amount_jpy": amount,
        "role": "investing",
        "read_semantics": "reported_named_line_not_total_intangible_or_additive_or_ttm",
    }


def test_actual_8150_named_software_spending_keeps_periods_and_old_cash_bridge(
    tmp_path, monkeypatch
):
    # Actual native source rows; identity, reduced ZIP and clocks below are
    # fixture inputs, not the original archive. FY models the legacy metadata.
    _, _, native = native_edinet_store(tmp_path, monkeypatch)
    originals, filings = [], []
    for doc, submitted in (
        ("S100YCKF", "2026-06-18T09:03:00+09:00"),
        ("S100ZBKS", "2026-11-06T09:08:00+09:00"),
    ):
        fixture = Path(__file__).parents[4] / "fixtures" / "edinet" / (doc + ".tsv")
        raw = csv_archive(
            fixture.read_text(encoding="utf-8-sig").rstrip("\n")
            + "\njpdei_cor:EDINETCodeDEI\t\tFilingDateInstant\t\t\t\t－\t\tE00000"
            + "\njpdei_cor:SecurityCodeDEI\t\tFilingDateInstant\t\t\t\t－\t\t81500"
        )
        item = NativeArchive.from_response(doc, 5, EdinetResponse(AT, raw))
        if doc == "S100YCKF":
            item = NativeArchive(item.metadata.model_copy(update={"received_at_utc": None}), raw)
        originals.append(item)
        filings.append(
            Filing(
                doc_id=doc,
                sha256=item.metadata.sha256,
                submitted_at=datetime.fromisoformat(submitted),
            )
        )
    archives = native.publish(originals)
    sources = CashBridgeSources(annual=filings[0], interim=filings[1])

    def read():
        result = read_cash_bridge("8150", sources, archives, basis="consolidated", cutoff=AT)
        assert result is not None
        return result

    result = read()
    assert set(result["periods"]) == {"annual", "interim", "comparative_interim"}
    # Unknown QName discovery reads the reported labels from the same selected
    # H1 original. These are actual source rows, not an invented taxonomy mapping.
    labels = owner.read_selected_edinet_fields(
        "8150",
        owner.SelectedEdinetResearchReader(archives, sources.interim.doc_id),
        doc_id=sources.interim.doc_id,
        document_type="160",
        submitted_at=sources.interim.submitted_at,
        expected_period=(date(2026, 4, 1), date(2027, 3, 31)),
        basis="consolidated",
        cutoff=AT,
        requests=(),
        pinned_source=sources.interim,
        labels=owner.source_label_requests(
            [
                ["ソフトウエアの取得", "InterimDuration"],
                ["ソフトウエアの取得", "Prior1InterimDuration"],
                ["ソフトウエアの取得", "CurrentYearDuration"],
            ]
        ),
    )
    assert labels is not None
    assert labels["source"]["sha256"] == sources.interim.sha256
    assert labels["fields"] == []
    assert [
        [
            (row["source_concept"], row["raw_value"], row["unit_id"], row["reported_consolidation"])
            for row in match["rows"]
        ]
        for match in labels["label_matches"]
    ] == [
        [(_SOFTWARE, "-63000000", "JPY", "連結")],
        [(_SOFTWARE, "-105000000", "JPY", "連結")],
        [],
    ]
    assert read() == result
    with monkeypatch.context() as old:
        old.setattr(owner, "_SOFTWARE_ACQUISITION_CONCEPT", "issuer:Unobserved")
        baseline = read()
    for key, context, start, end, amount in (
        ("annual", "CurrentYearDuration", "2025-04-01", "2026-03-31", -247_000_000),
        ("interim", "InterimDuration", "2026-04-01", "2026-09-30", -63_000_000),
        ("comparative_interim", "Prior1InterimDuration", "2025-04-01", "2025-09-30", -105_000_000),
    ):
        period = result["periods"][key]
        assert (period["start"], period["end"]) == (start, end)
        assert period.pop("reported_software_acquisition_facts") == [
            _software_fact(context, amount)
        ]
        assert "reported_software_acquisition_amounts" not in period
    assert result == baseline
    assert result["operating_cash_flow"] == 8_564_000_000
    assert result["intangible_acquisitions"] is None
    assert result["arithmetic_fcf"] is None
    assert (
        read_cash_bridge(
            "8150", sources, archives, basis="consolidated", cutoff=AT - timedelta(microseconds=1)
        )
        is None
    )


@pytest.mark.parametrize(
    ("standard", "basis"),
    [("Japan GAAP", "consolidated"), ("Japan GAAP", "non_consolidated"), ("IFRS", "consolidated")],
)
def test_software_observation_does_not_change_acquisition_totals_or_broaden_scope(
    tmp_path, monkeypatch, standard, basis
):
    suffix = "_NonConsolidatedMember" if basis == "non_consolidated" else ""
    other_scope = "" if suffix else "_NonConsolidatedMember"
    _, _, archives, select = saved(
        tmp_path,
        monkeypatch,
        standard=standard,
        basis=basis,
        extra_rows=[
            (_SOFTWARE, "InterimDuration" + suffix, "JPY", "-15"),
            (_SOFTWARE, "InterimDuration" + suffix, "JPY", "-15"),
            (_SOFTWARE, "InterimDuration" + other_scope, "JPY", "-999"),
            (_SOFTWARE, "InterimInstant" + suffix, "JPY", "-999"),
            ("issuer:PurchaseOfSoftwareInvCF", "InterimDuration" + suffix, "JPY", "-999"),
            (_COMBINED_JGAAP, "InterimDuration" + suffix, "JPY", "-17"),
        ],
    )
    result = read_cash_bridge("1234", select()["1234"], archives, basis=basis, cutoff=AT)
    assert result is not None
    assert result["arithmetic_fcf"] == 115
    current = result["periods"]["interim"]
    if standard == "Japan GAAP":
        assert current["reported_software_acquisition_facts"] == [
            _software_fact("InterimDuration" + suffix, -15)
        ]
        assert current["reported_combined_equipment_facts"] == [
            _combined_equipment_fact(_COMBINED_JGAAP, "InterimDuration" + suffix, -17)
        ]
    else:
        assert "reported_software_acquisition_facts" not in current
    assert "reported_software_acquisition_facts" not in result["periods"]["annual"]
    assert "reported_software_acquisition_facts" not in result["periods"]["comparative_interim"]
    assert "reported_software_acquisition_facts" not in result


@pytest.mark.parametrize(
    ("rows", "expected"),
    [
        ([("JPY", "-")], 0),
        ([("JPY", "900")], 900),  # keep the reported sign, never infer a spending magnitude
        ([("JPY", "－")], None),
        ([("JPY", "-9"), ("JPY", "-10")], None),
        ([("JPY", "-9"), ("JPY", "－")], None),
        ([("JPY", "-9"), ("USD", "-9")], None),
    ],
)
def test_software_reported_sign_zero_and_conflicts(tmp_path, monkeypatch, rows, expected):
    _, _, archives, select = saved(
        tmp_path,
        monkeypatch,
        standard="Japan GAAP",
        basis="consolidated",
        extra_rows=[(_SOFTWARE, "InterimDuration", unit, value) for unit, value in rows],
    )
    result = read_cash_bridge("1234", select()["1234"], archives, basis="consolidated", cutoff=AT)
    assert result is not None
    current = result["periods"]["interim"]
    if expected is None:
        assert "reported_software_acquisition_facts" not in current
    else:
        assert current["reported_software_acquisition_facts"] == [
            _software_fact("InterimDuration", expected)
        ]
    assert result["arithmetic_fcf"] == 115


_LEASE = "jppfs_cor:RepaymentsOfLeaseObligationsFinCF"
_FINANCE_LEASE = "jppfs_cor:RepaymentsOfFinanceLeaseObligationsFinCF"
_NCI_DIVIDEND = "jppfs_cor:DividendsPaidToNonControllingInterestsFinCF"
_TREASURY_PURCHASE = "jppfs_cor:PurchaseOfTreasuryStockFinCF"
_TREASURY_DISPOSAL = "jppfs_cor:ProceedsFromDisposalOfTreasuryStockFinCF"
_TREASURY_SALE = "jppfs_cor:ProceedsFromSalesOfTreasuryStockFinCF"
_SHARE_ISSUANCE = "jppfs_cor:ProceedsFromIssuanceOfCommonStockFinCF"
_CASH_DIVIDENDS = "jppfs_cor:CashDividendsPaidFinCF"
_IFRS_LEASE = "jpigp_cor:RepaymentsOfLeaseObligationsFinCFIFRS"
_IFRS_NCI_DIVIDEND = "jpigp_cor:DividendsPaidToNonControllingInterestsFinCFIFRS"
_IFRS_DIVIDENDS = "jpigp_cor:DividendsPaidFinCFIFRS"
_IFRS_SHARE_ISSUANCE = "jpigp_cor:ProceedsFromIssuanceOfSharesFinCFIFRS"
_IFRS_NCI_CONTRIBUTION = "jpigp_cor:CapitalContributionFromNonControllingInterestsFinCFIFRS"


def _financing_fact(concept, context, amount):
    return {
        "source_concept": concept,
        "source_context": context,
        "amount_jpy": amount,
        "role": "financing",
        "read_semantics": "reported_financing_line_not_additive_or_ttm",
    }


@pytest.mark.parametrize(
    ("doc", "ticker", "standard", "basis", "annual", "expected"),
    [
        (
            "S100ZLS0",
            "436A",
            "IFRS",
            "non_consolidated",
            False,
            [
                (_IFRS_LEASE, "InterimDuration_NonConsolidatedMember", -43_822_000),
                (_IFRS_LEASE, "Prior1InterimDuration_NonConsolidatedMember", -31_672_000),
            ],
        ),
        (
            "S100ZPXW",
            "6466",
            "Japan GAAP",
            "consolidated",
            True,
            [(_LEASE, "CurrentYearDuration", -46_656_000)],
        ),
    ],
)
def test_actual_financing_lines_keep_exact_period_contexts(
    doc, ticker, standard, basis, annual, expected
):
    # Source-derived qualified rows and amounts, fixture identity and DEI dates.
    # Neither the reduced synthetic ZIP nor its clock is the actual receipt.
    dates = (
        {"CurrentFiscalYearStartDate": "2025-04-01", "CurrentFiscalYearEndDate": "2026-03-31"}
        if annual
        else {
            "CurrentFiscalYearStartDate": "2026-04-01",
            "CurrentPeriodEndDate": "2026-09-30",
            "PreviousFiscalYearStartDate": "2025-04-01",
            "ComparativePeriodEndDate": "2025-09-30",
        }
    )
    original = _quoted_statement_excerpt(
        doc,
        identity={
            "EDINETCode": "E00000",
            "SecurityCode": ticker + "0",
            "AccountingStandards": standard,
            "WhetherConsolidatedFinancialStatementsArePrepared": "true"
            if basis == "consolidated"
            else "false",
        },
        periods=dates,
    )
    parsed = owner._periods(
        owner.read_csv_zip_rows(original),
        ticker,
        Filing(doc_id=doc, sha256="a" * 64, submitted_at=AT),
        annual=annual,
        basis=basis,
    )
    assert parsed is not None
    assert [owner._period_payload(p)["reported_financing_cash_facts"] for p in parsed[2]] == [
        [_financing_fact(concept, context, amount)] for concept, context, amount in expected
    ]
    if doc == "S100ZPXW":
        facts = owner._period_payload(parsed[2][0])["reported_working_capital_facts"]
        assert (
            _working_capital_fact(_JP_COMBINED_RECEIVABLES, "CurrentYearDuration", 704_748_000)
            in facts
        )
        assert _working_capital_fact(_JP_CONTRACTS, "CurrentYearDuration", -5_654_000) in facts


def test_kamei_source_derived_financing_lines_keep_prior_and_current():
    # S100ZGM8 source-derived amounts already verified in the daily financing
    # tests, now exercised through the research owner with fixture dates/basis.
    raw = body(
        False,
        standard="Japan GAAP",
        basis="consolidated",
        extra_rows=[
            (_FINANCE_LEASE, "Prior1InterimDuration", "JPY", "-2029000000"),
            (_FINANCE_LEASE, "InterimDuration", "JPY", "-2470000000"),
            (_NCI_DIVIDEND, "InterimDuration", "JPY", "-99000000"),
        ],
    )
    parsed = owner._periods(
        owner.read_csv_zip_rows(raw),
        "1234",
        Filing(doc_id="S100ZGM8", sha256="a" * 64, submitted_at=AT),
        annual=False,
        basis="consolidated",
    )
    assert parsed is not None
    current, prior = (owner._period_payload(p) for p in parsed[2])
    assert current["reported_financing_cash_facts"] == [
        _financing_fact(_FINANCE_LEASE, "InterimDuration", -2_470_000_000),
        _financing_fact(_NCI_DIVIDEND, "InterimDuration", -99_000_000),
    ]
    assert prior["reported_financing_cash_facts"] == [
        _financing_fact(_FINANCE_LEASE, "Prior1InterimDuration", -2_029_000_000)
    ]


@pytest.mark.parametrize(
    ("standard", "basis"),
    [
        ("Japan GAAP", "consolidated"),
        ("Japan GAAP", "non_consolidated"),
        ("IFRS", "consolidated"),
        ("IFRS", "non_consolidated"),
    ],
)
def test_financing_comparison_does_not_change_old_cash_bridge_or_combine_aliases(
    tmp_path, monkeypatch, standard, basis
):
    suffix = "_NonConsolidatedMember" if basis == "non_consolidated" else ""
    other_scope = "" if suffix else "_NonConsolidatedMember"
    lease, nci = (
        (_LEASE, _NCI_DIVIDEND) if standard == "Japan GAAP" else (_IFRS_LEASE, _IFRS_NCI_DIVIDEND)
    )
    current = "InterimDuration" + suffix
    prior = "Prior1InterimDuration" + suffix
    year = "CurrentYearDuration" + suffix
    # Dividend cash amounts follow 6678's FY26/H1 statements. TOA (S100YFVG)
    # reports both treasury sales and new issuance in CurrentYearDuration, JPY.
    # Other amounts, dates, scope and currency contrasts are synthetic.
    _, _, archives, select = saved(
        tmp_path,
        monkeypatch,
        standard=standard,
        basis=basis,
        annual_case={
            "extra_rows": [
                (lease, year, "JPY", "-42"),
                (_TREASURY_PURCHASE, year, "JPY", "-100"),
                (_TREASURY_SALE, year, "JPY", "5984000000"),
                (_SHARE_ISSUANCE, year, "JPY", "897000000"),
                (_CASH_DIVIDENDS, year, "JPY", "-471069000"),
                (_IFRS_DIVIDENDS, year, "JPY", "-420"),
                (_IFRS_SHARE_ISSUANCE, year, "JPY", "0"),
                (_IFRS_NCI_CONTRIBUTION, year, "JPY", "18"),
            ]
        },
        extra_rows=[
            (lease, current, "JPY", "-31"),
            (lease, current, "JPY", "-31"),
            (_FINANCE_LEASE, current, "JPY", "-26"),
            (lease, prior, "JPY", "-19"),
            (nci, current, "JPY", "-4"),
            (lease, "InterimDuration" + other_scope, "JPY", "-99"),
            (lease, "InterimInstant" + suffix, "JPY", "-99"),
            ("issuer:RepaymentsOfLeaseObligationsFinCF", current, "JPY", "-99"),
            (_IFRS_LEASE if standard == "Japan GAAP" else _LEASE, current, "JPY", "-99"),
            (_TREASURY_PURCHASE, current, "JPY", "-12"),
            (_TREASURY_DISPOSAL, current, "JPY", "9"),
            (_TREASURY_DISPOSAL, prior, "JPY", "0"),
            (_TREASURY_SALE, current, "JPY", "8"),
            (_SHARE_ISSUANCE, current, "JPY", "7"),
            (_SHARE_ISSUANCE, current, "JPY", "7"),
            (_SHARE_ISSUANCE, prior, "JPY", "0"),
            (_TREASURY_SALE, prior, "JPY", "3"),
            (_TREASURY_SALE, prior, "USD", "3"),
            (_SHARE_ISSUANCE, "InterimDuration" + other_scope, "JPY", "99"),
            (_TREASURY_SALE, "InterimInstant" + suffix, "JPY", "99"),
            ("issuer:ProceedsFromIssuanceOfCommonStockFinCF", current, "JPY", "99"),
            (_TREASURY_PURCHASE, prior, "JPY", "－"),
            (_CASH_DIVIDENDS, current, "JPY", "-858908000"),
            (_CASH_DIVIDENDS, prior, "JPY", "-470616000"),
            (_CASH_DIVIDENDS, "InterimDuration" + other_scope, "JPY", "-99"),
            (_CASH_DIVIDENDS, "InterimInstant" + suffix, "JPY", "-99"),
            ("issuer:CashDividendsPaidFinCF", current, "JPY", "-99"),
            (_IFRS_DIVIDENDS, current, "JPY", "-210147000000"),
            (_IFRS_DIVIDENDS, prior, "JPY", "-209026000000"),
            (_IFRS_DIVIDENDS, "InterimDuration" + other_scope, "JPY", "-99"),
            (_IFRS_DIVIDENDS, "InterimInstant" + suffix, "JPY", "-99"),
            ("issuer:DividendsPaidFinCFIFRS", current, "JPY", "-99"),
            # 9434 selected consolidated interim original, with opposite-scope controls.
            (_IFRS_SHARE_ISSUANCE, current, "JPY", "12840000000"),
            (_IFRS_SHARE_ISSUANCE, prior, "JPY", "18770000000"),
            (_IFRS_NCI_CONTRIBUTION, current, "JPY", "16885000000"),
            (_IFRS_NCI_CONTRIBUTION, prior, "JPY", "53591000000"),
            (_IFRS_SHARE_ISSUANCE, "InterimDuration" + other_scope, "JPY", "99"),
            (_IFRS_NCI_CONTRIBUTION, "InterimInstant" + suffix, "JPY", "99"),
            ("issuer:ProceedsFromIssuanceOfSharesFinCFIFRS", current, "JPY", "99"),
            (_TREASURY_PURCHASE, "InterimDuration" + other_scope, "JPY", "-99"),
            (_TREASURY_PURCHASE, "InterimInstant" + suffix, "JPY", "-99"),
            ("issuer:PurchaseOfTreasuryStockFinCF", current, "JPY", "-99"),
        ],
    )
    sources = select()["1234"]

    def read():
        got = read_cash_bridge("1234", sources, archives, basis=basis, cutoff=AT)
        assert got is not None
        return got

    result = read()
    with monkeypatch.context() as old:
        old.setattr(owner, "reported_financing_cash_concepts", lambda *args, **kwargs: ())
        baseline = read()
    periods = result["periods"]
    expected = [_financing_fact(lease, current, -31)]
    if standard == "Japan GAAP":
        expected.append(_financing_fact(_FINANCE_LEASE, current, -26))
    if basis == "consolidated":
        expected.append(_financing_fact(nci, current, -4))
    expected_prior = [_financing_fact(lease, prior, -19)]
    if standard == "Japan GAAP":
        expected.extend(
            [
                _financing_fact(_TREASURY_PURCHASE, current, -12),
                _financing_fact(_TREASURY_DISPOSAL, current, 9),
                _financing_fact(_TREASURY_SALE, current, 8),
                _financing_fact(_SHARE_ISSUANCE, current, 7),
                _financing_fact(_CASH_DIVIDENDS, current, -858_908_000),
            ]
        )
        expected_prior.extend(
            [
                _financing_fact(_TREASURY_DISPOSAL, prior, 0),
                _financing_fact(_SHARE_ISSUANCE, prior, 0),
                _financing_fact(_CASH_DIVIDENDS, prior, -470_616_000),
            ]
        )
    else:
        expected.append(_financing_fact(_IFRS_DIVIDENDS, current, -210_147_000_000))
        expected_prior.append(_financing_fact(_IFRS_DIVIDENDS, prior, -209_026_000_000))
        expected.append(_financing_fact(_IFRS_SHARE_ISSUANCE, current, 12_840_000_000))
        expected_prior.append(_financing_fact(_IFRS_SHARE_ISSUANCE, prior, 18_770_000_000))
        if basis == "consolidated":
            expected.append(_financing_fact(_IFRS_NCI_CONTRIBUTION, current, 16_885_000_000))
            expected_prior.append(_financing_fact(_IFRS_NCI_CONTRIBUTION, prior, 53_591_000_000))
    assert periods["interim"].pop("reported_financing_cash_facts") == expected
    assert periods["comparative_interim"].pop("reported_financing_cash_facts") == expected_prior
    if standard == "IFRS" and basis == "non_consolidated":
        assert "reported_financing_cash_facts" not in periods["annual"]
    else:
        expected_annual = [_financing_fact(lease, year, -42)]
        if standard == "Japan GAAP":
            expected_annual.extend(
                [
                    _financing_fact(_TREASURY_PURCHASE, year, -100),
                    _financing_fact(_TREASURY_SALE, year, 5_984_000_000),
                    _financing_fact(_SHARE_ISSUANCE, year, 897_000_000),
                    _financing_fact(_CASH_DIVIDENDS, year, -471_069_000),
                ]
            )
        else:
            expected_annual.append(_financing_fact(_IFRS_DIVIDENDS, year, -420))
            expected_annual.append(_financing_fact(_IFRS_SHARE_ISSUANCE, year, 0))
            expected_annual.append(_financing_fact(_IFRS_NCI_CONTRIBUTION, year, 18))
        assert periods["annual"].pop("reported_financing_cash_facts") == expected_annual
    assert result == baseline
    assert result["arithmetic_fcf"] == 115


@pytest.mark.parametrize(
    ("standard", "concept", "nci"),
    [
        ("Japan GAAP", _LEASE, _NCI_DIVIDEND),
        ("IFRS", _IFRS_DIVIDENDS, _IFRS_NCI_DIVIDEND),
        ("IFRS", _IFRS_SHARE_ISSUANCE, _IFRS_NCI_DIVIDEND),
        ("IFRS", _IFRS_NCI_CONTRIBUTION, _IFRS_NCI_DIVIDEND),
    ],
)
@pytest.mark.parametrize(
    ("rows", "expected"),
    [
        ([("JPY", "-")], 0),
        ([("JPY", "－")], None),
        ([("JPY", "-9"), ("JPY", "-10")], None),
        ([("JPY", "-9"), ("USD", "-9")], None),
        ([("JPY", "10")], 10),
        ([("JPY", "-10")], -10),
    ],
)
def test_financing_reported_sign_zero_and_exact_fact_conflict(
    tmp_path, monkeypatch, standard, concept, nci, rows, expected
):
    _, _, archives, select = saved(
        tmp_path,
        monkeypatch,
        standard=standard,
        basis="consolidated",
        extra_rows=[
            *[(concept, "InterimDuration", unit, value) for unit, value in rows],
            (nci, "InterimDuration", "JPY", "-99"),
        ],
    )
    result = read_cash_bridge("1234", select()["1234"], archives, basis="consolidated", cutoff=AT)
    assert result is not None
    facts = result["periods"]["interim"]["reported_financing_cash_facts"]
    assert facts == (
        [] if expected is None else [_financing_fact(concept, "InterimDuration", expected)]
    ) + [_financing_fact(nci, "InterimDuration", -99)]
    assert result["arithmetic_fcf"] == 115


_SBC = "jppfs_cor:ShareBasedCompensationExpensesOpeCF"
_SBC_LABEL = "株式報酬費用、営業活動によるキャッシュ・フロー"
_IFRS_SBC = "jpigp_cor:ShareBasedPaymentExpensesOpeCFIFRS"


def _sbc_fact(context, amount, *, concept=_SBC):
    return {
        "source_concept": concept,
        "source_context": context,
        "amount_jpy": amount,
        "role": "operating",
        "read_semantics": "reported_noncash_operating_adjustment_not_cash_outflow_or_ttm",
    }


@pytest.mark.parametrize("end", ["2027-04-30", "2026-10-31"])
def test_interim_only_research_keeps_current_facts_without_a_comparable_period(
    tmp_path, monkeypatch, capsys, end
):
    # No annual original or prior comparable dates: a first consolidated
    # period is still an independently useful current observation.
    store, lists, native = native_edinet_store(tmp_path, monkeypatch)
    start = "2026-05-01"
    raw = body(
        False,
        standard="Japan GAAP",
        basis="consolidated",
        deis={
            "CurrentFiscalYearEndDate": "2027-04-30",
            "TypeOfCurrentPeriod": "HY",
            "PreviousFiscalYearStartDate": "",
            "ComparativePeriodEndDate": "",
        },
        extra_rows=[
            (_SBC, "InterimDuration", "JPY", "43000000"),
            (_SBC, "Prior1InterimDuration", "JPY", "34000000"),
            (_LEASE, "InterimDuration", "JPY", "-220"),
            (_NCI_DIVIDEND, "InterimDuration", "JPY", "－"),
            ("jppfs_cor:CashAndDeposits", "InterimInstant", "JPY", "1000"),
            ("jppfs_cor:CashAndCashEquivalents", "InterimInstant", "JPY", "200"),
        ],
    )
    item = NativeArchive.from_response(H, 5, EdinetResponse(AT, raw))
    archives = native.publish((item,))
    snapshot = retain_edinet_input(store, lists.freeze(False), archives, selected_at=AT)
    financial = GeneratedModel(
        model_id="company_financials",
        subject="1234",
        calculation_revision="retained-interim-fixture",
        payload={
            "financial": {
                "consolidation_basis": "non_consolidated",  # Not the selected EDINET scope.
                "edinet_document_type": "160",
                "edinet_source_doc_id": H,
                "edinet_source_submit_datetime": "2026-12-05 15:00",
                "edinet_reported_flows": {
                    "source_doc_id": H,
                    "period_kind": "interim",
                    "consolidation_basis": "consolidated",
                    "filing_fiscal_period": {"start": start, "end": end},
                    "amounts": {"operating_cash_flow": 70},
                },
            }
        },
    )
    g = generation()
    g = g.model_copy(
        update={
            "as_of": AT.date(),
            "evaluation_time": AT,
            "inputs": {**g.inputs, "edinet": snapshot},
            "subject_plan": fixture_plan((financial,)),
            "models": (financial,),
        }
    )
    db = tmp_path / "runs.sqlite"
    publish_generation(g, path=db)
    reads, decodes = [], []
    get, decode = store.get_bytes, owner.read_csv_zip_rows

    def tracked(key):
        if key.endswith(".zip"):
            reads.append(key)
        return get(key)

    def tracked_decode(raw):
        decodes.append(raw)
        return decode(raw)

    monkeypatch.setattr(store, "get_bytes", tracked)
    monkeypatch.setattr(owner, "read_csv_zip_rows", tracked_decode)
    monkeypatch.setattr("baibai_engine.storage.objects.r2.Boto3R2Store", lambda **_: store)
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
    db_before = db.read_bytes()
    assert main(args) == 0
    before = json.loads(capsys.readouterr().out)
    assert reads == decodes == []
    assert main([*args, "--edinet-cash-flow"]) == 0
    after = json.loads(capsys.readouterr().out)
    supplemental = after.pop("reported_edinet_interim_cash_flow")
    assert after == {**before, "supplemental_edinet_cash_flow": None}
    assert len(reads) == len(decodes) == 1
    assert reads[0].endswith(item.metadata.sha256 + ".zip")
    assert supplemental["source"] == {
        **item.metadata.model_dump(mode="json"),
        "submitted_at": "2026-12-05T15:00:00+09:00",
    }
    assert supplemental["source_selection_at"] == AT.isoformat()
    assert supplemental["consolidation_basis"] == "consolidated"
    assert supplemental["read_semantics"] == "reported_interim_period_not_ttm_or_distributable_cash"
    assert supplemental["period"] == {
        "start": start,
        "end": "2026-10-31",
        "context": "InterimDuration",
        "reported_share_based_compensation_facts": [_sbc_fact("InterimDuration", 43_000_000)],
        "reported_financing_cash_facts": [_financing_fact(_LEASE, "InterimDuration", -220)],
    }
    assert supplemental["reported_cash_balance_evidence"]["measurement_date"] == "2026-10-31"
    assert [f["amount_jpy"] for f in supplemental["reported_cash_balance_evidence"]["facts"]] == [
        1000,
        200,
    ]
    assert "arithmetic_fcf" not in supplemental
    assert "ttm_start" not in supplemental
    assert "comparative_interim" not in supplemental
    raw_args = ["--edinet-source-field", _SBC, "InterimDuration"]
    reads.clear()
    decodes.clear()
    assert main([*args, *raw_args]) == 0
    raw_only = json.loads(capsys.readouterr().out)
    fields = raw_only.pop("reported_edinet_source_fields")
    assert raw_only == before
    assert fields["filing_fiscal_period"] == {"start": start, "end": end}
    assert fields["reported_current_period_end"] == "2026-10-31"
    assert fields["fields"][0]["rows"][0]["raw_value"] == "43000000"
    assert len(reads) == len(decodes) == 1
    reads.clear()
    decodes.clear()
    assert main([*args, *raw_args, "--edinet-cash-flow"]) == 0
    both = json.loads(capsys.readouterr().out)
    assert both.pop("reported_edinet_source_fields") == fields
    assert both.pop("reported_edinet_interim_cash_flow") == supplemental
    assert both == after
    assert len(reads) == len(decodes) == 1
    assert db.read_bytes() == db_before


@pytest.mark.parametrize(
    ("metadata_end", "deis", "document_type", "accepted"),
    [
        ("2026-09-30", {}, "160", True),
        ("2027-03-31", {}, "160", True),
        ("2026-09-29", {}, "160", False),
        ("2026-09-30", {"TypeOfCurrentPeriod": ""}, "160", False),
        ("2026-09-30", {"TypeOfCurrentPeriod": "FY"}, "160", False),
        ("2026-09-30", {"TypeOfCurrentPeriod": None}, "160", False),
        ("2026-09-30", {"CurrentPeriodEndDate": ""}, "160", False),
        ("2026-09-30", {"CurrentPeriodEndDate": "20260930"}, "160", False),
        ("2026-09-30", {"CurrentPeriodEndDate": "2026-09-29"}, "160", False),
        ("2026-09-30", {"CurrentFiscalYearEndDate": ""}, "160", False),
        ("2026-09-30", {"CurrentFiscalYearEndDate": "2026-09-30"}, "160", False),
        ("2026-09-30", {"CurrentFiscalYearStartDate": "2026-04-02"}, "160", False),
        ("2026-09-30", {"AmendmentFlag": "true"}, "160", False),
        ("2026-09-30", {"TypeOfCurrentPeriod": "FY"}, "120", False),
        ("2026-12-07", {"CurrentPeriodEndDate": "2026-12-07"}, "160", False),
    ],
)
def test_actual_interim_metadata_endpoint_keeps_same_reported_eps_cells(
    tmp_path, monkeypatch, metadata_end, deis, document_type, accepted
):
    # Retained 6370 S100ZCPQ reported dates and EPS values, reduced fixture
    # archive, filing selection and clocks are synthetic. Do not sum or use
    # these per-share amounts as the L2 annual earnings denominator.
    _, _, native = native_edinet_store(tmp_path, monkeypatch)
    continuing = "jpigp_cor:ContinuingOperationsBasicEarningsLossPerShareIFRS"
    discontinued = "jpigp_cor:DiscontinuedOperationsBasicEarningsLossPerShareIFRS"
    values = (
        (continuing, "InterimDuration", "34.65"),
        (continuing, "Prior1InterimDuration", "161.02"),
        (discontinued, "InterimDuration", "34.06"),
        (discontinued, "Prior1InterimDuration", "-5.12"),
    )
    fields = {
        "SecurityCode": "63700",
        "EDINETCode": "E01573",
        "CurrentFiscalYearStartDate": "2026-04-01",
        "CurrentFiscalYearEndDate": "2027-03-31",
        "CurrentPeriodEndDate": "2026-09-30",
        "TypeOfCurrentPeriod": "HY",
        "AmendmentFlag": "false",
        **deis,
    }
    raw = body(
        False,
        standard="IFRS",
        basis="consolidated",
        deis={key: value for key, value in fields.items() if value is not None},
        extra_rows=[
            (concept, context, "JPYPerShares", value) for concept, context, value in values
        ],
    )
    item = NativeArchive.from_response(H, 5, EdinetResponse(AT, raw))
    archives = native.publish((item,))
    result = owner.read_selected_edinet_fields(
        "6370",
        owner.SelectedEdinetResearchReader(archives, H),
        doc_id=H,
        document_type=document_type,
        submitted_at=AT - timedelta(days=5),
        expected_period=(date(2026, 4, 1), date.fromisoformat(metadata_end)),
        basis="consolidated",
        cutoff=AT,
        requests=tuple((concept, context) for concept, context, _ in values),
        pinned_source=Filing(
            doc_id=H, sha256=item.metadata.sha256, submitted_at=AT - timedelta(days=5)
        ),
    )
    if not accepted:
        assert result is None
        return
    assert result is not None
    assert result["filing_fiscal_period"] == {"start": "2026-04-01", "end": metadata_end}
    assert result["reported_current_period_end"] == "2026-09-30"
    assert [field["rows"] for field in result["fields"]] == [
        [{"raw_value": value, "unit_id": "JPYPerShares"}] for _, _, value in values
    ]


def test_actual_selected_correction_reads_only_amended_cash_cells(tmp_path, monkeypatch, capsys):
    # 2501 reported H1 values in the original JPX release and corrected
    # S100ZBHM Type5. Reduced source ZIPs, selection/receipt clocks and the
    # old-only sentinel are synthetic, not a reconstructed prior statement.
    store, lists, native = native_edinet_store(tmp_path, monkeypatch)
    original, correction = "S100YVC0", "S100ZBHM"
    deposit = "jpigp_cor:PaymentsIntoTimeDepositsInvCFIFRS"
    investing = "jpigp_cor:NetCashProvidedByUsedInInvestingActivitiesIFRS"
    cash = "jpigp_cor:CashAndCashEquivalentsIFRS"
    old_only = "jpigp_cor:ProceedsFromWithdrawalOfTimeDepositsInvCFIFRS"
    label = "定期預金の預入による支出"
    selected_values = (
        (deposit, "InterimDuration", "-15129000000"),
        (investing, "InterimDuration", "253603000000"),
        (cash, "InterimInstant", "217083000000"),
    )
    identity = {
        "SecurityCode": "25010",
        "EDINETCode": "E00393",
        "CurrentFiscalYearStartDate": "2026-01-01",
        "CurrentFiscalYearEndDate": "2026-12-31",
        "CurrentPeriodEndDate": "2026-06-30",
        "TypeOfCurrentPeriod": "HY",
    }
    previous = NativeArchive.from_response(
        original,
        5,
        EdinetResponse(
            AT,
            body(
                False,
                standard="IFRS",
                basis="consolidated",
                deis={**identity, "AmendmentFlag": "false"},
                extra_rows=[
                    (deposit, "InterimDuration", "JPY", "-155129000000"),
                    (investing, "InterimDuration", "JPY", "113603000000"),
                    (cash, "InterimInstant", "JPY", "77083000000"),
                    (old_only, "InterimDuration", "JPY", "42"),
                ],
            ),
        ),
    )
    amended = NativeArchive.from_response(
        correction,
        5,
        EdinetResponse(
            AT,
            body(
                False,
                standard="IFRS",
                basis="consolidated",
                deis={
                    **identity,
                    "AmendmentFlag": "true",
                    "IdentificationOfDocumentSubjectToAmendment": original,
                    "ReportAmendmentFlag": "true",
                    "XBRLAmendmentFlag": "false",
                },
                extra_rows=[
                    (concept, context, "JPY", value) for concept, context, value in selected_values
                ],
                item_labels={deposit: label},
            ),
        ),
    )
    archives = native.publish((previous, amended))
    snapshot = retain_edinet_input(store, lists.freeze(False), archives, selected_at=AT)
    financial = GeneratedModel(
        model_id="company_financials",
        subject="2501",
        calculation_revision="correction-fixture",
        payload={
            "financial": {
                "consolidation_basis": "consolidated",
                "edinet_document_type": "170",
                "edinet_source_doc_id": correction,
                "edinet_source_submit_datetime": "2026-11-04 16:30",
                "edinet_source_period_start": "2026-01-01",
                "edinet_source_period_end": "2026-12-31",
                "edinet_reported_flows": {
                    "source_doc_id": correction,
                    "period_kind": "interim",
                    "consolidation_basis": "consolidated",
                    "filing_fiscal_period": {"start": "2026-01-01", "end": "2026-12-31"},
                    "amounts": {"operating_cash_flow": 3_412_000_000},
                },
            }
        },
    )
    g = generation().model_copy(
        update={
            "as_of": AT.date(),
            "evaluation_time": AT,
            "inputs": {**generation().inputs, "edinet": snapshot},
            "subject_plan": fixture_plan((financial,)),
            "models": (financial,),
        }
    )
    db = tmp_path / "runs.sqlite"
    publish_generation(g, path=db)
    db_before = db.read_bytes()
    reads, decodes = [], []
    get, decode = store.get_bytes, owner.read_csv_zip_rows

    def tracked(key):
        if key.endswith(".zip"):
            reads.append(key)
        return get(key)

    def tracked_decode(raw):
        decodes.append(raw)
        return decode(raw)

    monkeypatch.setattr(store, "get_bytes", tracked)
    monkeypatch.setattr(owner, "read_csv_zip_rows", tracked_decode)
    monkeypatch.setattr("baibai_engine.storage.objects.r2.Boto3R2Store", lambda **_: store)
    args = [
        "opportunity",
        "evidence",
        "--market",
        "JP",
        "--subject",
        "2501",
        "--model",
        "company_financials",
        "--generation-id",
        g.generation_id,
        "--runs-path",
        str(db),
    ]
    assert main(args) == 0
    before = json.loads(capsys.readouterr().out)
    assert main([*args, "--edinet-cash-flow"]) == 0
    cash_only = json.loads(capsys.readouterr().out)
    assert cash_only["supplemental_edinet_cash_flow"] is None
    assert cash_only["edinet_cash_flow_unavailable"] == "no_eligible_retained_source_pair"
    assert reads == decodes == []
    raw_args = [
        item
        for concept, context, _ in (*selected_values, (old_only, "InterimDuration", ""))
        for item in ("--edinet-source-field", concept, context)
    ] + ["--edinet-source-label", label, "InterimDuration"]
    assert main([*args, *raw_args]) == 0
    raw = json.loads(capsys.readouterr().out)
    fields = raw.pop("reported_edinet_source_fields")
    assert raw == before
    assert fields["document_type"] == "170"
    assert fields["reported_amendment_target_doc_id"] == original
    assert fields["source"]["doc_id"] == correction
    assert fields["source"]["sha256"] == amended.metadata.sha256
    assert fields["reported_current_period_end"] == "2026-06-30"
    assert fields["fields"] == [
        {
            "source_concept": concept,
            "source_context": context,
            "rows": [
                {
                    "raw_value": value,
                    "unit_id": "JPY",
                    "item_label": label if concept == deposit else "",
                }
            ],
        }
        for concept, context, value in selected_values
    ] + [{"source_concept": old_only, "source_context": "InterimDuration", "rows": []}]
    assert fields["label_matches"][0]["rows"] == [
        {"source_concept": deposit, **fields["fields"][0]["rows"][0]}
    ]
    assert len(reads) == len(decodes) == 1
    assert reads[0].endswith(amended.metadata.sha256 + ".zip")
    reads.clear()
    decodes.clear()
    assert main([*args, *raw_args, "--edinet-cash-flow", "--edinet-source-prior-annual"]) == 0
    combined = json.loads(capsys.readouterr().out)
    assert combined.pop("reported_edinet_source_fields") == fields
    assert combined.pop("reported_edinet_prior_annual_source_fields") is None
    assert (
        combined.pop("edinet_prior_annual_source_fields_unavailable")
        == "no_eligible_retained_source_pair"
    )
    assert combined == cash_only
    assert len(reads) == len(decodes) == 1
    assert reads[0].endswith(amended.metadata.sha256 + ".zip")
    assert db.read_bytes() == db_before


@pytest.mark.parametrize(
    ("document_type", "overrides", "request_mode", "accepted"),
    [
        ("170", {}, "fields", True),
        ("130", {}, "fields", True),
        ("170", {"ReportAmendmentFlag": "false", "XBRLAmendmentFlag": "true"}, "labels", True),
        ("170", {"AmendmentFlag": "false"}, "fields", False),
        ("170", {"AmendmentFlag": ""}, "fields", False),
        ("170", {"ReportAmendmentFlag": "false"}, "fields", False),
        ("170", {"XBRLAmendmentFlag": "true"}, "fields", False),
        ("170", {"ReportAmendmentFlag": ""}, "fields", False),
        ("170", {"IdentificationOfDocumentSubjectToAmendment": ""}, "fields", False),
        ("170", {"IdentificationOfDocumentSubjectToAmendment": "invalid"}, "fields", False),
        ("170", {"IdentificationOfDocumentSubjectToAmendment": H}, "fields", False),
        ("170", {"TypeOfCurrentPeriod": ""}, "fields", False),
        ("170", {"CurrentPeriodEndDate": ""}, "fields", False),
        ("170", {"CurrentPeriodEndDate": "20261031"}, "fields", False),
        ("130", {"TypeOfCurrentPeriod": "HY"}, "fields", False),
        ("170", {}, "none", False),
        ("170", {}, "pinned", False),
        ("160", {}, "fields", False),
    ],
)
def test_named_correction_requires_explicit_original_amendment_identity(
    tmp_path, monkeypatch, document_type, overrides, request_mode, accepted
):
    _, _, native = native_edinet_store(tmp_path, monkeypatch)
    annual = document_type == "130"
    start, end = ("2025-05-01", "2026-04-30") if annual else ("2026-05-01", "2027-04-30")
    period_end = end if annual else "2026-10-31"
    raw = body(
        annual,
        standard="IFRS",
        basis="consolidated",
        deis={
            "CurrentFiscalYearEndDate": end,
            "CurrentPeriodEndDate": period_end,
            "TypeOfCurrentPeriod": "FY" if annual else "HY",
            "AmendmentFlag": "true",
            "IdentificationOfDocumentSubjectToAmendment": FY,
            "ReportAmendmentFlag": "true",
            "XBRLAmendmentFlag": "false",
            **overrides,
        },
    )
    item = NativeArchive.from_response(H, 5, EdinetResponse(AT, raw))
    archives = native.publish((item,))
    submitted = AT - timedelta(days=5)
    context = "CurrentYearDuration" if annual else "InterimDuration"
    result = owner.read_selected_edinet_fields(
        "1234",
        owner.SelectedEdinetResearchReader(archives, H),
        doc_id=H,
        document_type=document_type,
        submitted_at=submitted,
        expected_period=(date.fromisoformat(start), date.fromisoformat(end)),
        basis="consolidated",
        cutoff=AT,
        requests=(("jpigp_cor:NetCashProvidedByUsedInOperatingActivitiesIFRS", context),)
        if request_mode in {"fields", "pinned"}
        else (),
        labels=(("営業活動", context),) if request_mode == "labels" else (),
        pinned_source=Filing(doc_id=H, sha256=item.metadata.sha256, submitted_at=submitted)
        if request_mode == "pinned"
        else None,
    )
    assert (result is not None) is accepted
    if result is not None:
        assert result["reported_amendment_target_doc_id"] == FY
        assert result["document_type"] == document_type


@pytest.mark.parametrize(
    "case",
    [
        "wrong_scope",
        "missing_end",
        "annual_end",
        "wrong_period",
        "amended",
        "future_receipt",
        "before_submission",
    ],
)
def test_interim_only_research_requires_selected_current_source_scope(tmp_path, monkeypatch, case):
    _, _, native = native_edinet_store(tmp_path, monkeypatch)
    raw = body(
        False,
        standard="Japan GAAP",
        basis="consolidated",
        deis={
            "CurrentFiscalYearEndDate": "2027-04-30",
            "TypeOfCurrentPeriod": "FY" if case == "wrong_period" else "HY",
            "CurrentPeriodEndDate": ""
            if case == "missing_end"
            else "2027-04-30"
            if case == "annual_end"
            else "2026-10-31",
            "AmendmentFlag": "true" if case == "amended" else "false",
        },
    )
    receipt_at = (
        AT + timedelta(days=1)
        if case == "future_receipt"
        else AT - timedelta(days=10)
        if case == "before_submission"
        else AT
    )
    item = NativeArchive.from_response(H, 5, EdinetResponse(receipt_at, raw))
    archives = native.publish((item,))
    reader = owner.SelectedEdinetResearchReader(archives, H)
    assert not tuple(
        owner.read_selected_interim_research(
            "1234",
            reader,
            doc_id=H,
            submitted_at=AT - timedelta(days=5),
            expected_period=(date(2026, 5, 1), date(2027, 4, 30)),
            basis="non_consolidated" if case == "wrong_scope" else "consolidated",
            cutoff=AT,
        )
    )


def test_shinobu_reported_share_compensation_keeps_each_period_without_changing_fcf(
    tmp_path, monkeypatch
):
    # The four SBC rows, labels, filing identity and periods are from the
    # retained type=5 sources documented in tests/fixtures/edinet/README.md.
    # Core CFO/capex amounts and the reduced ZIP receipt clock are synthetic.
    _, _, native = native_edinet_store(tmp_path, monkeypatch)
    identity = {"EDINETCode": "E00473", "SecurityCode": "29030"}
    originals, sources = [], []
    for doc, annual, submitted, dates, amounts in (
        (
            "S100YE21",
            True,
            datetime.fromisoformat("2026-06-18T14:58:00+09:00"),
            {
                "CurrentFiscalYearStartDate": "2025-04-01",
                "CurrentFiscalYearEndDate": "2026-03-31",
                "PreviousFiscalYearStartDate": "2024-04-01",
                "PreviousFiscalYearEndDate": "2025-03-31",
            },
            [("CurrentYearDuration", 78_000_000), ("Prior1YearDuration", 48_000_000)],
        ),
        (
            "S100ZCH2",
            False,
            datetime.fromisoformat("2026-11-06T14:15:00+09:00"),
            {
                "CurrentFiscalYearStartDate": "2026-04-01",
                "CurrentFiscalYearEndDate": "2027-03-31",
                "CurrentPeriodEndDate": "2026-09-30",
                "PreviousFiscalYearStartDate": "2025-04-01",
                "ComparativePeriodEndDate": "2025-09-30",
            },
            [("InterimDuration", 43_000_000), ("Prior1InterimDuration", 34_000_000)],
        ),
    ):
        raw = body(
            annual,
            standard="Japan GAAP",
            basis="consolidated",
            deis={**identity, **dates},
            extra_rows=[(_SBC, context, "JPY", str(amount)) for context, amount in amounts],
            item_labels={_SBC: _SBC_LABEL},
        )
        original = NativeArchive.from_response(doc, 5, EdinetResponse(AT, raw))
        originals.append(original)
        sources.append(Filing(doc_id=doc, sha256=original.metadata.sha256, submitted_at=submitted))
    archives = native.publish(originals)
    bridge_sources = CashBridgeSources(annual=sources[0], interim=sources[1])

    def pair():
        return read_cash_bridge("2903", bridge_sources, archives, basis="consolidated", cutoff=AT)

    def annual():
        return owner.read_annual_cash_research(
            "2903",
            archives,
            doc_id=sources[0].doc_id,
            submitted_at=sources[0].submitted_at,
            expected_period=(date(2025, 4, 1), date(2026, 3, 31)),
            basis="consolidated",
            cutoff=AT,
        )

    result, annual_result = pair(), annual()
    assert result is not None
    assert annual_result is not None
    key = "reported_share_based_compensation_facts"
    for period, context, amount in (
        ("annual", "CurrentYearDuration", 78_000_000),
        ("interim", "InterimDuration", 43_000_000),
        ("comparative_interim", "Prior1InterimDuration", 34_000_000),
    ):
        assert result["periods"][period].pop(key) == [_sbc_fact(context, amount)]
    assert annual_result["period"].pop(key) == [_sbc_fact("CurrentYearDuration", 78_000_000)]
    prior = annual_result.pop("comparative_annual")
    assert prior[key] == [_sbc_fact("Prior1YearDuration", 48_000_000)]
    assert (prior["start"], prior["end"]) == ("2024-04-01", "2025-03-31")
    assert all(value is None for value in prior["amounts"].values())
    with monkeypatch.context() as baseline:
        baseline.setitem(owner._SHARE_BASED_COMPENSATION_CONCEPTS, "Japan GAAP", "jppfs_cor:Absent")
        assert result == pair()
        assert annual_result == annual()
    assert result["arithmetic_fcf"] == 115
    assert all(fact["source_concept"] != _SBC for fact in result["reported_cash_ttm_evidence"])


@pytest.mark.parametrize(
    ("standard", "basis", "concept", "cells", "expected"),
    [
        ("Japan GAAP", "consolidated", _SBC, [("JPY", "0")], 0),
        ("Japan GAAP", "non_consolidated", _SBC, [("JPY", "-3"), ("JPY", "-3")], -3),
        ("Japan GAAP", "consolidated", _SBC, [("JPY", "7"), ("JPY", "8")], None),
        ("Japan GAAP", "consolidated", _SBC, [("JPY", "7"), ("USD", "7")], None),
        ("Japan GAAP", "consolidated", _SBC, [("JPY", "－")], None),
        ("Japan GAAP", "consolidated", _SBC, [], None),
        ("IFRS", "consolidated", _SBC, [("JPY", "7")], None),
        ("Japan GAAP", "consolidated", _IFRS_SBC, [("JPY", "7")], None),
        ("IFRS", "consolidated", _IFRS_SBC, [("JPY", "0")], 0),
        ("IFRS", "non_consolidated", _IFRS_SBC, [("JPY", "-3"), ("JPY", "-3")], -3),
        ("IFRS", "consolidated", _IFRS_SBC, [("JPY", "7"), ("JPY", "8")], None),
        ("IFRS", "consolidated", _IFRS_SBC, [("JPY", "7"), ("USD", "7")], None),
        ("IFRS", "consolidated", _IFRS_SBC, [("JPY", "－")], None),
        ("IFRS", "consolidated", _IFRS_SBC, [], None),
    ],
)
def test_share_compensation_requires_exact_reported_context_not_cfo(
    standard, basis, concept, cells, expected
):
    suffix = "_NonConsolidatedMember" if basis == "non_consolidated" else ""
    context = "InterimDuration" + suffix
    other_scope = "" if suffix else "_NonConsolidatedMember"
    cfo = owner._core_concepts(standard)["operating_cash_flow"]
    raw = body(
        False,
        standard=standard,
        basis=basis,
        extra_rows=[
            *[(concept, context, unit, amount) for unit, amount in cells],
            (concept, "InterimDuration" + other_scope, "JPY", "99"),
            (concept, "InterimInstant" + suffix, "JPY", "99"),
            ("jpigp_cor:ShareBasedPaymentTransactionsSSIFRS", context, "JPY", "99"),
            ("jpigp_cor:ShareBasedPaymentExpensesOpeCFIFRS", "InterimInstant", "JPY", "99"),
            ("issuer:ShareBasedPaymentExpensesOpeCFIFRS", context, "JPY", "99"),
            ("ifrs-full:AdjustmentsForSharebasedPayments", context, "JPY", "99"),
            ("issuer:ShareBasedCompensationExpensesOpeCF", context, "JPY", "99"),
            ("jppfs_cor:ShareBasedCompensationExpenses", context, "JPY", "99"),
            (cfo, context, "JPY", "99"),  # conflicting current CFO does not erase the fact
        ],
    )
    parsed = owner._periods(
        owner.read_csv_zip_rows(raw),
        "1234",
        Filing(doc_id=H, sha256="a" * 64, submitted_at=AT),
        annual=False,
        basis=basis,
    )
    assert parsed is not None
    current, prior = (owner._period_payload(period) for period in parsed[2])
    key = "reported_share_based_compensation_facts"
    assert current["amounts"]["operating_cash_flow"] is None
    assert "reported_share_based_compensation_amounts" not in current
    if expected is None:
        assert key not in current
    else:
        assert current[key] == [_sbc_fact(context, expected, concept=concept)]
    assert key not in prior


def test_inpex_actual_reported_capital_allocation_is_not_capex_or_ttm(tmp_path, monkeypatch):
    # The scope and dates of the 1605 annual and interim source documents were
    # checked separately using their type=1 context and filing metadata. The
    # acquisition amounts below are from type=5 only, not inferred from XBRL.
    _, _, native = native_edinet_store(tmp_path, monkeypatch)
    identity = {"EDINETCode": "E00043", "SecurityCode": "16050"}
    originals, filings = [], []
    for doc, dates, submitted in (
        (
            "S100XU9L",
            {"CurrentFiscalYearStartDate": "2025-01-01", "CurrentFiscalYearEndDate": "2025-12-31"},
            "2026-03-26T06:17:00Z",
        ),
        (
            "S100YV6Y",
            {
                "CurrentFiscalYearStartDate": "2026-01-01",
                "CurrentPeriodEndDate": "2026-06-30",
                "PreviousFiscalYearStartDate": "2025-01-01",
                "ComparativePeriodEndDate": "2025-06-30",
            },
            "2026-08-10T04:34:00Z",
        ),
    ):
        raw = _quoted_statement_excerpt(doc, identity=identity, periods=dates)
        item = NativeArchive.from_response(doc, 5, EdinetResponse(AT, raw))
        originals.append(item)
        filings.append(
            Filing(
                doc_id=doc,
                sha256=item.metadata.sha256,
                submitted_at=datetime.fromisoformat(submitted),
            )
        )
    archives = native.publish(originals)
    sources = CashBridgeSources(annual=filings[0], interim=filings[1])

    def read():
        result = read_cash_bridge("1605", sources, archives, basis="consolidated", cutoff=AT)
        assert result is not None
        return result

    result = read()
    with monkeypatch.context() as old:
        old.setattr(owner, "_CAPITAL_ALLOCATION_CONCEPTS", {}, raising=False)
        baseline = read()
    periods = result["periods"]
    assert periods["annual"].pop("reported_capital_allocation_facts") == [
        _allocation_fact(
            _BUSINESS_ACQUISITION,
            "CurrentYearDuration",
            -43_017_000_000,
            "business_acquisition",
            "investing",
        )
    ]
    assert periods["interim"].pop("reported_capital_allocation_facts") == [
        _allocation_fact(
            _NCI_ACQUISITION,
            "InterimDuration",
            -59_910_000_000,
            "subsidiary_interests_acquired_from_noncontrolling",
            "financing",
        )
    ]
    assert "reported_capital_allocation_facts" not in periods["comparative_interim"]
    assert result == baseline
    assert result["operating_cash_flow"] == 819_873_000_000
    assert result["ppe_acquisitions"] == 12_425_000_000
    assert result["intangible_acquisitions"] is None
    assert result["arithmetic_fcf"] is None


def test_jt_nil_remains_missing_and_jgaap_bond_redemption_keeps_sign():
    # The reported cash lines are actual fixture excerpts. The issuer and
    # dates supplied here are statement-identity test inputs, not receipts.
    cases = (
        (
            "S100YTCC",
            "2914",
            False,
            {
                "CurrentFiscalYearStartDate": "2026-01-01",
                "CurrentPeriodEndDate": "2026-06-30",
                "PreviousFiscalYearStartDate": "2025-01-01",
                "ComparativePeriodEndDate": "2025-06-30",
            },
            [
                [],
                [
                    _allocation_fact(
                        _NCI_ACQUISITION,
                        "Prior1InterimDuration",
                        -5_000_000,
                        "subsidiary_interests_acquired_from_noncontrolling",
                        "financing",
                    )
                ],
            ],
        ),
        (
            "S100Z3JA",
            "3439",
            True,
            {"CurrentFiscalYearStartDate": "2025-07-01", "CurrentFiscalYearEndDate": "2026-06-30"},
            [
                [
                    _allocation_fact(
                        _BOND_REDEMPTION,
                        "CurrentYearDuration",
                        -50_000_000,
                        "bond_redemption",
                        "financing",
                    )
                ]
            ],
        ),
    )
    for doc, ticker, annual, dates, expected in cases:
        raw = _quoted_statement_excerpt(
            doc, identity={"EDINETCode": "E00000", "SecurityCode": ticker + "0"}, periods=dates
        )
        source = Filing(doc_id=doc, sha256="a" * 64, submitted_at=AT)
        parsed = owner._periods(
            owner.read_csv_zip_rows(raw), ticker, source, annual=annual, basis="consolidated"
        )
        assert parsed is not None
        assert [
            owner._period_payload(p).get("reported_capital_allocation_facts", []) for p in parsed[2]
        ] == expected


@pytest.mark.parametrize(
    ("doc", "ticker", "standard", "start", "end", "has_clock", "fact_key", "amount"),
    [
        (
            "S100Z3JA",
            "3439",
            "Japan GAAP",
            "2025-07-01",
            "2026-06-30",
            False,
            "reported_capital_allocation_facts",
            -50_000_000,
        ),
        (
            "S100YG7Z",
            "6803",
            "IFRS",
            "2025-04-01",
            "2026-03-31",
            True,
            "reported_combined_equipment_facts",
            -151_000_000,
        ),
        (
            "S100YCKF",
            "8150",
            "Japan GAAP",
            "2025-04-01",
            "2026-03-31",
            False,
            "reported_software_acquisition_facts",
            -247_000_000,
        ),
    ],
)
def test_annual_only_research_reads_selected_retained_type5_original(
    tmp_path, monkeypatch, capsys, doc, ticker, standard, start, end, has_clock, fact_key, amount
):
    # The amounts are from the documented type=5 excerpts; the ZIP, added
    # identity and receipt/filing clocks here are fixture inputs, not production.
    store, lists, native = native_edinet_store(tmp_path, monkeypatch)
    raw = _quoted_statement_excerpt(
        doc,
        identity={
            "EDINETCode": "E00000",
            "SecurityCode": ticker + "0",
            "AccountingStandards": standard,
            "WhetherConsolidatedFinancialStatementsArePrepared": "true",
        },
        periods={"CurrentFiscalYearStartDate": start, "CurrentFiscalYearEndDate": end},
    )
    original = NativeArchive.from_response(doc, 5, EdinetResponse(AT, raw))
    if not has_clock:
        original = NativeArchive(
            original.metadata.model_copy(update={"received_at_utc": None}), raw
        )
    decoy = NativeArchive.from_response(
        doc, 1, EdinetResponse(AT, csv_archive("要素ID\t値\nother\t99"))
    )
    archives = native.publish((original, decoy))
    snapshot = retain_edinet_input(store, lists.freeze(False), archives, selected_at=AT)
    financial = GeneratedModel(
        model_id="company_financials",
        subject=ticker,
        calculation_revision="retained-annual-fixture",
        payload={
            "financial": {
                # The distinct latest J-Quants scope does not select the EDINET scope.
                "consolidation_basis": "non_consolidated",
                "edinet_document_type": "120",
                "edinet_source_doc_id": doc,
                "edinet_source_submit_datetime": "2026-12-09 12:00",
                "edinet_reported_flows": {
                    "source_doc_id": doc,
                    "consolidation_basis": "consolidated",
                    "period_kind": "annual",
                    "filing_fiscal_period": {"start": start, "end": end},
                },
            }
        },
    )
    g = generation()
    g = g.model_copy(
        update={
            "as_of": AT.date(),
            "evaluation_time": AT,
            "inputs": {**g.inputs, "edinet": snapshot},
            "subject_plan": fixture_plan((financial,)),
            "models": (financial,),
        }
    )
    db = tmp_path / "runs.sqlite"
    publish_generation(g, path=db)
    reads = []
    decodes = []
    get = store.get_bytes
    decode = owner.read_csv_zip_rows

    def tracked(key):
        if key.endswith(".zip"):
            reads.append(key)
        return get(key)

    def tracked_decode(raw):
        decodes.append(raw)
        return decode(raw)

    monkeypatch.setattr(store, "get_bytes", tracked)
    monkeypatch.setattr(owner, "read_csv_zip_rows", tracked_decode)
    monkeypatch.setattr("baibai_engine.storage.objects.r2.Boto3R2Store", lambda **_: store)
    args = [
        "opportunity",
        "evidence",
        "--market",
        "JP",
        "--subject",
        ticker,
        "--runs-path",
        str(db),
        "--generation-id",
        g.generation_id,
        "--model",
        "company_financials",
    ]
    assert main(args) == 0
    before = json.loads(capsys.readouterr().out)
    assert not reads
    assert not decodes
    assert main([*args, "--edinet-cash-flow"]) == 0
    out = json.loads(capsys.readouterr().out)
    annual = out.pop("reported_edinet_annual_cash_flow")
    assert out == {**before, "supplemental_edinet_cash_flow": None}
    assert len(reads) == 1
    assert len(decodes) == 1
    assert reads[0].endswith(original.metadata.sha256 + ".zip")
    assert annual["source"] == {
        **original.metadata.model_dump(mode="json"),
        "submitted_at": "2026-12-09T12:00:00+09:00",
    }
    assert annual["source_selection_at"] == AT.isoformat()
    assert annual["accounting_standard"] == standard
    assert annual["consolidation_basis"] == "consolidated"
    assert annual["period"]["start"] == start
    assert annual["period"]["end"] == end
    assert annual["period"]["context"] == "CurrentYearDuration"
    assert annual["period"][fact_key][0]["amount_jpy"] == amount
    assert "amounts" not in annual["period"]
    assert "reported_cash_facts" not in annual["period"]
    assert "arithmetic_fcf" not in annual
    assert "ttm_start" not in annual
    if ticker == "8150":
        # The existing source-derived FY excerpt also contains both exact
        # comparative dates and the prior reported CFO and named software line.
        prior = annual["comparative_annual"]
        assert (prior["start"], prior["end"], prior["context"]) == (
            "2024-04-01",
            "2025-03-31",
            "Prior1YearDuration",
        )
        assert prior["amounts"] == {
            "operating_cash_flow": 3_980_000_000,
            "ppe_acquisitions": None,
            "intangible_acquisitions": None,
        }
        assert prior["reported_software_acquisition_facts"] == [
            _software_fact("Prior1YearDuration", -65_000_000)
        ]
        original_periods = owner._periods

        def current_only(*args, include_comparative_annual=False, **kwargs):
            return original_periods(*args, **kwargs)

        reads.clear()
        decodes.clear()
        with monkeypatch.context() as old:
            old.setattr(owner, "_periods", current_only)
            assert main([*args, "--edinet-cash-flow"]) == 0
        baseline = json.loads(capsys.readouterr().out)
        assert baseline == {
            **out,
            "reported_edinet_annual_cash_flow": {
                key: value for key, value in annual.items() if key != "comparative_annual"
            },
        }
        assert len(reads) == 1
        assert len(decodes) == 1
    else:
        assert "comparative_annual" not in annual
    source_fact = annual["period"][fact_key][0]
    field_args = [
        "--edinet-source-field",
        source_fact["source_concept"],
        source_fact["source_context"],
    ]
    reads.clear()
    decodes.clear()
    assert main([*args, *field_args]) == 0
    exact = json.loads(capsys.readouterr().out)
    field_result = exact.pop("reported_edinet_source_fields")
    assert exact == before
    assert len(reads) == 1
    assert len(decodes) == 1
    assert reads[0].endswith(original.metadata.sha256 + ".zip")
    assert field_result["source"] == annual["source"]
    assert field_result["source_selection_at"] == annual["source_selection_at"]
    assert field_result["fields"] == [
        {
            "source_concept": source_fact["source_concept"],
            "source_context": source_fact["source_context"],
            "rows": [{"raw_value": str(amount), "unit_id": "JPY"}],
        }
    ]
    reads.clear()
    decodes.clear()
    assert main([*args, *field_args, "--edinet-cash-flow"]) == 0
    combined = json.loads(capsys.readouterr().out)
    assert combined.pop("reported_edinet_source_fields") == field_result
    assert combined == {**out, "reported_edinet_annual_cash_flow": annual}
    assert len(reads) == 1
    assert len(decodes) == 1
    assert reads[0].endswith(original.metadata.sha256 + ".zip")
    reads.clear()
    decodes.clear()
    assert main([*args, *field_args, "--edinet-cash-flow", "--edinet-source-prior-annual"]) == 0
    no_pair = json.loads(capsys.readouterr().out)
    assert no_pair.pop("reported_edinet_source_fields") == field_result
    assert no_pair.pop("reported_edinet_prior_annual_source_fields") is None
    assert no_pair.pop("edinet_prior_annual_source_fields_unavailable") == (
        "no_eligible_retained_source_pair"
    )
    assert no_pair == combined
    assert len(reads) == len(decodes) == 1
    mirror = tmp_path / "mirror"
    for key, value in store.values.items():
        if key.startswith("fixed-inputs/edinet/") or key.endswith(".zip"):
            destination = mirror / key
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(value.body)

    def forbid_r2(**_):
        raise AssertionError("explicit local evidence must not construct an R2 store")

    with monkeypatch.context() as patch:
        patch.setattr("baibai_engine.storage.objects.r2.Boto3R2Store", forbid_r2)
        assert main([*args, *field_args, "--edinet-cash-flow", "--edinet-mirror", str(mirror)]) == 0
        assert json.loads(capsys.readouterr().out) == {
            **combined,
            "reported_edinet_source_fields": field_result,
        }
    if ticker == "3439":
        assert annual["period"]["reported_financing_cash_facts"] == [
            _financing_fact(_FINANCE_LEASE, "CurrentYearDuration", -35_976_000)
        ]
        assert annual["reported_cash_balance_evidence"]["measurement_date"] == end
        assert {
            fact["kind"]: fact["amount_jpy"]
            for fact in annual["reported_cash_balance_evidence"]["facts"]
        } == {"cash_and_deposits": 4_704_521_000, "cash_and_cash_equivalents": 3_659_214_000}


@pytest.mark.parametrize(
    "case",
    [
        "complete",
        "zero",
        "financing_only",
        "one_conflicting_amount",
        "missing_dates",
        "ambiguous_date",
        "different_comparative_end",
        "ambiguous_comparative_end",
        "noncontiguous",
        "short_year",
        "no_facts",
        "wrong_context",
        "wrong_standard",
        "wrong_currency",
        "dash",
        "conflicting_amounts",
    ],
)
def test_annual_comparative_period_does_not_change_current_or_infer_missing_facts(case):
    # Preserve the existing annual IFRS financing-fact scope (consolidated
    # only). Other controls exercise the nonconsolidated prior context. The
    # source-derived 8150 CLI separately proves consolidated JGAAP.
    basis = "consolidated" if case in {"complete", "financing_only"} else "non_consolidated"
    prior = "Prior1YearDuration" + ("_NonConsolidatedMember" if basis == "non_consolidated" else "")
    cfo, ppe, intangible = ("jpigp_cor:" + key for key in KEYS)
    dates = {"PreviousFiscalYearStartDate": "2024-05-01", "PreviousFiscalYearEndDate": "2025-04-30"}
    rows = [
        (cfo, prior, "JPY", "100"),
        (ppe, prior, "JPY", "-10"),
        (intangible, prior, "JPY", "-5"),
    ]
    lease = "jpigp_cor:RepaymentsOfLeaseObligationsFinCFIFRS"
    receivables = "jpigp_cor:DecreaseIncreaseInTradeReceivablesOpeCFIFRS"
    if case == "complete":
        rows.extend(((lease, prior, "JPY", "-3"), (receivables, prior, "JPY", "-4")))
        dates["ComparativePeriodEndDate"] = "2025-04-30"
    elif case == "zero":
        rows = [(cfo, prior, "JPY", "0")]
    elif case == "financing_only":
        rows = [(lease, prior, "JPY", "-3")]
    elif case == "one_conflicting_amount":
        rows.append((ppe, prior, "JPY", "-11"))
    elif case == "missing_dates":
        dates.pop("PreviousFiscalYearEndDate")
    elif case == "ambiguous_date":
        rows.append(
            ("jpdei_cor:PreviousFiscalYearEndDateDEI", "FilingDateInstant", "－", "2025-04-29")
        )
    elif case == "different_comparative_end":
        dates["ComparativePeriodEndDate"] = "2025-04-29"
    elif case == "ambiguous_comparative_end":
        dates["ComparativePeriodEndDate"] = "2025-04-30"
        rows.append(
            ("jpdei_cor:ComparativePeriodEndDateDEI", "FilingDateInstant", "－", "2025-04-29")
        )
    elif case == "noncontiguous":
        dates.update(
            PreviousFiscalYearStartDate="2024-04-01", PreviousFiscalYearEndDate="2025-03-31"
        )
    elif case == "short_year":
        dates["PreviousFiscalYearStartDate"] = "2024-11-01"
    elif case == "no_facts":
        rows = []
    elif case == "wrong_context":
        rows = [(cfo, "Prior1YearDuration", "JPY", "100")]
    elif case == "wrong_standard":
        rows = [("jppfs_cor:NetCashProvidedByUsedInOperatingActivities", prior, "JPY", "100")]
    elif case == "wrong_currency":
        rows = [(cfo, prior, "USD", "100")]
    elif case == "dash":
        rows = [(cfo, prior, "JPY", "－")]
    elif case == "conflicting_amounts":
        rows = [(cfo, prior, "JPY", "100"), (cfo, prior, "JPY", "101")]
    raw = owner.read_csv_zip_rows(body(True, basis=basis, deis=dates, extra_rows=rows))
    source = Filing(doc_id=FY, sha256="a" * 64, submitted_at=AT)
    settings = {"annual": True, "basis": basis}
    baseline = owner._periods(raw, "1234", source, **settings)
    actual = owner._periods(raw, "1234", source, **settings, include_comparative_annual=True)
    assert baseline is not None
    assert actual is not None
    assert actual[:2] == baseline[:2]
    assert actual[3:] == baseline[3:]
    assert actual[2][0] == baseline[2][0]
    if case not in {"complete", "zero", "financing_only", "one_conflicting_amount"}:
        assert actual == baseline
        return
    assert len(actual[2]) == 2
    comparison = actual[2][1]
    assert (comparison.start, comparison.end, comparison.context) == (
        date(2024, 5, 1),
        date(2025, 4, 30),
        prior,
    )
    assert comparison.amounts == {
        "operating_cash_flow": None if case == "financing_only" else 0 if case == "zero" else 100,
        "ppe_acquisitions": 10 if case == "complete" else None,
        "intangible_acquisitions": None if case in {"zero", "financing_only"} else 5,
    }
    assert comparison.reported_financing_cash_amounts == (
        {lease: -3} if case in {"complete", "financing_only"} else {}
    )
    assert comparison.reported_working_capital_amounts == (
        {receivables: -4} if case == "complete" else {}
    )


@pytest.mark.parametrize(
    ("changed", "revise", "expected_reads"),
    [
        ({"doc_id": "S100NONE"}, {}, 0),
        ({"submitted_at": AT + timedelta(seconds=1)}, {}, 0),
        ({"cutoff": AT - timedelta(seconds=1)}, {}, 0),
        ({"expected_period": (AT.date(), AT.date())}, {}, 0),
        ({"expected_period": (AT.date().replace(year=2024), AT.date().replace(year=2025))}, {}, 1),
        ({"basis": "non_consolidated"}, {}, 1),
        ({}, {"wrong_ticker": True}, 1),
    ],
)
def test_annual_research_checks_selected_source_period_and_cutoff(
    tmp_path, monkeypatch, changed, revise, expected_reads
):
    store, _, archives, _ = saved(tmp_path, monkeypatch, basis="consolidated")
    reads = []
    get = store.get_bytes

    def tracked(key):
        if key.endswith(".zip"):
            reads.append(key)
        return get(key)

    monkeypatch.setattr(store, "get_bytes", tracked)
    settings = {
        "doc_id": FY,
        "submitted_at": datetime(2026, 7, 1, tzinfo=UTC),
        "expected_period": (
            datetime(2025, 5, 1, tzinfo=UTC).date(),
            datetime(2026, 4, 30, tzinfo=UTC).date(),
        ),
        "basis": "consolidated",
        "cutoff": AT,
        **changed,
    }
    assert (
        owner.read_annual_cash_research("9999" if revise else "1234", archives, **settings) is None
    )
    assert len(reads) == expected_reads


def test_annual_research_correction_does_not_become_original_annual():
    from baibai_engine.cli.opportunity import _selected_annual_cash_source

    financial = {
        "edinet_document_type": "120",
        "edinet_source_doc_id": FY,
        "edinet_source_submit_datetime": "2026-07-01 15:00",
        "edinet_reported_flows": {
            "source_doc_id": FY,
            "period_kind": "annual",
            "consolidation_basis": "consolidated",
            "filing_fiscal_period": {"start": "2025-05-01", "end": "2026-04-30"},
        },
    }
    assert _selected_annual_cash_source(financial) is not None
    assert _selected_annual_cash_source(
        {
            **financial,
            "edinet_source_period_start": "2025-05-01",
            "edinet_source_period_end": "2026-04-30",
        }
    ) == _selected_annual_cash_source(financial)
    assert (
        _selected_annual_cash_source({**financial, "edinet_source_period_end": "2026-03-31"})
        is None
    )
    assert _selected_annual_cash_source({**financial, "edinet_document_type": "130"}) is None
    assert _selected_annual_cash_source({**financial, "edinet_source_doc_id": H}) is None


def test_capital_allocation_is_current_declared_scope_original_only(tmp_path, monkeypatch):
    _, _, archives, select = saved(
        tmp_path,
        monkeypatch,
        basis="consolidated",
        annual_case={
            "cash_facts": {
                "CurrentYearDuration": _facts(
                    {
                        _BUSINESS_ACQUISITION: "-40",
                        _NCI_ACQUISITION: "-8",
                    }
                )
            }
        },
        cash_facts={
            "InterimDuration": _facts({_BUSINESS_ACQUISITION: "-22", _NCI_ACQUISITION: "0"}),
            "Prior1InterimDuration": _facts(
                {
                    _BUSINESS_ACQUISITION: "-18",
                    _NCI_ACQUISITION: "-4",
                }
            ),
        },
        extra_rows=[
            (_BUSINESS_ACQUISITION, "InterimDuration", "JPY", "-99"),  # conflicting
            (_NCI_ACQUISITION, "InterimDuration_NonConsolidatedMember", "JPY", "-99"),
            (_NCI_ACQUISITION, "CurrentYearDuration", "JPY", "-99"),
            (_BOND_REDEMPTION, "InterimDuration", "JPY", "-99"),  # wrong standard
            (_NCI_ACQUISITION, "Prior1InterimDuration", "USD", "-99"),
            (_NCI_ACQUISITION, "InterimDuration", "JPY", "0"),  # identical duplicate
        ],
    )
    result = read_cash_bridge("1234", select()["1234"], archives, basis="consolidated", cutoff=AT)
    assert result is not None
    periods = result["periods"]
    assert len(periods["annual"]["reported_capital_allocation_facts"]) == 2
    assert periods["interim"]["reported_capital_allocation_facts"] == [
        _allocation_fact(
            _NCI_ACQUISITION,
            "InterimDuration",
            0,
            "subsidiary_interests_acquired_from_noncontrolling",
            "financing",
        )
    ]
    assert periods["comparative_interim"]["reported_capital_allocation_facts"] == [
        _allocation_fact(
            _BUSINESS_ACQUISITION, "Prior1InterimDuration", -18, "business_acquisition", "investing"
        )
    ]
    assert _ttm_facts(result) == {}
    assert result["arithmetic_fcf"] == 115


@pytest.mark.parametrize(
    ("standard", "basis", "observed"),
    [
        ("Japan GAAP", "consolidated", True),
        ("Japan GAAP", "non_consolidated", False),
        ("IFRS", "consolidated", False),
    ],
)
def test_jgaap_subsidiary_acquisition_cash_keeps_reported_scope_and_role(
    tmp_path, monkeypatch, standard, basis, observed
):
    # The two current acquisition payments are selected lines of 5592 S100ZD5J (2026/11/13).
    # The acquisition receipt, archive, other periods and adversarial rows are synthetic.
    investing = (
        "jppfs_cor:PurchaseOfInvestmentsInSubsidiariesResultingInChangeInScopeOfConsolidationInvCF"
    )
    receipt = (
        "jppfs_cor:ProceedsFromPurchaseOfInvestmentsInSubsidiaries"
        "ResultingInChangeInScopeOfConsolidationInvCF"
    )
    financing = (
        "jppfs_cor:PaymentsFromChangesInOwnershipInterestsInSubsidiaries"
        "ThatDoNotResultInChangeInScopeOfConsolidationFinCF"
    )
    kinds = {
        investing: ("subsidiary_shares_acquired_with_scope_change", "investing"),
        receipt: ("subsidiary_shares_acquired_with_scope_change_net_cash_receipt", "investing"),
        financing: ("subsidiary_shares_acquired_without_scope_change", "financing"),
    }
    _, _, archives, select = saved(
        tmp_path,
        monkeypatch,
        standard=standard,
        basis=basis,
        annual_case={
            "cash_facts": {
                "CurrentYearDuration": _facts(
                    {investing: "-300", receipt: "125", financing: "-100"}
                )
            }
        },
        cash_facts={
            "InterimDuration": _facts(
                {investing: "-463993000", receipt: "175", financing: "-500188000"}
            ),
            "Prior1InterimDuration": _facts({investing: "－", receipt: "0", financing: "0"}),
        },
        extra_rows=[
            (investing, "InterimDuration_NonConsolidatedMember", "JPY", "-463993000"),
            (receipt, "InterimDuration_NonConsolidatedMember", "JPY", "175"),
            (receipt, "InterimDuration_SegmentMember", "JPY", "999"),
            (receipt.replace("jppfs_cor:", "issuer:"), "InterimDuration", "JPY", "999"),
            (receipt, "InterimInstant", "USD", "999"),
            (
                (
                    "jppfs_cor:ProceedsFromSalesOfInvestmentsInSubsidiaries"
                    "ResultingInChangeInScopeOfConsolidationInvCF"
                ),
                "InterimDuration",
                "JPY",
                "999",
            ),
            (financing, "InterimDuration_NonConsolidatedMember", "JPY", "-500188000"),
            (investing, "Prior1InterimDuration", "USD", "-999"),
            (financing, "InterimInstant", "JPY", "-999"),
            (investing.replace("jppfs_cor:", "issuer:"), "InterimDuration", "JPY", "-999"),
            (
                "jppfs_cor:PurchaseOfInvestmentsInSubsidiariesInvCF",
                "InterimDuration",
                "JPY",
                "-999",
            ),
        ],
    )

    def read():
        return read_cash_bridge("1234", select()["1234"], archives, basis=basis, cutoff=AT)

    result = read()
    assert result is not None
    key = "reported_capital_allocation_facts"
    if observed:
        for period, context, values in (
            ("annual", "CurrentYearDuration", (-300, 125, -100)),
            ("interim", "InterimDuration", (-463_993_000, 175, -500_188_000)),
            ("comparative_interim", "Prior1InterimDuration", (None, 0, 0)),
        ):
            assert result["periods"][period].pop(key) == sorted(
                [
                    _allocation_fact(concept, context, amount, *kinds[concept])
                    for concept, amount in zip(kinds, values, strict=True)
                    if amount is not None
                ],
                key=lambda fact: fact["source_concept"],
            )
    else:
        assert all(key not in p for p in result["periods"].values())
    with monkeypatch.context() as baseline:
        for concept in kinds:
            baseline.delitem(owner._CAPITAL_ALLOCATION_CONCEPTS, concept)
        assert result == read()
    assert result["arithmetic_fcf"] == 115
    assert all(fact["source_concept"] not in kinds for fact in result["reported_cash_ttm_evidence"])


def test_ambiguous_declaration_does_not_choose_a_statement_scope(tmp_path, monkeypatch):
    _, _, archives, select = saved(
        tmp_path,
        monkeypatch,
        standard="Japan GAAP",
        basis="consolidated",
        extra_rows=[("jpdei_cor:AccountingStandardsDEI", "FilingDateInstant", "JPY", "Japan GAAP")],
    )
    assert (
        read_cash_bridge("1234", select()["1234"], archives, basis="consolidated", cutoff=AT)
        is None
    )


def test_missing_core_cfo_does_not_erase_independently_observed_source_facts(tmp_path, monkeypatch):
    _, _, archives, select = saved(
        tmp_path,
        monkeypatch,
        standard="Japan GAAP",
        basis="consolidated",
        annual_case={"cash_facts": {"CurrentYearDuration": _facts({TAX_PAID: "-40"})}},
        cash_facts={
            "InterimDuration": _facts({TAX_PAID: "-22"}),
            "Prior1InterimDuration": _facts({TAX_PAID: "-18"}),
        },
        prior=("－", "-7", "-3"),
    )
    result = read_cash_bridge("1234", select()["1234"], archives, basis="consolidated", cutoff=AT)
    assert result["operating_cash_flow"] is None
    assert result["arithmetic_fcf"] is None
    assert _ttm_facts(result) == {TAX_PAID: (-44, "operating")}


BALANCE_DEPOSITS = JGAAP + "CashAndDeposits"
BALANCE_EQ = JGAAP + "CashAndCashEquivalents"
IFRS_BALANCE_EQ = IFRS + "CashAndCashEquivalentsIFRS"
RECONCILIATION_NOTE = "jpcrp_cor:ReconciliationOfEndingBalanceOfCashAndCashEquivalentsWithAccountBalancesPerBalanceSheetTextBlock"


def test_current_cash_balance_facts_do_not_become_ttm_or_replace_each_other(tmp_path, monkeypatch):
    # The actual amounts are independent of the deliberately flattened note.
    # No parsing or arithmetic of its columns is needed to retain source meaning.
    note = "現金及び預金4,000千円2,800千円その他500千円現金及び現金同等物3,300千円"
    _, _, archives, select = saved(
        tmp_path,
        monkeypatch,
        standard="Japan GAAP",
        basis="consolidated",
        annual_case={
            "extra_rows": [
                (BALANCE_DEPOSITS, "CurrentYearInstant", "JPY", "4000"),
                (BALANCE_EQ, "CurrentYearInstant", "JPY", "3500"),
                (
                    RECONCILIATION_NOTE,
                    "CurrentYearDuration",
                    "－",
                    "預入期間が３か月を超える定期預金",
                ),
                (BALANCE_EQ, "CurrentYearInstant_NonConsolidatedMember", "JPY", "999"),
            ]
        },
        extra_rows=[
            (BALANCE_DEPOSITS, "InterimInstant", "JPY", "2800"),
            (BALANCE_EQ, "InterimInstant", "JPY", "3300"),
            (BALANCE_EQ, "InterimInstant", "JPY", "3300"),  # same reported fact, not a sum
            (RECONCILIATION_NOTE, "InterimDuration", "－", note),
            (RECONCILIATION_NOTE, "InterimDuration_NonConsolidatedMember", "－", "別範囲"),
            (RECONCILIATION_NOTE, "Prior1InterimDuration", "－", "旧期注記"),
            (BALANCE_EQ, "Prior1InterimInstant", "JPY", "999"),
            (BALANCE_DEPOSITS, "InterimDuration", "JPY", "999"),
            (IFRS_BALANCE_EQ, "InterimInstant", "JPY", "999"),
            ("issuer_cor:CashAndCashEquivalents", "InterimInstant", "JPY", "999"),
            (
                "jpcrp_cor:CashAndCashEquivalentsSummaryOfBusinessResults",
                "InterimInstant",
                "JPY",
                "999",
            ),
        ],
    )
    result = read_cash_bridge("1234", select()["1234"], archives, basis="consolidated", cutoff=AT)
    assert result["arithmetic_fcf"] == 115
    assert result["reported_cash_ttm_evidence"] == []
    annual, interim = (result["reported_cash_balance_evidence"][x] for x in ("annual", "interim"))
    assert annual["measurement_date"] == "2026-04-30"
    assert interim["measurement_date"] == "2026-10-31"
    assert interim["read_semantics"] == "point_in_time_not_ttm_or_surplus_cash"
    assert interim["facts"] == [
        {
            "kind": "cash_and_deposits",
            "source_concept": BALANCE_DEPOSITS,
            "source_context": "InterimInstant",
            "amount_jpy": 2800,
        },
        {
            "kind": "cash_and_cash_equivalents",
            "source_concept": BALANCE_EQ,
            "source_context": "InterimInstant",
            "amount_jpy": 3300,
        },
    ]
    assert interim["reconciliation_note"] == {
        "source_concept": RECONCILIATION_NOTE,
        "source_context": "InterimDuration",
        "text": note,
    }
    assert {f["amount_jpy"] for f in annual["facts"]} == {4000, 3500}
    assert "net_cash" not in interim
    assert "difference" not in interim


def test_balance_fact_conflict_unit_and_note_conflict_are_independent(tmp_path, monkeypatch):
    _, _, archives, select = saved(
        tmp_path,
        monkeypatch,
        standard="Japan GAAP",
        basis="non_consolidated",
        extra_rows=[
            (BALANCE_DEPOSITS, "InterimInstant_NonConsolidatedMember", "JPY", "400"),
            (BALANCE_DEPOSITS, "InterimInstant_NonConsolidatedMember", "USD", "400"),
            (BALANCE_EQ, "InterimInstant_NonConsolidatedMember", "JPY", "-"),
            (BALANCE_EQ, "InterimInstant", "JPY", "800"),
            (RECONCILIATION_NOTE, "InterimDuration_NonConsolidatedMember", "－", "第一の注記"),
            (RECONCILIATION_NOTE, "InterimDuration_NonConsolidatedMember", "－", "第二の注記"),
        ],
    )
    result = read_cash_bridge(
        "1234", select()["1234"], archives, basis="non_consolidated", cutoff=AT
    )
    balance = result["reported_cash_balance_evidence"]
    assert set(balance) == {"interim"}
    facts = balance["interim"]["facts"]
    assert facts == [
        {
            "kind": "cash_and_cash_equivalents",
            "source_concept": BALANCE_EQ,
            "source_context": "InterimInstant_NonConsolidatedMember",
            "amount_jpy": 0,
        }
    ]
    assert "reconciliation_note" not in balance["interim"]
    assert result["arithmetic_fcf"] == 115


def test_ifrs_cash_eq_is_one_exact_concept_not_domestic_balance_alias(tmp_path, monkeypatch):
    _, _, archives, select = saved(
        tmp_path,
        monkeypatch,
        standard="IFRS",
        basis="consolidated",
        extra_rows=[
            (BALANCE_DEPOSITS, "InterimInstant", "JPY", "1000"),
            (BALANCE_EQ, "InterimInstant", "JPY", "2000"),
            (IFRS_BALANCE_EQ, "InterimInstant", "JPY", "3000"),
            (RECONCILIATION_NOTE, "InterimDuration", "－", "国内会計基準注記"),
        ],
    )
    result = read_cash_bridge("1234", select()["1234"], archives, basis="consolidated", cutoff=AT)
    interim = result["reported_cash_balance_evidence"]["interim"]
    assert interim["facts"] == [
        {
            "kind": "cash_and_cash_equivalents",
            "source_concept": IFRS_BALANCE_EQ,
            "source_context": "InterimInstant",
            "amount_jpy": 3000,
        }
    ]
    assert "reconciliation_note" not in interim


def test_note_with_no_qualified_current_fact_does_not_create_balance_evidence(
    tmp_path, monkeypatch
):
    _, _, archives, select = saved(
        tmp_path,
        monkeypatch,
        standard="Japan GAAP",
        basis="consolidated",
        extra_rows=[
            (BALANCE_DEPOSITS, "Prior1InterimInstant", "JPY", "1000"),
            (BALANCE_EQ, "InterimInstant_NonConsolidatedMember", "JPY", "2000"),
            (
                RECONCILIATION_NOTE,
                "InterimDuration",
                "－",
                "現金及び預金2,000現金及び現金同等物2,500",
            ),
        ],
    )
    result = read_cash_bridge("1234", select()["1234"], archives, basis="consolidated", cutoff=AT)
    assert "reported_cash_balance_evidence" not in result
    assert result["arithmetic_fcf"] == 115


@pytest.mark.parametrize("basis", ["consolidated", "non_consolidated"])
def test_ifrs_working_capital_retains_separate_reported_lines_by_period(
    tmp_path, monkeypatch, basis
):
    suffix = "_NonConsolidatedMember" if basis == "non_consolidated" else ""
    other_suffix = "" if suffix else "_NonConsolidatedMember"
    recv = "jpigp_cor:DecreaseIncreaseInTradeReceivablesOpeCFIFRS"
    combined_recv = "jpigp_cor:DecreaseIncreaseInTradeAndOtherReceivablesOpeCFIFRS"
    assets = "jpigp_cor:DecreaseIncreaseInContractAssetsOpeCFIFRS"
    inventory = "jpigp_cor:DecreaseIncreaseInInventoriesOpeCFIFRS"
    pay = "jpigp_cor:IncreaseDecreaseInTradePayablesOpeCFIFRS"
    combined_pay = "jpigp_cor:IncreaseDecreaseInTradeAndOtherPayablesOpeCFIFRS"
    contracts = "jpigp_cor:IncreaseDecreaseInContractLiabilitiesOpeCFIFRS"
    other = "jpigp_cor:OtherChangesInWorkingCapitalOpeCFIFRS"
    _, _, archives, select = saved(
        tmp_path,
        monkeypatch,
        basis=basis,
        annual_case={"cash_facts": {"CurrentYearDuration": [(contracts, "JPY", "60")]}},
        cash_facts={
            "InterimDuration": [
                (recv, "JPY", "17"),
                (combined_recv, "JPY", "21"),
                (assets, "JPY", "-8"),
                (inventory, "JPY", "-50"),
                (inventory, "JPY", "-50"),  # repeat of one source line, not a sum
                (pay, "JPY", "-"),
                (combined_pay, "JPY", "41"),
                (contracts, "JPY", "－"),
                (other, "JPY", "22"),
                (other, "USD", "22"),  # conflicting unit suppresses only this line
            ],
            "Prior1InterimDuration": [
                (recv, "JPY", "-4"),
                (inventory, "JPY", "12"),
                (inventory, "JPY", "13"),  # conflicting values are unknown
                (other, "JPY", "5"),
            ],
        },
        extra_rows=[
            (contracts, "InterimDuration" + other_suffix, "JPY", "999"),
            (contracts, "InterimInstant" + suffix, "JPY", "999"),
            (contracts, "InterimDuration_SegmentMember" + suffix, "JPY", "999"),
            (
                "jppfs_cor:IncreaseDecreaseInContractLiabilitiesOpeCF",
                "InterimDuration" + suffix,
                "JPY",
                "999",
            ),
            (
                "issuer_cor:IncreaseDecreaseInContractLiabilitiesOpeCFIFRS",
                "InterimDuration" + suffix,
                "JPY",
                "999",
            ),
        ],
    )
    result = read_cash_bridge("1234", select()["1234"], archives, basis=basis, cutoff=AT)
    assert result is not None
    assert result["arithmetic_fcf"] == 115
    assert result["reported_cash_ttm_evidence"] == []
    assert "reported_working_capital_ttm_evidence" not in result
    for name, context, expected in (
        ("annual", "CurrentYearDuration", {contracts: 60}),
        (
            "interim",
            "InterimDuration",
            {recv: 17, combined_recv: 21, assets: -8, inventory: -50, pay: 0, combined_pay: 41},
        ),
        ("comparative_interim", "Prior1InterimDuration", {recv: -4, other: 5}),
    ):
        period = result["periods"][name]
        assert (
            period["working_capital_read_semantics"] == "reported_lines_not_additive_or_normalized"
        )
        assert period["reported_working_capital_facts"] == [
            {"source_concept": key, "source_context": context + suffix, "amount_jpy": amount}
            for key, amount in sorted(expected.items())
        ]
        assert "reported_working_capital_amounts" not in period


def test_ifrs_working_capital_does_not_establish_missing_cfo(tmp_path, monkeypatch):
    _, _, archives, select = saved(
        tmp_path,
        monkeypatch,
        prior=("－", "-7", "-3"),
        cash_facts={
            "Prior1InterimDuration": [
                ("jpigp_cor:DecreaseIncreaseInInventoriesOpeCFIFRS", "JPY", "45")
            ]
        },
    )
    result = read_cash_bridge(
        "1234", select()["1234"], archives, basis="non_consolidated", cutoff=AT
    )
    assert result is not None
    assert result["arithmetic_fcf"] is None
    assert "reported_working_capital_facts" not in result["periods"]["comparative_interim"]


_JP_RECEIVABLES = "jppfs_cor:DecreaseIncreaseInNotesAndAccountsReceivableTradeOpeCF"
_JP_COMBINED_RECEIVABLES = (
    "jppfs_cor:DecreaseIncreaseInAccountsReceivableTradeAndContractAssetsOpeCF"
)
_JP_CONTRACTS = "jppfs_cor:IncreaseDecreaseInContractLiabilitiesOpeCF"
_JP_UNEARNED = "jppfs_cor:IncreaseDecreaseInUnearnedRevenueOpeCF"


def _working_capital_fact(concept, context, amount):
    return {"source_concept": concept, "source_context": context, "amount_jpy": amount}


@pytest.mark.parametrize("basis", ["consolidated", "non_consolidated"])
@pytest.mark.parametrize(
    ("concept", "annual_amount", "interim_amount", "prior_amount", "unrelated"),
    [
        # KSK 9687 FY/H1 EDINET S100YIFE p59 / S100ZD89 p17.
        (
            "jppfs_cor:IncreaseDecreaseInProvisionForBonusesOpeCF",
            1_030_000_000,
            -796_000_000,
            -210_000_000,
            "jppfs_cor:IncreaseDecreaseInProvisionOpeCF",
        ),
        # Tobishima 256A FY/H1 EDINET S100YIL8 p62 / S100ZDXT p14.
        (
            "jppfs_cor:IncreaseDecreaseInDepositsReceivedOpeCF",
            4_634_000_000,
            -4_146_000_000,
            -2_159_000_000,
            "issuer:IncreaseDecreaseInDepositsReceivedOpeCF",
        ),
    ],
)
def test_jgaap_additional_working_capital_preserves_signed_three_period_evidence(
    tmp_path, monkeypatch, basis, concept, annual_amount, interim_amount, prior_amount, unrelated
):
    # Original reported values, but fixture ZIPs, dates, and identities.
    suffix = "_NonConsolidatedMember" if basis == "non_consolidated" else ""
    other_suffix = "" if suffix else "_NonConsolidatedMember"
    _, _, archives, select = saved(
        tmp_path,
        monkeypatch,
        standard="Japan GAAP",
        basis=basis,
        annual_case={"cash_facts": {"CurrentYearDuration": [(concept, "JPY", str(annual_amount))]}},
        deis={"CurrentFiscalYearEndDate": "2027-04-30"},
        cash_facts={
            "InterimDuration": [(concept, "JPY", str(interim_amount)), (unrelated, "JPY", "-999")],
            "Prior1InterimDuration": [(concept, "JPY", str(prior_amount))],
        },
        extra_rows=[
            (concept, "InterimDuration" + other_suffix, "JPY", "999"),
            (concept, "InterimInstant" + suffix, "JPY", "888"),
            (concept, "InterimDuration_SegmentMember" + suffix, "JPY", "777"),
        ],
    )
    sources = select()["1234"]
    result = read_cash_bridge("1234", sources, archives, basis=basis, cutoff=AT)
    assert result is not None
    previous_concepts = tuple(
        tag for tag in owner.reported_jgaap_working_capital_concepts() if tag != concept
    )
    with monkeypatch.context() as old:
        old.setattr(owner, "reported_jgaap_working_capital_concepts", lambda: previous_concepts)
        baseline = read_cash_bridge("1234", sources, archives, basis=basis, cutoff=AT)
    for period, context, amount in (
        ("annual", "CurrentYearDuration", annual_amount),
        ("interim", "InterimDuration", interim_amount),
        ("comparative_interim", "Prior1InterimDuration", prior_amount),
    ):
        item = result["periods"][period]
        assert item.pop("reported_working_capital_facts") == [
            _working_capital_fact(concept, context + suffix, amount)
        ]
        assert item.pop("working_capital_read_semantics") == (
            "reported_lines_not_additive_or_normalized"
        )
    assert result == baseline
    assert result["arithmetic_fcf"] == 115
    annual_only = owner.read_annual_cash_research(
        "1234",
        archives,
        doc_id=sources.annual.doc_id,
        submitted_at=sources.annual.submitted_at,
        expected_period=(date(2025, 5, 1), date(2026, 4, 30)),
        basis=basis,
        cutoff=AT,
    )
    interim_only = dict(
        owner.read_selected_interim_research(
            "1234",
            owner.SelectedEdinetResearchReader(archives, sources.interim.doc_id),
            doc_id=sources.interim.doc_id,
            submitted_at=sources.interim.submitted_at,
            expected_period=(date(2026, 5, 1), date(2027, 4, 30)),
            basis=basis,
            cutoff=AT,
        )
    ).get("interim_cash_flow")
    assert annual_only is not None
    assert interim_only is not None
    assert annual_only["period"]["reported_working_capital_facts"] == [
        _working_capital_fact(concept, "CurrentYearDuration" + suffix, annual_amount)
    ]
    assert interim_only["period"]["reported_working_capital_facts"] == [
        _working_capital_fact(concept, "InterimDuration" + suffix, interim_amount)
    ]


@pytest.mark.parametrize("basis", ["consolidated", "non_consolidated"])
def test_jgaap_consumption_tax_movements_are_separate_research_facts(tmp_path, monkeypatch, basis):
    # S100ZG1R H1 and comparative H1 native values, with synthetic receipt,
    # dates and issuer plus a deliberately synthetic annual zero/missing pair.
    refund = "jppfs_cor:DecreaseIncreaseInConsumptionTaxesRefundReceivableOpeCF"
    accrued = "jppfs_cor:IncreaseDecreaseInAccruedConsumptionTaxesOpeCF"
    suffix = "_NonConsolidatedMember" if basis == "non_consolidated" else ""
    other_suffix = "" if suffix else "_NonConsolidatedMember"
    _, _, archives, select = saved(
        tmp_path,
        monkeypatch,
        standard="Japan GAAP",
        basis=basis,
        annual_case={
            "cash_facts": {"CurrentYearDuration": [(refund, "JPY", "0"), (accrued, "JPY", "－")]}
        },
        deis={"CurrentFiscalYearEndDate": "2027-04-30"},
        cash_facts={
            "InterimDuration": [
                (refund, "JPY", "16000000"),
                (accrued, "JPY", "-2112000000"),
                ("jppfs_cor:DecreaseIncreaseInConsumptionTaxesReceivablePayableOpeCF", "JPY", "7"),
                ("issuer:IncreaseDecreaseInAccruedConsumptionTaxesOpeCF", "JPY", "9"),
            ],
            "Prior1InterimDuration": [
                (refund, "JPY", "1301000000"),
                (accrued, "JPY", "1268000000"),
            ],
        },
        extra_rows=[
            (accrued, "InterimDuration" + other_suffix, "JPY", "999"),
            (refund, "InterimInstant" + suffix, "JPY", "888"),
        ],
    )
    sources = select()["1234"]
    result = read_cash_bridge("1234", sources, archives, basis=basis, cutoff=AT)
    assert result is not None
    previous_concepts = tuple(
        tag
        for tag in owner.reported_jgaap_working_capital_concepts()
        if tag not in {refund, accrued}
    )
    with monkeypatch.context() as old:
        old.setattr(owner, "reported_jgaap_working_capital_concepts", lambda: previous_concepts)
        baseline = read_cash_bridge("1234", sources, archives, basis=basis, cutoff=AT)
    for period, context, expected in (
        ("annual", "CurrentYearDuration", {refund: 0}),
        ("interim", "InterimDuration", {refund: 16_000_000, accrued: -2_112_000_000}),
        (
            "comparative_interim",
            "Prior1InterimDuration",
            {refund: 1_301_000_000, accrued: 1_268_000_000},
        ),
    ):
        item = result["periods"][period]
        assert item.pop("reported_working_capital_facts") == [
            _working_capital_fact(concept, context + suffix, amount)
            for concept, amount in sorted(expected.items())
        ]
        assert item.pop("working_capital_read_semantics") == (
            "reported_lines_not_additive_or_normalized"
        )
    assert result == baseline
    assert result["arithmetic_fcf"] == 115


def test_actual_8769_prepaid_cash_preserves_three_source_periods(tmp_path, monkeypatch):
    # Exact WC excerpts from both original type=5 documents. The identity and
    # dates are also retained in their same-document cash_bridge excerpts.
    # Reduced ZIP and receipt clocks remain fixtures.
    _, _, native = native_edinet_store(tmp_path, monkeypatch)
    identity = {"EDINETCode": "E05648", "SecurityCode": "87690"}
    originals, filings = [], []
    for doc, dates, submitted in (
        (
            "S100YKPM",
            {"CurrentFiscalYearStartDate": "2025-04-01", "CurrentFiscalYearEndDate": "2026-03-31"},
            "2026-06-25T09:00:00+09:00",
        ),
        (
            "S100ZHCM",
            {
                "CurrentFiscalYearStartDate": "2026-04-01",
                "CurrentPeriodEndDate": "2026-09-30",
                "PreviousFiscalYearStartDate": "2025-04-01",
                "ComparativePeriodEndDate": "2025-09-30",
            },
            "2026-11-13T09:00:00+09:00",
        ),
    ):
        raw = _quoted_statement_excerpt(doc, identity=identity, periods=dates)
        item = NativeArchive.from_response(doc, 5, EdinetResponse(AT, raw))
        originals.append(item)
        filings.append(
            Filing(
                doc_id=doc,
                sha256=item.metadata.sha256,
                submitted_at=datetime.fromisoformat(submitted),
            )
        )
    archives = native.publish(originals)
    sources = CashBridgeSources(annual=filings[0], interim=filings[1])

    def read():
        got = read_cash_bridge("8769", sources, archives, basis="consolidated", cutoff=AT)
        assert got is not None
        return got

    result = read()
    with monkeypatch.context() as old:
        old.setattr(owner, "reported_jgaap_working_capital_concepts", lambda: ())
        baseline = read()
    for key, context, start, end, trade, prepaid in (
        ("annual", "CurrentYearDuration", "2025-04-01", "2026-03-31", 21_624_000, 28_458_000),
        ("interim", "InterimDuration", "2026-04-01", "2026-09-30", 130_948_000, 832_034_000),
        (
            "comparative_interim",
            "Prior1InterimDuration",
            "2025-04-01",
            "2025-09-30",
            182_414_000,
            826_523_000,
        ),
    ):
        period = result["periods"][key]
        assert (period["start"], period["end"]) == (start, end)
        assert period.pop("reported_working_capital_facts") == [
            _working_capital_fact(_JP_RECEIVABLES, context, trade),
            _working_capital_fact(_JP_UNEARNED, context, prepaid),
        ]
        assert (
            period.pop("working_capital_read_semantics")
            == "reported_lines_not_additive_or_normalized"
        )
    assert result == baseline
    assert result["operating_cash_flow"] == 1_861_967_000
    assert result["arithmetic_fcf"] == 1_104_008_000
    assert "reported_working_capital_ttm_evidence" not in result
    # The prior FY opening unearned-revenue balance is not part of the
    # bridge's cash-balance facts or the selected H1's comparison balance.
    # It is needed to compare the actual liability stock with the CF movement.
    unearned_balance = "jppfs_cor:UnearnedRevenue"
    raw = owner.read_selected_edinet_fields(
        "8769",
        owner.SelectedEdinetResearchReader(archives, sources.interim.doc_id),
        doc_id=sources.interim.doc_id,
        document_type="160",
        submitted_at=sources.interim.submitted_at,
        expected_period=(date.fromisoformat("2026-04-01"), date.fromisoformat("2027-03-31")),
        basis="consolidated",
        cutoff=AT,
        requests=(
            (_JP_UNEARNED, "InterimDuration"),
            (_JP_UNEARNED, "Prior1InterimDuration"),
            (unearned_balance, "Prior1YearInstant"),
            (unearned_balance, "InterimInstant"),
        ),
        pinned_source=sources.interim,
    )
    assert raw is not None
    assert [v["rows"][0]["raw_value"] for v in raw["fields"]] == [
        "832034000",
        "826523000",
        "882451000",
        "1714485000",
    ]
    paired = dict(
        owner.read_edinet_pair_research(
            "8769",
            sources,
            archives,
            basis="consolidated",
            cutoff=AT,
            prior_annual_requests=(
                (_JP_UNEARNED, "CurrentYearDuration"),
                (unearned_balance, "Prior1YearInstant"),
                (unearned_balance, "CurrentYearInstant"),
            ),
        )
    )
    assert paired["cash_flow"] == read()
    annual = paired["prior_annual_source_fields"]
    assert annual["source"]["doc_id"] == sources.annual.doc_id
    assert annual["source"]["sha256"] == sources.annual.sha256
    assert [field["rows"][0]["raw_value"] for field in annual["fields"]] == [
        "28458000",
        "853992000",
        "882451000",
    ]
    assert [field["rows"][0]["unit_id"] for field in annual["fields"]] == ["JPY"] * 3
    assert annual["fields"][1]["source_context"] == "Prior1YearInstant"
    assert raw["fields"][2]["source_context"] == "Prior1YearInstant"
    # Same relative context string, but different fiscal documents: previous
    # FY opening (853.992m) is not the selected H1 opening (882.451m).
    assert annual["filing_fiscal_period"]["end"] == "2026-03-31"
    assert raw["filing_fiscal_period"]["end"] == "2027-03-31"
    assert (
        read_cash_bridge(
            "8769", sources, archives, basis="consolidated", cutoff=AT - timedelta(microseconds=1)
        )
        is None
    )


@pytest.mark.parametrize(
    ("standard", "basis"),
    [
        ("Japan GAAP", "non_consolidated"),
        ("Japan GAAP", "consolidated"),
        ("IFRS", "consolidated"),
    ],
)
def test_grant_receipts_are_period_evidence_not_an_adjusted_cash_flow(
    tmp_path, monkeypatch, standard, basis
):
    # Real research examples require the two distinct operating cash concepts:
    # FY subsidies for equipment and H1 grants, not the accrual P&L lines.
    subsidy = JGAAP + "ProceedsFromSubsidyOpeCF"
    grant = JGAAP + "ProceedsFromSubsidyIncome2OpeCF"
    suffix = "_NonConsolidatedMember" if basis == "non_consolidated" else ""
    other_scope = "" if suffix else "_NonConsolidatedMember"
    annual, current, prior = (
        "CurrentYearDuration" + suffix,
        "InterimDuration" + suffix,
        "Prior1InterimDuration" + suffix,
    )
    _, _, archives, select = saved(
        tmp_path,
        monkeypatch,
        standard=standard,
        basis=basis,
        annual_case={
            "extra_rows": [(subsidy, annual, "JPY", "300"), (grant, annual, "JPY", "100")]
        },
        deis={"CurrentFiscalYearEndDate": "2027-04-30"},
        extra_rows=[
            (grant, current, "JPY", "245"),
            (grant, current, "JPY", "245"),
            (subsidy, current, "JPY", "19"),
            (subsidy, current, "JPY", "20"),
            (grant, prior, "JPY", "-5"),
            (subsidy, prior, "USD", "12"),
            (grant, "InterimDuration" + other_scope, "JPY", "999"),
            (grant, "InterimInstant" + suffix, "JPY", "999"),
            (grant, "InterimDuration_SegmentMember" + suffix, "JPY", "999"),
            (JGAAP + "SubsidyIncome2OpeCF", current, "JPY", "-265"),
            (JGAAP + "SubsidiesReceivedInvCF", current, "JPY", "500"),
            ("issuer:ProceedsFromSubsidyIncome2OpeCF", current, "JPY", "999"),
        ],
    )
    sources = select()["1234"]
    result = read_cash_bridge("1234", sources, archives, basis=basis, cutoff=AT)
    assert result is not None
    assert result["arithmetic_fcf"] == 115
    assert result["reported_cash_ttm_evidence"] == []
    assert "reported_grant_cash_ttm_evidence" not in result

    def facts(context, values):
        return [
            {
                "source_concept": concept,
                "source_context": context,
                "amount_jpy": amount,
                "role": "operating",
                "read_semantics": "reported_grant_receipt_not_additive_or_ttm",
            }
            for concept, amount in sorted(values.items())
        ]

    expected_annual = facts(annual, {grant: 100, subsidy: 300})
    expected_current = facts(current, {grant: 245})
    expected_prior = facts(prior, {grant: -5})
    key = "reported_grant_cash_facts"
    annual_only = owner.read_annual_cash_research(
        "1234",
        archives,
        doc_id=sources.annual.doc_id,
        submitted_at=sources.annual.submitted_at,
        expected_period=(date(2025, 5, 1), date(2026, 4, 30)),
        basis=basis,
        cutoff=AT,
    )
    interim_only = dict(
        owner.read_selected_interim_research(
            "1234",
            owner.SelectedEdinetResearchReader(archives, sources.interim.doc_id),
            doc_id=sources.interim.doc_id,
            submitted_at=sources.interim.submitted_at,
            expected_period=(date(2026, 5, 1), date(2027, 4, 30)),
            basis=basis,
            cutoff=AT,
        )
    ).get("interim_cash_flow")
    assert annual_only is not None
    assert interim_only is not None
    for period, expected in (
        (result["periods"]["annual"], expected_annual),
        (result["periods"]["interim"], expected_current),
        (result["periods"]["comparative_interim"], expected_prior),
        (annual_only["period"], expected_annual),
        (interim_only["period"], expected_current),
    ):
        if standard == "Japan GAAP":
            assert sorted(period[key], key=lambda item: item["source_concept"]) == expected
        else:
            assert key not in period
        assert "reported_grant_cash_amounts" not in period
        assert not period.get("reported_cash_facts")


@pytest.mark.parametrize("basis", ["consolidated", "non_consolidated"])
def test_jgaap_working_capital_keeps_distinct_lines_and_rejects_bad_facts(
    tmp_path, monkeypatch, basis
):
    suffix = "_NonConsolidatedMember" if basis == "non_consolidated" else ""
    other_scope = "" if suffix else "_NonConsolidatedMember"
    inventory = "jppfs_cor:DecreaseIncreaseInInventoriesOpeCF"
    payables = "jppfs_cor:IncreaseDecreaseInNotesAndAccountsPayableTradeOpeCF"
    advances = "jppfs_cor:IncreaseDecreaseInAdvancesReceivedOpeCF"
    current, prior, annual = (
        "InterimDuration" + suffix,
        "Prior1InterimDuration" + suffix,
        "CurrentYearDuration" + suffix,
    )
    _, _, archives, select = saved(
        tmp_path,
        monkeypatch,
        standard="Japan GAAP",
        basis=basis,
        annual_case={"extra_rows": [(_JP_CONTRACTS, annual, "JPY", "60")]},
        extra_rows=[
            (_JP_RECEIVABLES, current, "JPY", "17"),
            (_JP_COMBINED_RECEIVABLES, current, "JPY", "21"),
            (_JP_CONTRACTS, current, "JPY", "33"),
            (_JP_UNEARNED, current, "JPY", "44"),
            (advances, current, "JPY", "55"),
            (inventory, current, "JPY", "-12"),
            (inventory, current, "JPY", "-12"),
            (payables, current, "JPY", "-"),
            (_JP_RECEIVABLES, prior, "JPY", "-4"),
            (_JP_CONTRACTS, prior, "JPY", "－"),
            (_JP_COMBINED_RECEIVABLES, prior, "JPY", "-9"),
            (_JP_COMBINED_RECEIVABLES, prior, "JPY", "-10"),
            (_JP_UNEARNED, prior, "JPY", "3"),
            (_JP_UNEARNED, prior, "USD", "3"),
            (_JP_RECEIVABLES, "InterimDuration" + other_scope, "JPY", "999"),
            (_JP_RECEIVABLES, "InterimInstant" + suffix, "JPY", "999"),
            (_JP_RECEIVABLES, "InterimDuration_SegmentMember" + suffix, "JPY", "999"),
            ("jpigp_cor:IncreaseDecreaseInContractLiabilitiesOpeCFIFRS", current, "JPY", "999"),
            ("issuer:IncreaseDecreaseInContractLiabilitiesOpeCF", current, "JPY", "999"),
        ],
    )
    result = read_cash_bridge("1234", select()["1234"], archives, basis=basis, cutoff=AT)
    assert result is not None
    assert result["arithmetic_fcf"] == 115
    assert "reported_working_capital_ttm_evidence" not in result
    assert result["reported_cash_ttm_evidence"] == []
    for key, context, expected in (
        ("annual", annual, {_JP_CONTRACTS: 60}),
        (
            "interim",
            current,
            {
                _JP_RECEIVABLES: 17,
                _JP_COMBINED_RECEIVABLES: 21,
                _JP_CONTRACTS: 33,
                _JP_UNEARNED: 44,
                advances: 55,
                inventory: -12,
                payables: 0,
            },
        ),
        ("comparative_interim", prior, {_JP_RECEIVABLES: -4}),
    ):
        period = result["periods"][key]
        assert period["reported_working_capital_facts"] == [
            _working_capital_fact(concept, context, amount)
            for concept, amount in sorted(expected.items())
        ]
        assert (
            period["working_capital_read_semantics"] == "reported_lines_not_additive_or_normalized"
        )
        assert "reported_working_capital_amounts" not in period


@pytest.mark.parametrize("basis", ["consolidated", "non_consolidated"])
def test_jgaap_working_capital_cannot_establish_missing_cfo(tmp_path, monkeypatch, basis):
    suffix = "_NonConsolidatedMember" if basis == "non_consolidated" else ""
    _, _, archives, select = saved(
        tmp_path,
        monkeypatch,
        standard="Japan GAAP",
        basis=basis,
        prior=("－", "-7", "-3"),
        extra_rows=[(_JP_CONTRACTS, "Prior1InterimDuration" + suffix, "JPY", "45")],
    )
    result = read_cash_bridge("1234", select()["1234"], archives, basis=basis, cutoff=AT)
    assert result is not None
    assert result["arithmetic_fcf"] is None
    assert "reported_working_capital_facts" not in result["periods"]["comparative_interim"]


@pytest.mark.parametrize("selected_interim_only", [False, True])
def test_actual_5252_post_period_note_keeps_original_text_without_cash_comparison(
    tmp_path, monkeypatch, capsys, selected_interim_only
):
    # Exact retained source rows only. The fixture ZIP is reconstructed from
    # the restricted excerpt, not the production archive or a new receipt.
    fixture = Path(__file__).parents[4] / "fixtures" / "edinet" / "S100ZI5K.tsv"
    with fixture.open(encoding="utf-8-sig") as handle:
        source_rows = list(DictReader(handle, delimiter="\t"))
    text = next(
        row["値"] for row in source_rows if row["要素ID"] == EDINET_POST_PERIOD_ISSUE_ELEMENT
    )
    assert len(text) == 1696
    assert "本第三者割当に係る払込みが完了" in text
    assert "35,000株" in text
    assert "20％を下回らない" in text
    assert "現在精査中" in text
    store, lists, native = native_edinet_store(tmp_path, monkeypatch)
    receipt_at = datetime.fromisoformat("2026-11-16T18:57:22.833294Z")
    item = NativeArchive.from_response(
        "S100ZI5K",
        5,
        EdinetResponse(receipt_at, csv_archive(fixture.read_text(), encoding="utf-16-le")),
    )
    archives = native.publish([item])
    snapshot = retain_edinet_input(store, lists.freeze(False), archives, selected_at=AT)
    sources = CashBridgeSources(
        annual=Filing(doc_id=FY, sha256="f" * 64, submitted_at=AT - timedelta(days=180)),
        interim=Filing(
            doc_id=item.metadata.doc_id,
            sha256=item.metadata.sha256,
            submitted_at=datetime.fromisoformat("2026-11-16T15:53:00+09:00"),
        ),
    )
    financial = GeneratedModel(
        model_id="company_financials",
        subject="5252",
        calculation_revision="retained-fixture",
        payload={
            "financial": {
                **(
                    {}
                    if selected_interim_only
                    else {"cash_bridge_sources": sources.model_dump(mode="json")}
                ),
                "consolidation_basis": "consolidated",
                "edinet_document_type": "160",
                "edinet_source_doc_id": "S100ZI5K",
                "edinet_source_submit_datetime": "2026-11-16T15:53:00+09:00",
                "edinet_reported_flows": {
                    "source_doc_id": "S100ZI5K",
                    "period_kind": "interim",
                    "consolidation_basis": "consolidated",
                    "filing_fiscal_period": {"start": "2026-04-01", "end": "2027-03-31"},
                },
            }
        },
    )
    g = generation()
    g = g.model_copy(
        update={
            "as_of": AT.date(),
            "evaluation_time": AT,
            "inputs": {**g.inputs, "edinet": snapshot},
            "subject_plan": fixture_plan((financial,)),
            "models": (financial,),
        }
    )
    db = tmp_path / "runs.sqlite"
    publish_generation(g, path=db)
    reads, decodes = [], []
    get, decode = store.get_bytes, owner.read_csv_zip_rows

    def tracked(key):
        if key.endswith(".zip"):
            reads.append(key)
        return get(key)

    def tracked_decode(raw):
        decodes.append(True)
        return decode(raw)

    monkeypatch.setattr(store, "get_bytes", tracked)
    monkeypatch.setattr(owner, "read_csv_zip_rows", tracked_decode)
    monkeypatch.setattr("baibai_engine.storage.objects.r2.Boto3R2Store", lambda **_: store)
    args = [
        "opportunity",
        "evidence",
        "--market",
        "JP",
        "--subject",
        "5252",
        "--runs-path",
        str(db),
        "--generation-id",
        g.generation_id,
        "--model",
        "company_financials",
    ]
    assert main(args) == 0
    before = json.loads(capsys.readouterr().out)
    assert "reported_post_period_events_note" not in before
    assert not reads
    assert main([*args, "--edinet-cash-flow"]) == 0
    after = json.loads(capsys.readouterr().out)
    assert len(reads) == len(decodes) == 1
    assert after["reported_post_period_events_note"] == {
        "ticker": "5252",
        "issuer": "E38474",
        "accounting_standard": "Japan GAAP",
        "consolidation_basis": "consolidated",
        "period_start": "2026-04-01",
        "period_end": "2026-09-30",
        "source_concept": EDINET_POST_PERIOD_ISSUE_ELEMENT,
        "source_context": "InterimDuration",
        "reported_text": text,
        "read_semantics": "reported_note_not_verified_event_status_or_cash",
        "source_doc_id": "S100ZI5K",
        "source_archive_sha256": item.metadata.sha256,
        "source_submitted_at": "2026-11-16T15:53:00+09:00",
        "source_received_at_utc": "2026-11-16T18:57:22.833294Z",
        "source_stored_on": "2026-11-16",
    }
    assert after["observation"] == before["observation"]
    assert after["supplemental_edinet_cash_flow"] is None
    if selected_interim_only:
        assert after["reported_edinet_interim_cash_flow"]["read_semantics"] == (
            "reported_interim_period_not_ttm_or_distributable_cash"
        )
        assert "edinet_cash_flow_unavailable" not in after
    else:
        assert after["edinet_cash_flow_unavailable"] == "incomparable_or_unproven_periods"
    assert (
        item.metadata.sha256 != "81e150a99a484f4e21cc59d10922092e1a29c04fab9a1e9264e0166bf0c75b67"
    )
    raw_args = [
        "--edinet-source-field",
        EDINET_POST_PERIOD_ISSUE_ELEMENT,
        "InterimDuration",
        "--edinet-source-field",
        EDINET_POST_PERIOD_ISSUE_ELEMENT,
        "Prior1InterimDuration",
    ]
    reads.clear()
    assert main([*args, *raw_args]) == 0
    raw = json.loads(capsys.readouterr().out)
    fields = raw.pop("reported_edinet_source_fields")
    assert raw == before
    assert len(reads) == 1
    assert fields["filing_fiscal_period"] == {"start": "2026-04-01", "end": "2027-03-31"}
    assert fields["reported_current_period_end"] == "2026-09-30"
    assert fields["source"] == {
        **item.metadata.model_dump(mode="json"),
        "submitted_at": "2026-11-16T15:53:00+09:00",
    }
    assert fields["fields"][0]["rows"][0]["raw_value"] == text
    assert fields["fields"][0]["rows"][0]["unit_id"] == "－"
    assert fields["fields"][0]["rows"][0]["reported_consolidation"] == "その他"
    assert fields["fields"][1]["rows"] == []
    assert "label_matches" not in fields
    reads.clear()
    assert main([*args, *raw_args, "--edinet-cash-flow"]) == 0
    combined = json.loads(capsys.readouterr().out)
    assert combined.pop("reported_edinet_source_fields") == fields
    assert combined == after
    assert len(reads) == 1

    # Discover an unknown QName by the source's actual item label only. A
    # second matching context is deliberately absent. Raw share counts and
    # dash/notes stay raw, including multiple QNames for one label fragment.
    labels = [
        ("重要な後発事象", "InterimDuration"),
        ("重要な後発事象", "Prior1InterimDuration"),
        ("自己株式等", "InterimInstant"),
        ("重要な.*", "InterimDuration"),  # literal, not a pattern
    ]
    label_args = [arg for query in labels for arg in ("--edinet-source-label", *query)]
    db_before = db.read_bytes()
    reads.clear()
    decodes.clear()
    assert main([*args, *label_args]) == 0
    result = json.loads(capsys.readouterr().out)
    discovered = result.pop("reported_edinet_source_fields")
    matches = discovered.pop("label_matches")
    assert result == before
    assert discovered == {**fields, "fields": []}
    assert len(reads) == len(decodes) == 1
    assert reads[0].endswith(item.metadata.sha256 + ".zip")
    assert matches[0] == {
        "source_label_contains": labels[0][0],
        "source_context": "InterimDuration",
        "rows": [
            {"source_concept": EDINET_POST_PERIOD_ISSUE_ELEMENT, **fields["fields"][0]["rows"][0]}
        ],
    }
    assert matches[1] == {
        "source_label_contains": labels[1][0],
        "source_context": "Prior1InterimDuration",
        "rows": [],
    }
    assert [
        (row["source_concept"], row["raw_value"], row["unit_id"]) for row in matches[2]["rows"]
    ] == [
        ("jpcrp_cor:NumberOfSharesHeldInOwnNameTreasurySharesEtc", "200", "shares"),
        ("jpcrp_cor:NumberOfSharesHeldInOthersNamesTreasurySharesEtc", "－", "shares"),
        ("jpcrp_cor:TotalNumberOfSharesHeldTreasurySharesEtc", "200", "shares"),
    ]
    assert matches[3]["rows"] == []
    reads.clear()
    decodes.clear()
    assert main([*args[:-2], *label_args]) == 0  # full issuer evidence, no --model
    full = json.loads(capsys.readouterr().out)
    assert full.pop("reported_edinet_source_fields") == {
        **discovered,
        "label_matches": matches,
    }
    assert full["models"] == [before["observation"]]
    assert len(reads) == len(decodes) == 1
    reads.clear()
    decodes.clear()
    assert main([*args, *raw_args, *label_args, "--edinet-cash-flow"]) == 0
    result = json.loads(capsys.readouterr().out)
    discovered = result.pop("reported_edinet_source_fields")
    assert discovered.pop("label_matches") == matches
    assert discovered == fields
    assert result == after
    assert len(reads) == len(decodes) == 1
    assert db.read_bytes() == db_before


@pytest.mark.parametrize(
    "case",
    [
        "exact",
        "duplicate",
        "missing",
        "empty",
        "wrong_context",
        "wrong_unit",
        "conflict",
        "unit_conflict",
        "ifrs",
        "standalone",
        "unknown_period",
        "annual_only",
        "later_receipt",
        "earlier_than_submission",
        "legacy_receipt",
        "wrong_source",
    ],
)
def test_post_period_note_scope_and_cash_arithmetic_are_independent(tmp_path, monkeypatch, case):
    concept = EDINET_POST_PERIOD_ISSUE_ELEMENT
    # Preserve exact whitespace and avoid interpreting planned/actual wording.
    text = "　2026年11月２日決議、12月予定。 "
    fact = (concept, "InterimDuration", "－", text)
    rows = {
        "duplicate": [fact, fact],
        "missing": [],
        "empty": [(concept, "InterimDuration", "－", "　 ")],
        "wrong_context": [(concept, "Prior1InterimDuration", "－", text)],
        "wrong_unit": [(concept, "InterimDuration", "JPY", text)],
        "conflict": [fact, (concept, "InterimDuration", "－", "契約済み")],
        "unit_conflict": [fact, (concept, "InterimDuration", "JPY", text)],
        "annual_only": [],
    }.get(case, [fact])
    standard = "IFRS" if case == "ifrs" else "Japan GAAP"
    basis = "non_consolidated" if case == "standalone" else "consolidated"
    _, _, archives, select = saved(
        tmp_path,
        monkeypatch,
        standard=standard,
        basis=basis,
        deis={} if case == "unknown_period" else {"TypeOfCurrentPeriod": "HY"},
        extra_rows=rows,
        annual_case={"extra_rows": [(concept, "CurrentYearDuration", "－", text)]}
        if case == "annual_only"
        else None,
        receipt_at=AT - timedelta(days=6) if case == "earlier_than_submission" else AT,
        receipt_time_known=case != "legacy_receipt",
    )
    if case == "earlier_than_submission":
        assert select() == {}
        sources = _synthetic_pinned_pair(archives)
    else:
        sources = select()["1234"]
    if case == "wrong_source":
        sources = sources.model_copy(
            update={"interim": sources.interim.model_copy(update={"sha256": "f" * 64})}
        )
    cutoff = AT - timedelta(microseconds=1) if case == "later_receipt" else AT
    results = dict(
        owner.read_edinet_pair_research("1234", sources, archives, basis=basis, cutoff=cutoff)
    )
    if case in {"exact", "duplicate", "legacy_receipt"}:
        note = results.pop("post_period_events_note")
        assert note["reported_text"] == text
        assert note["source_context"] == "InterimDuration"
        assert note["source_archive_sha256"] == sources.interim.sha256
        assert note["source_received_at_utc"] == (
            None if case == "legacy_receipt" else "2026-12-10T00:00:00Z"
        )
    assert "post_period_events_note" not in results
    if case in {"later_receipt", "earlier_than_submission", "wrong_source"}:
        assert not results
        return
    cf = results["cash_flow"]
    assert (
        cf["operating_cash_flow"],
        cf["ppe_acquisitions"],
        cf["intangible_acquisitions"],
        cf["arithmetic_fcf"],
    ) == (140, 20, 5, 115)
    assert cf == read_cash_bridge("1234", sources, archives, basis=basis, cutoff=cutoff)
    assert "reported_text" not in json.dumps(cf)
    if case == "exact":
        # The independent control omits only the note row. The two source
        # ZIPs must have different identities; every other cash field is equal.
        _, _, control_archives, control_select = saved(
            tmp_path / "no-note",
            monkeypatch,
            standard=standard,
            basis=basis,
            deis={"TypeOfCurrentPeriod": "HY"},
        )
        control_sources = control_select()["1234"]
        control = read_cash_bridge(
            "1234", control_sources, control_archives, basis=basis, cutoff=cutoff
        )
        assert control is not None
        assert cf["sources"]["interim"]["sha256"] != control["sources"]["interim"]["sha256"]
        cf["sources"]["interim"]["sha256"] = control["sources"]["interim"]["sha256"]
        assert cf == control


@pytest.mark.parametrize(
    "case",
    [
        "exact",
        "interim_metadata_end",
        "pair_missing",
        "period_mismatch",
        "bad_pair_sha",
        "bad_annual_sha",
        "wrong_annual_issuer",
        "annual_amendment",
        "annual_wrong_type",
        "annual_wrong_period",
        "annual_nonannual",
        "annual_wrong_standard",
        "annual_wrong_basis",
        "prior_period_missing",
        "annual_early_receipt",
        "annual_forbidden",
        "fallback_wrong_ticker",
        "fallback_wrong_scope",
        "fallback_wrong_period_kind",
        "fallback_selected_period",
        "fallback_selected_doc",
        "fallback_selected_basis",
        "fallback_correction",
        "annual_missing_body",
        "missing_body",
        "decode_failure",
        "wrong_model_doc",
        "correction",
    ],
)
def test_exact_selected_fields_share_one_current_read_with_existing_cash(
    tmp_path, monkeypatch, capsys, case
):
    from baibai_engine.data_collection.providers.edinet.archive_native import _body_key

    concept = _SOFTWARE
    extension = "issuer:NamedSoftwareCash"
    label = "ソフトウェア取得"
    # Deliberately ambiguous raw cells: not a production disclosure or an amount to use.
    raw_cells = [("JPY", "0"), ("JPY", ""), ("shares", "－"), ("JPY", "-4"), ("JPY", "-4")]
    store, lists, archives, select = saved(
        tmp_path,
        monkeypatch,
        standard="Japan GAAP",
        basis="consolidated",
        deis={
            "CurrentFiscalYearEndDate": "2027-04-30",
            "TypeOfCurrentPeriod": "HY",
            **{
                "prior_period_missing": {"ComparativePeriodEndDate": ""},
                "fallback_wrong_ticker": {"SecurityCode": "99990"},
                "fallback_wrong_scope": {"WhetherConsolidatedFinancialStatementsArePrepared": ""},
                "fallback_wrong_period_kind": {"TypeOfCurrentPeriod": "FY"},
            }.get(case, {}),
        },
        item_labels={concept: label, extension: label + "・個別開示"},
        annual_receipt_at=datetime(2026, 6, 30, tzinfo=UTC)
        if case == "annual_early_receipt"
        else None,
        annual_case={
            "deis": {
                "wrong_annual_issuer": {"EDINETCode": "E9999"},
                "annual_amendment": {"AmendmentFlag": "true"},
                "annual_wrong_type": {"TypeOfCurrentPeriod": "HY"},
                "annual_wrong_period": {"CurrentFiscalYearStartDate": "2025-05-02"},
                "annual_nonannual": {"CurrentFiscalYearStartDate": "2025-02-01"},
                "annual_wrong_standard": {"AccountingStandards": "IFRS"},
                "annual_wrong_basis": {
                    "WhetherConsolidatedFinancialStatementsArePrepared": "false"
                },
            }.get(case, {}),
            "item_labels": {concept: label, extension: label + "・個別開示"},
            "extra_rows": [
                (concept, "CurrentYearDuration", "JPY", "-29"),
                (concept, "CurrentYearDuration", "JPY", "－"),
                (extension, "CurrentYearDuration", "JPY", "-41"),
            ],
        },
        extra_rows=[
            (_FINANCE_LEASE, "InterimDuration", "JPY", "-31"),
            (_FINANCE_LEASE, "Prior1InterimDuration", "JPY", "-99"),
            *((concept, "InterimDuration", unit, value) for unit, value in raw_cells),
            (concept, "Prior1InterimDuration", "JPY", "-17"),
            (extension, "InterimDuration", "JPY", "18"),
            (extension, "InterimDuration_NonConsolidatedMember", "JPY", "99"),
        ],
    )
    if case == "annual_early_receipt":
        assert select() == {}
        pair = _synthetic_pinned_pair(archives)
    else:
        pair = select()["1234"]
    real_pair = pair
    if case == "bad_pair_sha":
        pair = pair.model_copy(
            update={"interim": pair.interim.model_copy(update={"sha256": "f" * 64})}
        )
    elif case == "bad_annual_sha" or case.startswith("fallback_"):
        pair = pair.model_copy(
            update={"annual": pair.annual.model_copy(update={"sha256": "f" * 64})}
        )
    snapshot = retain_edinet_input(store, lists.freeze(False), archives, selected_at=AT)
    selected_doc = FY if case in {"wrong_model_doc", "fallback_selected_doc"} else H
    metadata_end = {
        "period_mismatch": "2027-04-29",
        "fallback_selected_period": "2027-04-29",
        "interim_metadata_end": "2026-10-31",
    }.get(case, "2027-04-30")
    financial = GeneratedModel(
        model_id="company_financials",
        subject="1234",
        calculation_revision="fixture",
        payload={
            "financial": {
                "consolidation_basis": "consolidated",
                **(
                    {"cash_bridge_sources": pair.model_dump(mode="json")}
                    if case != "pair_missing"
                    else {}
                ),
                "edinet_document_type": "170"
                if case in {"correction", "fallback_correction"}
                else "160",
                "edinet_source_doc_id": selected_doc,
                "edinet_source_submit_datetime": pair.interim.submitted_at.isoformat(),
                "edinet_reported_flows": {
                    "source_doc_id": H,
                    "period_kind": "interim",
                    "consolidation_basis": "non_consolidated"
                    if case == "fallback_selected_basis"
                    else "consolidated",
                    "filing_fiscal_period": {
                        "start": "2026-05-01",
                        "end": metadata_end,
                    },
                },
            }
        },
    )
    g = generation().model_copy(
        update={
            "as_of": AT.date(),
            "evaluation_time": AT,
            "inputs": {**generation().inputs, "edinet": snapshot},
            "subject_plan": fixture_plan((financial,)),
            "models": (financial,),
        }
    )
    db = tmp_path / "runs.sqlite"
    publish_generation(g, path=db)
    reads, decodes = [], []
    get, decode = store.get_bytes, owner.read_csv_zip_rows

    def tracked(key):
        if key.endswith(".zip"):
            reads.append(key)
        if case == "annual_forbidden" and key == _body_key(real_pair.annual.sha256):
            from baibai_engine.storage.objects.r2 import R2Error

            raise R2Error("fixture annual forbidden", http_status=403)
        return get(key)

    def tracked_decode(raw):
        decodes.append(True)
        if case == "decode_failure":
            from baibai_engine.data_collection.providers.edinet.models import EDINETProviderError

            raise EDINETProviderError("csv_parse_failed")
        return decode(raw)

    monkeypatch.setattr(store, "get_bytes", tracked)
    monkeypatch.setattr(owner, "read_csv_zip_rows", tracked_decode)
    monkeypatch.setattr("baibai_engine.storage.objects.r2.Boto3R2Store", lambda **_: store)
    if case == "missing_body":
        store.delete_object(_body_key(real_pair.interim.sha256))
    elif case == "annual_missing_body":
        store.delete_object(_body_key(real_pair.annual.sha256))
    args = [
        "opportunity",
        "evidence",
        "--market",
        "JP",
        "--subject",
        "1234",
        "--model",
        "company_financials",
        "--generation-id",
        g.generation_id,
        "--runs-path",
        str(db),
    ]
    assert main([*args, "--edinet-cash-flow"]) == 0
    cash_only = json.loads(capsys.readouterr().out)
    original_reads, original_decodes = len(reads), len(decodes)
    fallback_cases = {
        "bad_annual_sha",
        "wrong_annual_issuer",
        "annual_wrong_period",
        "annual_nonannual",
        "annual_wrong_standard",
        "annual_wrong_basis",
        "prior_period_missing",
        "annual_early_receipt",
        "annual_missing_body",
        "annual_forbidden",
    }
    if case in fallback_cases | {"pair_missing"}:
        assert cash_only["supplemental_edinet_cash_flow"] is None
        interim = cash_only["reported_edinet_interim_cash_flow"]
        assert interim["source"]["doc_id"] == real_pair.interim.doc_id
        assert interim["source"]["sha256"] == real_pair.interim.sha256
        assert interim["source_selection_at"] == AT.isoformat()
        assert interim["period"]["start"] == "2026-05-01"
        assert interim["period"]["end"] == "2026-10-31"
        assert interim["period"]["reported_financing_cash_facts"] == [
            _financing_fact(_FINANCE_LEASE, "InterimDuration", -31)
        ]
        assert interim["read_semantics"] == "reported_interim_period_not_ttm_or_distributable_cash"
        assert "amounts" not in interim["period"]
        if case in fallback_cases:
            assert cash_only["edinet_cash_flow_unavailable"] == (
                "retained_source_read_failed"
                if case in {"annual_missing_body", "annual_forbidden"}
                else "incomparable_or_unproven_periods"
            )
        else:
            assert "edinet_cash_flow_unavailable" not in cash_only
    else:
        assert "reported_edinet_interim_cash_flow" not in cash_only
        if case.startswith("fallback_"):
            assert cash_only["supplemental_edinet_cash_flow"] is None
    reads.clear()
    decodes.clear()
    raw_args = [
        "--edinet-source-field",
        concept,
        "InterimDuration",
        "--edinet-source-field",
        concept,
        "Prior1InterimDuration",
        "--edinet-source-field",
        concept,
        "CurrentYearDuration",
    ]
    label_args = ["--edinet-source-label", label, "InterimDuration"]
    assert main([*args, "--edinet-cash-flow", *raw_args, *label_args]) == 0
    combined = json.loads(capsys.readouterr().out)
    fields = combined.pop("reported_edinet_source_fields")
    if case in {
        "exact",
        "interim_metadata_end",
        "pair_missing",
        "bad_annual_sha",
        "wrong_annual_issuer",
        "annual_amendment",
        "annual_wrong_type",
        "annual_wrong_period",
        "annual_nonannual",
        "annual_wrong_standard",
        "annual_wrong_basis",
        "prior_period_missing",
        "annual_early_receipt",
        "annual_missing_body",
        "annual_forbidden",
    }:
        assert fields["fields"] == [
            {
                "source_concept": concept,
                "source_context": "InterimDuration",
                "rows": [
                    {"raw_value": value, "unit_id": unit, "item_label": label}
                    for unit, value in raw_cells
                ],
            },
            {
                "source_concept": concept,
                "source_context": "Prior1InterimDuration",
                "rows": [{"raw_value": "-17", "unit_id": "JPY", "item_label": label}],
            },
            {"source_concept": concept, "source_context": "CurrentYearDuration", "rows": []},
        ]
        assert fields["label_matches"] == [
            {
                "source_label_contains": label,
                "source_context": "InterimDuration",
                "rows": [
                    *(
                        {
                            "source_concept": concept,
                            "raw_value": value,
                            "unit_id": unit,
                            "item_label": label,
                        }
                        for unit, value in raw_cells
                    ),
                    {
                        "source_concept": extension,
                        "raw_value": "18",
                        "unit_id": "JPY",
                        "item_label": label + "・個別開示",
                    },
                ],
            }
        ]
        assert fields["reported_current_period_end"] == "2026-10-31"
        assert fields["filing_fiscal_period"]["end"] == metadata_end
        assert fields["source"]["sha256"] == real_pair.interim.sha256
        assert len(reads) == (
            1
            if case
            in {"pair_missing", "bad_annual_sha", "annual_early_receipt", "prior_period_missing"}
            else 2
        )
        assert len(decodes) == (
            1
            if case
            in {
                "pair_missing",
                "bad_annual_sha",
                "annual_missing_body",
                "annual_early_receipt",
                "prior_period_missing",
                "annual_forbidden",
            }
            else 2
        )
    else:
        assert fields is None
        assert combined.pop("edinet_source_fields_unavailable") in {
            "no_selected_retained_source",
            "unproven_selected_source_scope",
            "retained_source_read_failed",
        }
        assert len(reads) == original_reads
        assert len(decodes) == original_decodes
    assert len(reads) == len(set(reads))
    assert combined == cash_only

    # The same requests may explicitly include the fixed preceding annual.
    # It is not inferred from current fiscal metadata and must not add reads.
    combined_reads, combined_decodes = list(reads), len(decodes)
    reads.clear()
    decodes.clear()
    assert (
        main(
            [
                *args,
                "--edinet-cash-flow",
                *raw_args,
                *label_args,
                "--edinet-source-prior-annual",
                "--edinet-source-label",
                label,
                "CurrentYearDuration",
            ]
        )
        == 0
    )
    paired = json.loads(capsys.readouterr().out)
    annual = paired.pop("reported_edinet_prior_annual_source_fields")
    current = paired.pop("reported_edinet_source_fields")
    if current is not None:
        assert current["label_matches"].pop() == {
            "source_label_contains": label,
            "source_context": "CurrentYearDuration",
            "rows": [],
        }
    else:
        assert paired.pop("edinet_source_fields_unavailable")
    assert current == fields
    assert reads == combined_reads
    assert len(decodes) == combined_decodes
    if case in {"exact", "interim_metadata_end"}:
        assert annual["source"]["sha256"] == real_pair.annual.sha256
        assert annual["source"]["doc_id"] == real_pair.annual.doc_id
        assert annual["filing_fiscal_period"] == {"start": "2025-05-01", "end": "2026-04-30"}
        assert annual["source_selection_at"] == current["source_selection_at"]
        assert annual["fields"][0]["rows"] == annual["fields"][1]["rows"] == []
        assert annual["fields"][2]["rows"] == [
            {"raw_value": "-29", "unit_id": "JPY", "item_label": label},
            {"raw_value": "－", "unit_id": "JPY", "item_label": label},
        ]
        assert annual["label_matches"][0]["rows"] == []
        assert annual["label_matches"][1]["rows"] == [
            *({"source_concept": concept, **row} for row in annual["fields"][2]["rows"]),
            {
                "source_concept": extension,
                "raw_value": "-41",
                "unit_id": "JPY",
                "item_label": label + "・個別開示",
            },
        ]
        # Both full-issuer and single-model evidence expose the same raw sources.
        reads.clear()
        decodes.clear()
        index = args.index("--model")
        assert (
            main(
                [
                    *args[:index],
                    *args[index + 2 :],
                    "--edinet-cash-flow",
                    *raw_args,
                    *label_args,
                    "--edinet-source-prior-annual",
                    "--edinet-source-label",
                    label,
                    "CurrentYearDuration",
                ]
            )
            == 0
        )
        full = json.loads(capsys.readouterr().out)
        assert full["reported_edinet_prior_annual_source_fields"] == annual
        full_current = full["reported_edinet_source_fields"]
        full_current["label_matches"].pop()
        assert full_current == fields
        assert full["supplemental_edinet_cash_flow"] == cash_only["supplemental_edinet_cash_flow"]
        assert full["models"] == [cash_only["observation"]]
        assert reads == combined_reads
        assert len(decodes) == combined_decodes
    else:
        assert annual is None
        reason = paired.pop("edinet_prior_annual_source_fields_unavailable")
        if case == "pair_missing":
            assert reason == "no_eligible_retained_source_pair"
        elif case in {"annual_amendment", "annual_wrong_type"}:
            assert reason == "unproven_prior_annual_source_scope"
            assert cash_only["supplemental_edinet_cash_flow"] is not None
        elif case == "annual_early_receipt":
            assert reason == "incomparable_or_unproven_periods"
            assert cash_only["supplemental_edinet_cash_flow"] is None
        elif case in {"annual_missing_body", "annual_forbidden"}:
            assert reason == "retained_source_read_failed"
        elif case in {
            "bad_annual_sha",
            "wrong_annual_issuer",
            "annual_wrong_period",
            "annual_nonannual",
            "annual_wrong_standard",
            "annual_wrong_basis",
            "prior_period_missing",
        }:
            assert reason == "incomparable_or_unproven_periods"
        else:
            assert reason
    assert paired == cash_only


@pytest.mark.parametrize(
    ("ticker", "annual_doc", "interim_doc", "concept", "label", "annual", "interim", "prior"),
    [
        (
            "8218",
            "S100YJBF",
            "S100ZHHO",
            "DecreaseIncreaseInPrepaidExpensesOpeCF",
            "前払費用の増減額（△は増加）",
            311_000_000,
            -1_190_000_000,
            -1_007_000_000,
        ),
        (
            "3173",
            "S100YCYQ",
            "S100ZGHL",
            "DecreaseIncreaseInAdvancePaymentsOpeCF",
            "前渡金の増減額（△は増加）",
            None,
            -1_059_000_000,
            -515_000_000,
        ),
    ],
)
def test_prior_annual_raw_fields_preserve_disclosure_amount_or_absence(
    tmp_path, monkeypatch, ticker, annual_doc, interim_doc, concept, label, annual, interim, prior
):
    # Reconstructed public statement rows, not actual retained type-5 originals:
    # 8218 FY/H1 S100YJBF p80, S100ZHHO p17; 3173 FY/H1 S100YCYQ p65,
    # S100ZGHL p13 (FY only has Other, not a separate advance-payment line).
    # FSA 2026 JGAAP taxonomy lists these two standard financing-independent
    # cash-flow concepts. Actual archive tags/clock, issuer code and other
    # synthetic cash values are not asserted to match the public filing.
    _, _, native = native_edinet_store(tmp_path, monkeypatch)
    qname = "jppfs_cor:" + concept
    docs = (
        (
            annual_doc,
            True,
            {
                "CurrentFiscalYearStartDate": "2025-04-01",
                "CurrentFiscalYearEndDate": "2026-03-31",
                "TypeOfCurrentPeriod": "FY",
            },
            [] if annual is None else [(qname, "CurrentYearDuration", "JPY", str(annual))],
            "2026-07-01T15:00:00+09:00",
        ),
        (
            interim_doc,
            False,
            {
                "CurrentFiscalYearStartDate": "2026-04-01",
                "CurrentFiscalYearEndDate": "2027-03-31",
                "CurrentPeriodEndDate": "2026-09-30",
                "PreviousFiscalYearStartDate": "2025-04-01",
                "ComparativePeriodEndDate": "2025-09-30",
                "TypeOfCurrentPeriod": "HY",
            },
            [
                (qname, "InterimDuration", "JPY", str(interim)),
                (qname, "Prior1InterimDuration", "JPY", str(prior)),
            ],
            "2026-12-05T15:00:00+09:00",
        ),
    )
    originals, sources = [], []
    for doc, is_annual, periods, rows, submitted in docs:
        raw = body(
            is_annual,
            standard="Japan GAAP",
            basis="consolidated",
            deis={"SecurityCode": ticker + "0", **periods},
            extra_rows=rows,
            item_labels={qname: label},
        )
        item = NativeArchive.from_response(doc, 5, EdinetResponse(AT, raw))
        originals.append(item)
        sources.append(
            Filing(
                doc_id=doc,
                sha256=item.metadata.sha256,
                submitted_at=datetime.fromisoformat(submitted),
            )
        )
    archives = native.publish(originals)
    pair = CashBridgeSources(annual=sources[0], interim=sources[1])
    reader = owner.SelectedEdinetResearchReader(archives, interim_doc)
    requests = tuple(
        (qname, context)
        for context in ("CurrentYearDuration", "InterimDuration", "Prior1InterimDuration")
    )
    current = owner.read_selected_edinet_fields(
        ticker,
        reader,
        doc_id=interim_doc,
        document_type="160",
        submitted_at=pair.interim.submitted_at,
        expected_period=(date(2026, 4, 1), date(2027, 3, 31)),
        basis="consolidated",
        cutoff=AT,
        requests=requests,
        pinned_source=pair.interim,
    )
    assert current is not None
    assert [f["rows"] for f in current["fields"]] == [
        [],
        [{"raw_value": str(interim), "unit_id": "JPY", "item_label": label}],
        [{"raw_value": str(prior), "unit_id": "JPY", "item_label": label}],
    ]
    paired = dict(
        owner.read_edinet_pair_research(
            ticker,
            pair,
            archives,
            basis="consolidated",
            cutoff=AT,
            reader=reader,
            prior_annual_requests=requests,
            prior_annual_labels=((label, "CurrentYearDuration"),),
        )
    )
    prior_fields = paired.pop("prior_annual_source_fields")
    expected = (
        []
        if annual is None
        else [{"raw_value": str(annual), "unit_id": "JPY", "item_label": label}]
    )
    assert prior_fields["source"]["doc_id"] == annual_doc
    assert [field["rows"] for field in prior_fields["fields"]] == [expected, [], []]
    assert prior_fields["label_matches"][0]["rows"] == [
        {"source_concept": qname, **row} for row in expected
    ]
    assert paired["cash_flow"] == read_cash_bridge(
        ticker, pair, archives, basis="consolidated", cutoff=AT
    )
    assert paired["cash_flow"]["arithmetic_fcf"] == 115
    assert "reported_working_capital_facts" not in paired["cash_flow"]["periods"]["annual"]


@pytest.mark.parametrize(
    "requests",
    [
        [["jppfs_cor:*", "InterimDuration"]],
        [["issuer:Fact", "InterimDuration"]],
        [["jpcrp040300-ssr_E34866-000:*", "InterimInstant"]],
        [["jpcrp040300-ssr_E3486-000:LeaseLiabilitiesNewCL", "InterimInstant"]],
        [["jpcrp040300-ssr_E34866-00:LeaseLiabilitiesNewCL", "InterimInstant"]],
        [["jpcrp040300-xxx_E34866-000:LeaseLiabilitiesNewCL", "InterimInstant"]],
        [["jpcrp040300-ssr_E34866-000:LeaseLiabilitiesNewCL", "Interim*"]],
        [["jppfs_cor:Fact", "*"], ["jppfs_cor:Fact", "InterimDuration"]],
        [["jppfs_cor:Fact", "InterimDuration"], ["jppfs_cor:Fact", "InterimDuration"]],
    ],
)
def test_selected_field_requests_are_literal_and_have_no_wildcard_or_duplicate(requests):
    with pytest.raises(ValueError, match="EDINET source field"):
        owner.source_field_requests(requests)


@pytest.mark.parametrize(
    ("issuer", "local", "amounts", "repayment", "paid"),
    [
        (
            "E34866",
            "LeaseLiabilitiesNew",
            (191_713_000, 591_602_000),
            "jpcrp040300-ssr_E34866-000:RepaymentsOfLeaseLiabilitiesNewFinCF",
            -78_450_000,
        ),
        (
            "E33390",
            "LeaseLiabilities",
            (2_057_382_000, 2_545_567_000),
            "jppfs_cor:RepaymentsOfLeaseObligationsFinCF",
            -1_026_258_000,
        ),
    ],
)
def test_selected_issuer_qnames_are_literal_raw_cells_even_without_item_labels(
    tmp_path, monkeypatch, issuer, local, amounts, repayment, paid
):
    # Public 7064 S100Z13E / 3994 S100YQ0S reported current lease values;
    # all other cells, periods, receipt identities and annual extension synthetic.
    prefix = f"jpcrp040300-ssr_{issuer}-000:"
    current_qnames = [prefix + local + maturity for maturity in ("CL", "NCL")]
    annual_qname = f"jpcrp030000-asr_{issuer}-000:{local}CL"
    foreign_qname = "jpcrp040300-ssr_E99999-000:" + local + "CL"
    store, _, archives, select = saved(
        tmp_path,
        monkeypatch,
        standard="Japan GAAP",
        basis="consolidated",
        deis={"EDINETCode": issuer, "CurrentFiscalYearEndDate": "2027-04-30"},
        item_labels={},
        extra_rows=[
            *(
                (qname, "InterimInstant", "JPY", str(amount))
                for qname, amount in zip(current_qnames, amounts, strict=True)
            ),
            (repayment, "InterimDuration", "JPY", str(paid)),
            (repayment, "Prior1InterimDuration", "JPY", "－"),
            (current_qnames[0], "InterimInstant_NonConsolidatedMember", "JPY", "999"),
            (foreign_qname, "InterimInstant", "JPY", "999"),
        ],
        annual_case={
            "deis": {"EDINETCode": issuer},
            "item_labels": {},
            "extra_rows": [(annual_qname, "CurrentYearInstant", "JPY", "42")],
        },
    )
    pair = select()["1234"]
    baseline = read_cash_bridge("1234", pair, archives, basis="consolidated", cutoff=AT)
    reads = []
    get = store.get_bytes

    def tracked(key):
        if key.endswith(".zip"):
            reads.append(key)
        return get(key)

    monkeypatch.setattr(store, "get_bytes", tracked)
    reader = owner.SelectedEdinetResearchReader(archives, H)
    requests = owner.source_field_requests(
        [
            *((qname, "InterimInstant") for qname in current_qnames),
            (repayment, "InterimDuration"),
            (repayment, "Prior1InterimDuration"),
            (annual_qname, "CurrentYearInstant"),
        ]
    )

    def current(requests):
        return owner.read_selected_edinet_fields(
            "1234",
            reader,
            doc_id=H,
            document_type="160",
            submitted_at=pair.interim.submitted_at,
            expected_period=(date(2026, 5, 1), date(2027, 4, 30)),
            basis="consolidated",
            cutoff=AT,
            requests=requests,
            pinned_source=pair.interim,
        )

    def cell(value):
        return [{"raw_value": str(value), "unit_id": "JPY", "item_label": ""}]

    raw = current(requests)
    assert raw["issuer"] == issuer
    assert raw["source"]["sha256"] == pair.interim.sha256
    assert [field["source_concept"] for field in raw["fields"]] == [
        *current_qnames,
        repayment,
        repayment,
        annual_qname,
    ]
    assert [field["rows"] for field in raw["fields"]] == [
        *map(cell, amounts),
        cell(paid),
        cell("－"),
        [],
    ]
    # Even a literal foreign issuer row physically present in the selected ZIP
    # does not make it an eligible exact issuer request.
    assert current(owner.source_field_requests([(foreign_qname, "InterimInstant")])) is None
    paired = dict(
        owner.read_edinet_pair_research(
            "1234",
            pair,
            archives,
            basis="consolidated",
            cutoff=AT,
            reader=reader,
            prior_annual_requests=requests,
        )
    )
    prior = paired.pop("prior_annual_source_fields")
    assert [field["rows"] for field in prior["fields"]] == [[], [], [], [], cell(42)]
    assert prior["source"]["sha256"] == pair.annual.sha256
    assert paired["cash_flow"] == baseline
    assert paired["cash_flow"]["arithmetic_fcf"] == 115
    assert len(reads) == len(set(reads)) == 2


@pytest.mark.parametrize(
    "requests",
    [
        [["", "InterimDuration"]],
        [["  ", "InterimDuration"]],
        [["自己株式", "*"]],
        [["自己株式", "InterimDuration"], ["自己株式", "InterimDuration"]],
    ],
)
def test_selected_label_requests_require_nonempty_literal_and_exact_context(requests):
    with pytest.raises(ValueError, match="EDINET source label"):
        owner.source_label_requests(requests)


@pytest.mark.parametrize(
    ("case", "expected_reads"),
    [
        ("wrong_ticker", 1),
        ("wrong_basis", 1),
        ("wrong_standard", 1),
        ("future_cutoff", 0),
        ("future_submission", 0),
        ("earlier_receipt", 0),
        ("wrong_fiscal_period", 1),
        ("wrong_current_period", 1),
        ("wrong_dei_type", 1),
        ("amended", 1),
        ("wrong_pinned_sha", 0),
        ("wrong_selected_doc", 0),
        ("no_type5_archive", 0),
    ],
)
def test_selected_field_reader_rejects_unproven_source_without_fallback(
    tmp_path, monkeypatch, case, expected_reads
):
    store, _, archives, _ = saved(
        tmp_path,
        monkeypatch,
        standard="Japan GAAP",
        basis="consolidated",
        deis={
            "CurrentFiscalYearEndDate": "2027-04-30",
            "CurrentPeriodEndDate": "2027-04-30"
            if case == "wrong_current_period"
            else "2026-10-31",
            "TypeOfCurrentPeriod": "FY" if case == "wrong_dei_type" else "HY",
            "AmendmentFlag": "true" if case == "amended" else "false",
            **({"AccountingStandards": "US GAAP"} if case == "wrong_standard" else {}),
        },
        receipt_at=AT - timedelta(days=6) if case == "earlier_receipt" else AT,
    )
    doc_id = "S100NONE" if case == "no_type5_archive" else H
    reader = owner.SelectedEdinetResearchReader(
        archives, FY if case == "wrong_selected_doc" else doc_id
    )
    reads = []
    get = store.get_bytes

    def tracked(key):
        if key.endswith(".zip"):
            reads.append(key)
        return get(key)

    monkeypatch.setattr(store, "get_bytes", tracked)
    result = owner.read_selected_edinet_fields(
        "9999" if case == "wrong_ticker" else "1234",
        reader,
        doc_id=doc_id,
        document_type="160",
        submitted_at=AT + timedelta(seconds=1)
        if case == "future_submission"
        else datetime(2026, 12, 5, tzinfo=UTC),
        expected_period=(
            date.fromisoformat("2026-05-01"),
            date.fromisoformat("2027-04-29" if case == "wrong_fiscal_period" else "2027-04-30"),
        ),
        basis="non_consolidated" if case == "wrong_basis" else "consolidated",
        cutoff=AT - timedelta(microseconds=1) if case == "future_cutoff" else AT,
        requests=((_SOFTWARE, "InterimDuration"),),
        pinned_source=Filing(
            doc_id=doc_id, sha256="f" * 64, submitted_at=datetime(2026, 12, 5, tzinfo=UTC)
        )
        if case == "wrong_pinned_sha"
        else None,
    )
    assert result is None
    assert len(reads) == expected_reads


@pytest.mark.parametrize(
    ("market", "subjects", "model"),
    [
        ("US", ["US:NMS:TEST"], "company_financials"),
        ("JP", ["1234", "5678"], "company_financials"),
        ("JP", ["1234"], "company_growth"),
    ],
)
@pytest.mark.parametrize(
    "option",
    [
        ("--edinet-source-field", _SOFTWARE, "InterimDuration"),
        ("--edinet-source-label", "自己株式", "InterimDuration"),
        (
            "--edinet-source-prior-annual",
            "--edinet-cash-flow",
            "--edinet-source-field",
            _SOFTWARE,
            "CurrentYearDuration",
        ),
    ],
)
def test_selected_source_cli_rejects_wrong_market_subject_or_model_before_read(
    tmp_path, monkeypatch, capsys, market, subjects, model, option
):
    def forbidden_open(**_):
        pytest.fail("invalid optional source request must not open storage")

    monkeypatch.setattr("baibai_engine.storage.objects.r2.Boto3R2Store", forbidden_open)
    args = [
        "opportunity",
        "evidence",
        "--market",
        market,
        "--model",
        model,
        "--generation-id",
        "unneeded",
        "--runs-path",
        str(tmp_path / "missing.sqlite"),
        *option,
    ]
    for subject in subjects:
        args.extend(["--subject", subject])
    assert main(args) == 1
    assert "optional EDINET source reads" in capsys.readouterr().err


@pytest.mark.parametrize(
    "extra",
    [
        (),
        ("--edinet-cash-flow",),
        ("--edinet-source-field", _SOFTWARE, "CurrentYearDuration"),
    ],
)
def test_prior_annual_requires_existing_cash_and_raw_requests(tmp_path, monkeypatch, capsys, extra):
    def forbidden_open(**_):
        pytest.fail("invalid optional source request must not open storage")

    monkeypatch.setattr("baibai_engine.storage.objects.r2.Boto3R2Store", forbidden_open)
    assert (
        main(
            [
                "opportunity",
                "evidence",
                "--market",
                "JP",
                "--subject",
                "1234",
                "--model",
                "company_financials",
                "--generation-id",
                "unneeded",
                "--runs-path",
                str(tmp_path / "missing.sqlite"),
                "--edinet-source-prior-annual",
                *extra,
            ]
        )
        == 1
    )
    error = capsys.readouterr()
    assert not error.out
    assert "--edinet-source-prior-annual requires" in error.err


def test_selected_source_cli_rejects_blank_label_before_read(tmp_path, monkeypatch, capsys):
    def forbidden_open(**_):
        pytest.fail("invalid optional source request must not open storage")

    monkeypatch.setattr("baibai_engine.storage.objects.r2.Boto3R2Store", forbidden_open)
    assert (
        main(
            [
                "opportunity",
                "evidence",
                "--market",
                "JP",
                "--subject",
                "1234",
                "--generation-id",
                "unneeded",
                "--runs-path",
                str(tmp_path / "missing.sqlite"),
                "--edinet-source-label",
                "  ",
                "InterimDuration",
            ]
        )
        == 1
    )
    result = capsys.readouterr()
    assert not result.out
    assert "EDINET source label" in result.err


def test_globe_ifrs_cash_compensation_is_separate_from_equity_transactions(tmp_path, monkeypatch):
    # Reconstructed fixture: values/periods are from the statutory IFRS CF on p67
    # https://disclosure2dl.edinet-fsa.go.jp/searchdocument/pdf/S100YYQX.pdf#page=67
    # The standard concept is from the FSA 2026 IFRS taxonomy element list:
    # https://www.fsa.go.jp/search/20251111/1g_IFRS_ElementList.xlsx
    # The actual type=5 original is not used here; source CSV shape, core cash
    # values and receipt clock are fixtures, not a claim about the actual tag.
    _, _, native = native_edinet_store(tmp_path, monkeypatch)
    raw = body(
        True,
        standard="IFRS",
        basis="consolidated",
        deis={
            "EDINETCode": "E40147",
            "SecurityCode": "277A0",
            "CurrentFiscalYearStartDate": "2025-06-01",
            "CurrentFiscalYearEndDate": "2026-05-31",
            "PreviousFiscalYearStartDate": "2024-06-01",
            "PreviousFiscalYearEndDate": "2025-05-31",
        },
        extra_rows=[
            (_IFRS_SBC, "CurrentYearDuration", "JPY", "241744000"),
            (_IFRS_SBC, "Prior1YearDuration", "JPY", "82862000"),
            (
                "jpigp_cor:ShareBasedPaymentTransactionsSSIFRS",
                "CurrentYearDuration",
                "JPY",
                "241744000",
            ),
        ],
    )
    item = NativeArchive.from_response("S100YYQX", 5, EdinetResponse(AT, raw))
    archives = native.publish((item,))

    def annual():
        return owner.read_annual_cash_research(
            "277A",
            archives,
            doc_id="S100YYQX",
            submitted_at=datetime(2026, 8, 26, 6, tzinfo=UTC),
            expected_period=(date(2025, 6, 1), date(2026, 5, 31)),
            basis="consolidated",
            cutoff=AT,
        )

    result = annual()
    assert result is not None
    key = "reported_share_based_compensation_facts"
    assert result["period"].pop(key) == [
        _sbc_fact("CurrentYearDuration", 241_744_000, concept=_IFRS_SBC)
    ]
    prior = result.pop("comparative_annual")
    assert prior[key] == [_sbc_fact("Prior1YearDuration", 82_862_000, concept=_IFRS_SBC)]
    assert all(value is None for value in prior["amounts"].values())
    # Only reported SBC adds a comparative row in this reduced fixture. The
    # existing current cash amounts and all other fields remain unchanged.
    with monkeypatch.context() as baseline:
        baseline.setitem(owner._SHARE_BASED_COMPENSATION_CONCEPTS, "IFRS", "jpigp_cor:Absent")
        assert result == annual()


def test_ifrs_share_compensation_is_evidence_per_period_not_cash_bridge(tmp_path, monkeypatch):
    _, _, archives, select = saved(
        tmp_path,
        monkeypatch,
        basis="consolidated",
        annual_case={"extra_rows": [(_IFRS_SBC, "CurrentYearDuration", "JPY", "100")]},
        extra_rows=[
            (_IFRS_SBC, "InterimDuration", "JPY", "60"),
            (_IFRS_SBC, "Prior1InterimDuration", "JPY", "25"),
        ],
    )

    def pair():
        return read_cash_bridge("1234", select()["1234"], archives, basis="consolidated", cutoff=AT)

    result = pair()
    assert result is not None
    key = "reported_share_based_compensation_facts"
    for period, context, amount in (
        ("annual", "CurrentYearDuration", 100),
        ("interim", "InterimDuration", 60),
        ("comparative_interim", "Prior1InterimDuration", 25),
    ):
        assert result["periods"][period].pop(key) == [_sbc_fact(context, amount, concept=_IFRS_SBC)]
    with monkeypatch.context() as baseline:
        baseline.setitem(owner._SHARE_BASED_COMPENSATION_CONCEPTS, "IFRS", "jpigp_cor:Absent")
        assert result == pair()
    assert result["arithmetic_fcf"] == 115
    assert all(fact["source_concept"] != _IFRS_SBC for fact in result["reported_cash_ttm_evidence"])


_LOAN_PROCEEDS = "jppfs_cor:ProceedsFromLongTermLoansPayableFinCF"
_LOAN_REPAYMENT = "jppfs_cor:RepaymentOfLongTermLoansPayableFinCF"
_SHORT_TERM_NET = "jppfs_cor:IncreaseDecreaseInShortTermLoansPayableFinCF"
_LOAN_KINDS = {
    _LOAN_PROCEEDS: "long_term_loan_proceeds",
    _LOAN_REPAYMENT: "long_term_loan_repayment",
    _SHORT_TERM_NET: "short_term_loan_net_change",
}
_JGAAP_ADDITIONAL_ALLOCATION_KINDS = {
    "jppfs_cor:NetIncreaseDecreaseInShortTermLoansPayableFinCF": "short_term_loan_net_change",
    "jppfs_cor:RepaymentsOfInstallmentPayablesFinCF": "installment_payable_repayment",
    "jppfs_cor:PaymentsForInstallmentPayablesPropertyAndEquipmentFinCF": (
        "equipment_installment_payable_repayment"
    ),
}


@pytest.mark.parametrize(
    (
        "ticker",
        "issuer",
        "annual_doc",
        "interim_doc",
        "dates",
        "kinds",
        "annual_values",
        "prior_annual_values",
        "interim_values",
        "prior_values",
    ),
    [
        pytest.param(
            "7877",
            "E02441",
            "S100YJVJ",
            "S100ZGS7",
            (
                "2024-04-01",
                "2025-03-31",
                "2025-04-01",
                "2026-03-31",
                "2026-04-01",
                "2026-09-30",
                "2025-09-30",
            ),
            _LOAN_KINDS,
            (260_000_000, -325_716_000, -40_000_000),
            (340_000_000, -432_689_000, 105_000_000),
            (100_000_000, -129_555_000, -110_000_000),
            (100_000_000, -111_436_000, -135_000_000),
            id="eidaikako-repayment-with-new-borrowing",
        ),
        pytest.param(
            "7614",
            "E03317",
            "S100Y11L",
            "S100Z1QF",
            (
                "2024-02-01",
                "2025-01-31",
                "2025-02-01",
                "2026-01-31",
                "2026-02-01",
                "2026-07-31",
                "2025-07-31",
            ),
            _LOAN_KINDS,
            (500_000_000, -192_278_000, None),
            (None, -763_222_000, None),
            (None, -95_044_000, None),
            (500_000_000, -95_894_000, None),
            id="om2-repayment-without-assumed-proceeds",
        ),
        pytest.param(
            "1966",
            "E00209",
            "S100YGU2",
            "S100ZGUZ",
            (
                "2024-04-01",
                "2025-03-31",
                "2025-04-01",
                "2026-03-31",
                "2026-04-01",
                "2026-09-30",
                "2025-09-30",
            ),
            _JGAAP_ADDITIONAL_ALLOCATION_KINDS,
            (2_700_000_000, None, None),
            (500_000_000, None, None),
            (-1_300_000_000, None, None),
            (-700_000_000, None, None),
            id="takada-explicit-net-change",
        ),
        pytest.param(
            "9220",
            "E37523",
            "S100YK1M",
            "S100ZH91",
            (
                "2024-04-01",
                "2025-03-31",
                "2025-04-01",
                "2026-03-31",
                "2026-04-01",
                "2026-09-30",
                "2025-09-30",
            ),
            _JGAAP_ADDITIONAL_ALLOCATION_KINDS,
            (None, -257_755_000, None),
            (None, -210_365_000, None),
            (None, -149_026_000, None),
            (None, -123_399_000, None),
            id="fb-care-installment-payable",
        ),
        pytest.param(
            "8125",
            "E02618",
            "S100Y60M",
            "S100Z7JM",
            (
                "2024-03-01",
                "2025-02-28",
                "2025-03-01",
                "2026-02-28",
                "2026-03-01",
                "2026-08-31",
                "2025-08-31",
            ),
            _JGAAP_ADDITIONAL_ALLOCATION_KINDS,
            (-50_000_000, None, -6_455_000_000),
            (-445_000_000, None, -5_775_000_000),
            (-40_000_000, None, -3_501_000_000),
            (-58_000_000, None, -3_542_000_000),
            id="wakita-equipment-installment-payable",
        ),
    ],
)
def test_reported_financing_movements_are_separate_from_cash_bridge(
    tmp_path,
    monkeypatch,
    ticker,
    issuer,
    annual_doc,
    interim_doc,
    dates,
    kinds,
    annual_values,
    prior_annual_values,
    interim_values,
    prior_values,
):
    # Reconstructed tests, not native type=5 receipts: financial-statement
    # amounts and periods (JPY converted from thousands or millions) from statutory reports
    # 7877 https://disclosure2dl.edinet-fsa.go.jp/searchdocument/pdf/S100YJVJ.pdf#page=46
    #      https://disclosure2dl.edinet-fsa.go.jp/searchdocument/pdf/S100ZGS7.pdf#page=13
    # 7614 https://disclosure2dl.edinet-fsa.go.jp/searchdocument/pdf/S100Y11L.pdf#page=44
    #      https://disclosure2dl.edinet-fsa.go.jp/searchdocument/pdf/S100Z1QF.pdf#page=13
    # 1966 https://disclosure2dl.edinet-fsa.go.jp/searchdocument/pdf/S100YGU2.pdf#page=59
    #      https://disclosure2dl.edinet-fsa.go.jp/searchdocument/pdf/S100ZGUZ.pdf#page=17
    # 9220 https://disclosure2dl.edinet-fsa.go.jp/searchdocument/pdf/S100YK1M.pdf#page=71
    #      https://disclosure2dl.edinet-fsa.go.jp/searchdocument/pdf/S100ZH91.pdf#page=13
    # 8125 https://disclosure2dl.edinet-fsa.go.jp/searchdocument/pdf/S100Y60M.pdf#page=64
    #      https://disclosure2dl.edinet-fsa.go.jp/searchdocument/pdf/S100Z7JM.pdf#page=14
    # The equipment-financed acquisition is non-cash (8125 annual page 76);
    # repayments must not be counted as purchases or assumed to equal them.
    # Concepts from the official 2026 FSA account list, general-industry rows
    # 2035, 2036, 2045, 2046, 2075, 2076:
    # https://www.fsa.go.jp/search/20251111/1f_AccountList.xlsx
    # The generated CSV, receipt/filing clocks and other amounts are test inputs.
    # Not evidence of the actual XBRL tag, raw sign, or production admission.
    prior_start, prior_end, start, end, next_start, interim_end, prior_interim_end = dates
    _, _, native = native_edinet_store(tmp_path, monkeypatch)

    def rows(context, values):
        return [
            (concept, context, "JPY", str(value))
            for concept, value in zip(kinds, values, strict=True)
            if value is not None
        ]

    originals = []
    for annual, doc in ((True, annual_doc), (False, interim_doc)):
        deis = {
            "EDINETCode": issuer,
            "SecurityCode": ticker + "0",
            "CurrentFiscalYearStartDate": start if annual else next_start,
        }
        if annual:
            deis.update(
                CurrentFiscalYearEndDate=end,
                PreviousFiscalYearStartDate=prior_start,
                PreviousFiscalYearEndDate=prior_end,
            )
            extra = rows("CurrentYearDuration", annual_values) + rows(
                "Prior1YearDuration", prior_annual_values
            )
        else:
            deis.update(
                CurrentPeriodEndDate=interim_end,
                PreviousFiscalYearStartDate=start,
                ComparativePeriodEndDate=prior_interim_end,
            )
            extra = rows("InterimDuration", interim_values) + rows(
                "Prior1InterimDuration", prior_values
            )
        originals.append(
            NativeArchive.from_response(
                doc,
                5,
                EdinetResponse(
                    AT,
                    body(
                        annual,
                        standard="Japan GAAP",
                        basis="consolidated",
                        deis=deis,
                        extra_rows=extra,
                    ),
                ),
            )
        )
    archives = native.publish(originals)
    sources = CashBridgeSources(
        annual=Filing(
            doc_id=annual_doc,
            sha256=originals[0].metadata.sha256,
            submitted_at=datetime(2026, 7, 1, tzinfo=UTC),
        ),
        interim=Filing(
            doc_id=interim_doc,
            sha256=originals[1].metadata.sha256,
            submitted_at=datetime(2026, 12, 5, tzinfo=UTC),
        ),
    )

    def pair():
        return read_cash_bridge(ticker, sources, archives, basis="consolidated", cutoff=AT)

    def annual():
        return owner.read_annual_cash_research(
            ticker,
            archives,
            doc_id=annual_doc,
            submitted_at=sources.annual.submitted_at,
            expected_period=(date.fromisoformat(start), date.fromisoformat(end)),
            basis="consolidated",
            cutoff=AT,
        )

    def facts(context, values):
        return sorted(
            [
                _allocation_fact(concept, context, value, kinds[concept], "financing")
                for concept, value in zip(kinds, values, strict=True)
                if value is not None
            ],
            key=lambda fact: fact["source_concept"],
        )

    result = pair()
    assert result is not None
    key = "reported_capital_allocation_facts"
    for period, context, values in (
        ("annual", "CurrentYearDuration", annual_values),
        ("interim", "InterimDuration", interim_values),
        ("comparative_interim", "Prior1InterimDuration", prior_values),
    ):
        assert result["periods"][period].pop(key) == facts(context, values)
    single = annual()
    assert single is not None
    assert single["period"].pop(key) == facts("CurrentYearDuration", annual_values)
    comparative = single.pop("comparative_annual")
    assert comparative[key] == facts("Prior1YearDuration", prior_annual_values)
    assert all(value is None for value in comparative["amounts"].values())
    with monkeypatch.context() as baseline:
        for concept in kinds:
            baseline.delitem(owner._CAPITAL_ALLOCATION_CONCEPTS, concept)
        assert result == pair()
        assert single == annual()
    assert result["arithmetic_fcf"] == 115
    assert all(fact["source_concept"] not in kinds for fact in result["reported_cash_ttm_evidence"])


_IFRS_LOAN_PROCEEDS = "jpigp_cor:ProceedsFromLongTermBorrowingsFinCFIFRS"
_IFRS_LOAN_REPAYMENT = "jpigp_cor:RepaymentsOfLongTermBorrowingsFinCFIFRS"
_IFRS_SHORT_TERM_NET = "jpigp_cor:NetIncreaseDecreaseInShortTermBorrowingsFinCFIFRS"
_IFRS_LOAN_KINDS = {
    _IFRS_LOAN_PROCEEDS: "long_term_loan_proceeds",
    _IFRS_LOAN_REPAYMENT: "long_term_loan_repayment",
    _IFRS_SHORT_TERM_NET: "short_term_loan_net_change",
}
_JGAAP_GROSS_LOAN_KINDS = {
    "jppfs_cor:IncreaseInShortTermLoansPayableFinCF": "short_term_loan_proceeds",
    "jppfs_cor:DecreaseInShortTermLoansPayableFinCF": "short_term_loan_repayment",
}
_IFRS_GROSS_LOAN_KINDS = {
    "jpigp_cor:ProceedsFromShortTermBorrowingsFinCFIFRS": "short_term_loan_proceeds",
    "jpigp_cor:RepaymentsOfShortTermBorrowingsFinCFIFRS": "short_term_loan_repayment",
}


def _all_loan_kinds(standard):
    return (
        {**_LOAN_KINDS, **_JGAAP_GROSS_LOAN_KINDS}
        if standard == "Japan GAAP"
        else {**_IFRS_LOAN_KINDS, **_IFRS_GROSS_LOAN_KINDS}
    )


@pytest.mark.parametrize(
    ("ticker", "issuer", "doc", "standard", "submitted_on", "dates", "current", "prior"),
    [
        pytest.param(
            "428A",
            "E40917",
            "S100ZJKM",
            "IFRS",
            "2026-11-24",
            ("2024-09-01", "2025-08-31", "2025-09-01", "2026-08-31"),
            (765_604_000, -678_538_000, -200_000_000, None, None),
            (530_854_000, -556_039_000, 340_000_000, None, None),
            id="cypress-net-short-term",
        ),
        pytest.param(
            "7372",
            "E36629",
            "S100ZP2E",
            "IFRS",
            "2026-12-18",
            ("2024-10-01", "2025-09-30", "2025-10-01", "2026-09-30"),
            (1_377_146_000, -1_118_516_000, None, None, None),
            (150_000_000, -475_596_000, None, None, None),
            id="decollte-same-scope-legal-annual-only",
        ),
        pytest.param(
            "2917",
            "E00495",
            "S100ZOFE",
            "Japan GAAP",
            "2026-12-17",
            ("2024-10-01", "2025-09-30", "2025-10-01", "2026-09-30"),
            (3_760_000_000, -2_957_996_000, None, 21_400_000_000, -25_400_000_000),
            (1_800_000_000, -39_996_000, None, 28_800_000_000, -23_300_000_000),
            id="omoriya-gross-not-net",
        ),
        pytest.param(
            "5713",
            "E00023",
            "S100YJ6N",
            "IFRS",
            "2026-06-24",
            ("2024-04-01", "2025-03-31", "2025-04-01", "2026-03-31"),
            (30_409_000_000, -73_397_000_000, None, 607_746_000_000, -546_749_000_000),
            (29_935_000_000, -57_453_000_000, None, 385_965_000_000, -366_796_000_000),
            id="smm-gross-not-net",
        ),
    ],
)
def test_reported_annual_loan_movements_use_only_selected_filing(
    tmp_path,
    monkeypatch,
    ticker,
    issuer,
    doc,
    standard,
    submitted_on,
    dates,
    current,
    prior,
):
    # Reconstructed amount/period fixtures, not actual type=5 receipts:
    # 428A https://disclosure2dl.edinet-fsa.go.jp/searchdocument/pdf/S100ZJKM.pdf#page=72
    #      https://www2.jpx.co.jp/disc/428A0/140120261007547344.pdf#page=11
    # 7372 https://disclosure2dl.edinet-fsa.go.jp/searchdocument/pdf/S100ZP2E.pdf#page=62
    #      The earlier TDnet presentation differed: short proceeds 300m,
    #      short repayments -150m, long repayment -1268.516m. Never use it
    #      to fill the selected legal original, even though net funding
    #      258.630m and total financing cash agree.
    #      https://www2.jpx.co.jp/disc/73720/140120261111574180.pdf#page=12
    # 2917 https://disclosure2dl.edinet-fsa.go.jp/searchdocument/pdf/S100ZOFE.pdf#page=42
    #      https://www2.jpx.co.jp/disc/29170/140120261112577012.pdf#page=13
    # 5713 https://disclosure2dl.edinet-fsa.go.jp/searchdocument/pdf/S100YJ6N.pdf#page=103
    #      https://www.smm.co.jp/ir/library/quarterly/pdf/2025/no101_yuho.pdf#page=106
    # Standard concepts from https://www.fsa.go.jp/search/20251111/1g_IFRS_ElementList.xlsx
    # rows 427-429, 432, 433, and JGAAP 2033-2036, 2046 from
    # https://www.fsa.go.jp/search/20251111/1f_AccountList.xlsx.
    # The native tag/raw sign, receipt clocks and admission of these generated
    # CSVs are not established.
    prior_start, prior_end, start, end = dates
    _, _, native = native_edinet_store(tmp_path, monkeypatch)
    cutoff = datetime(2026, 12, 29, tzinfo=UTC)
    submitted = datetime.fromisoformat(submitted_on).replace(tzinfo=UTC)
    kinds = _all_loan_kinds(standard)
    deis = {
        "EDINETCode": issuer,
        "SecurityCode": ticker + "0",
        "CurrentFiscalYearStartDate": start,
        "CurrentFiscalYearEndDate": end,
        "PreviousFiscalYearStartDate": prior_start,
        "PreviousFiscalYearEndDate": prior_end,
    }

    def rows(context, values):
        return [
            (concept, context, "JPY", str(value))
            for concept, value in zip(kinds, values, strict=True)
            if value is not None
        ]

    original = NativeArchive.from_response(
        doc,
        5,
        EdinetResponse(
            cutoff,
            body(
                True,
                standard=standard,
                basis="consolidated",
                deis=deis,
                extra_rows=rows("CurrentYearDuration", current) + rows("Prior1YearDuration", prior),
            ),
        ),
    )
    # Another fixture document uses different amount rows in the same period.
    # It is a negative control, NOT a claim that the TDnet release is type=5.
    other_doc = NativeArchive.from_response(
        "S100OLD1",
        5,
        EdinetResponse(
            cutoff,
            body(
                True,
                standard=standard,
                basis="consolidated",
                deis=deis,
                extra_rows=rows(
                    "CurrentYearDuration",
                    (1_377_146_000, -1_268_516_000, None, 300_000_000, -150_000_000),
                ),
            ),
        ),
    )
    archives = native.publish([original, other_doc])

    def read():
        return owner.read_annual_cash_research(
            ticker,
            archives,
            doc_id=doc,
            submitted_at=submitted,
            expected_period=(date.fromisoformat(start), date.fromisoformat(end)),
            basis="consolidated",
            cutoff=cutoff,
        )

    def facts(context, values):
        return sorted(
            [
                _allocation_fact(concept, context, value, kinds[concept], "financing")
                for concept, value in zip(kinds, values, strict=True)
                if value is not None
            ],
            key=lambda fact: fact["source_concept"],
        )

    result = read()
    assert result is not None
    assert result["source"]["doc_id"] == doc
    assert result["source"]["sha256"] == original.metadata.sha256
    key = "reported_capital_allocation_facts"
    assert result["period"].pop(key) == facts("CurrentYearDuration", current)
    comparative = result.pop("comparative_annual")
    assert comparative[key] == facts("Prior1YearDuration", prior)
    assert all(value is None for value in comparative["amounts"].values())
    with monkeypatch.context() as baseline:
        for concept in kinds:
            baseline.delitem(owner._CAPITAL_ALLOCATION_CONCEPTS, concept)
        assert result == read()


@pytest.mark.parametrize("concept_standard", ["Japan GAAP", "IFRS"])
@pytest.mark.parametrize("same_standard", [True, False])
@pytest.mark.parametrize(
    ("basis", "entries", "expected"),
    [
        ("consolidated", [("JPY", "0")], 0),
        ("consolidated", [("JPY", "-")], 0),
        ("consolidated", [("JPY", "－")], None),
        ("consolidated", [("JPY", "-20"), ("JPY", "-20")], -20),
        ("consolidated", [("JPY", "-20"), ("JPY", "-21")], None),
        ("consolidated", [("JPY", "-20"), ("USD", "-20")], None),
        ("non_consolidated", [("JPY", "20")], 20),
    ],
)
def test_loan_repayment_preserves_exact_reported_value_without_inferring_sign(
    tmp_path,
    monkeypatch,
    concept_standard,
    same_standard,
    basis,
    entries,
    expected,
):
    standard = (
        concept_standard
        if same_standard
        else ("IFRS" if concept_standard == "Japan GAAP" else "Japan GAAP")
    )
    kinds = _all_loan_kinds(concept_standard)
    proceeds, repayment, net, short_proceeds, short_repayment = kinds
    extra_kinds = _JGAAP_ADDITIONAL_ALLOCATION_KINDS if concept_standard == "Japan GAAP" else {}
    all_kinds = {**kinds, **extra_kinds}
    context = "InterimDuration" + ("_NonConsolidatedMember" if basis == "non_consolidated" else "")
    other = (
        "InterimDuration"
        if basis == "non_consolidated"
        else "InterimDuration_NonConsolidatedMember"
    )
    _, _, archives, select = saved(
        tmp_path,
        monkeypatch,
        standard=standard,
        basis=basis,
        extra_rows=[
            *[(repayment, context, unit, value) for unit, value in entries],
            *[(short_repayment, context, unit, value) for unit, value in entries],
            (repayment, other, "JPY", "-999"),
            (repayment, "CurrentYearDuration", "JPY", "-999"),
            (short_repayment, other, "JPY", "-999"),
            (short_repayment, "CurrentYearDuration", "JPY", "-999"),
            (proceeds, context, "JPY", "30"),
            (net, context, "JPY", "-10"),
            (short_proceeds, context, "JPY", "300"),
            ("jppfs_cor:RepaymentsOfLongTermLoansPayableFinCF", context, "JPY", "-999"),
            ("issuer_cor:RepaymentOfLongTermLoansPayableFinCF", context, "JPY", "-999"),
            *[
                (concept, context, unit, value)
                for concept in extra_kinds
                for unit, value in entries
            ],
            *[(concept, other, "JPY", "-999") for concept in extra_kinds],
            *[(concept, "CurrentYearDuration", "JPY", "-999") for concept in extra_kinds],
            ("issuer_cor:RepaymentsOfInstallmentPayablesFinCF", context, "JPY", "-999"),
            (
                "jpigp_cor:PaymentsForInstallmentPayablesPropertyAndEquipmentFinCF",
                context,
                "JPY",
                "-999",
            ),
            ("jppfs_cor:RepaymentOfInstallmentPayablesFinCF", context, "JPY", "-999"),
            ("jppfs_cor:RepaymentsOfLoansPayableFinCF", context, "JPY", "-999"),
            ("jppfs_cor:ProceedsFromLoansPayableFinCF", context, "JPY", "999"),
            (
                "jpigp_cor:ProceedsFromIssuanceOfBondsAndLongTermBorrowingsFinCFIFRS",
                context,
                "JPY",
                "999",
            ),
            (
                "jpigp_cor:RedemptionOfBondsAndRepaymentsOfLongTermBorrowingsFinCFIFRS",
                context,
                "JPY",
                "-999",
            ),
            ("jpigp_cor:RepaymentOfLongTermBorrowingsFinCFIFRS", context, "JPY", "-999"),
            ("issuer_cor:RepaymentsOfLongTermBorrowingsFinCFIFRS", context, "JPY", "-999"),
            ("issuer_cor:RepaymentsOfShortTermBorrowingsFinCFIFRS", context, "JPY", "-999"),
            ("jpigp_cor:RepaymentOfShortTermBorrowingsFinCFIFRS", context, "JPY", "-999"),
        ],
    )
    result = read_cash_bridge("1234", select()["1234"], archives, basis=basis, cutoff=AT)
    assert result is not None
    facts = result["periods"]["interim"].get("reported_capital_allocation_facts", [])
    # Reported gross and net rows may occur together (e.g. grouped by term).
    # No inferred net, total gross, overlap or refinancing from these amounts.
    expected_values = {proceeds: 30, net: -10, short_proceeds: 300} if same_standard else {}
    if same_standard and expected is not None:
        expected_values[repayment] = expected
        expected_values[short_repayment] = expected
        expected_values.update(dict.fromkeys(extra_kinds, expected))
    assert {fact["source_concept"]: fact["amount_jpy"] for fact in facts} == expected_values
    assert {fact["source_concept"]: fact["kind"] for fact in facts} == {
        concept: all_kinds[concept] for concept in expected_values
    }
    assert result["arithmetic_fcf"] == 115
    assert all(
        fact["source_concept"] not in all_kinds for fact in result["reported_cash_ttm_evidence"]
    )
    result["periods"]["interim"].pop("reported_capital_allocation_facts", None)
    with monkeypatch.context() as baseline:
        for concept in all_kinds:
            baseline.delitem(owner._CAPITAL_ALLOCATION_CONCEPTS, concept)
        assert result == read_cash_bridge(
            "1234", select()["1234"], archives, basis=basis, cutoff=AT
        )


@pytest.mark.parametrize(
    ("standard", "basis"),
    [
        ("Japan GAAP", "consolidated"),
        ("Japan GAAP", "non_consolidated"),
        ("IFRS", "consolidated"),
    ],
)
def test_investing_ppe_sale_and_deposit_flows_remain_reported_period_facts(
    tmp_path, monkeypatch, standard, basis
):
    # JGAAP standard line names; actual values from 3415 S100Y0D8 p62 /
    # S100Z20T p20 and 3561 S100ZFK6 p16. PPE sale values are synthetic.
    # The combined fixture is not asserted to occur together in an actual filing.
    ppe_sale = "jppfs_cor:ProceedsFromSalesOfPropertyPlantAndEquipmentInvCF"
    narrow_pay = "jppfs_cor:PaymentsForGuaranteeDepositsInvCF"
    narrow_get = "jppfs_cor:ProceedsFromCollectionOfGuaranteeDepositsInvCF"
    broad_pay = "jppfs_cor:PaymentsForLeaseAndGuaranteeDepositsInvCF"
    broad_get = "jppfs_cor:ProceedsFromCollectionOfLeaseAndGuaranteeDepositsInvCF"
    kinds = {
        ppe_sale: "ppe_sale_proceeds",
        narrow_pay: "guarantee_deposit_payment",
        narrow_get: "guarantee_deposit_collection",
        broad_pay: "lease_and_guarantee_deposit_payment",
        broad_get: "lease_and_guarantee_deposit_collection",
    }
    annual = {ppe_sale: 125_000_000, narrow_pay: -578_395_000, narrow_get: 152_248_000}
    current = {
        ppe_sale: 175_000_000,
        narrow_pay: -309_587_000,
        narrow_get: 39_477_000,
        broad_pay: -71_600_000,
        broad_get: 38_652_000,
    }
    prior = {
        ppe_sale: 0,
        narrow_pay: -355_182_000,
        narrow_get: 63_090_000,
        broad_pay: -143_108_000,
        broad_get: 32_692_000,
    }
    suffix = "_NonConsolidatedMember" if basis == "non_consolidated" else ""
    other = "" if suffix else "_NonConsolidatedMember"

    def cash_facts(values):
        return [(concept, "JPY", str(amount)) for concept, amount in values.items()]

    _, _, archives, select = saved(
        tmp_path,
        monkeypatch,
        standard=standard,
        basis=basis,
        annual_case={"cash_facts": {"CurrentYearDuration": cash_facts(annual)}},
        deis={"CurrentFiscalYearEndDate": "2027-04-30"},
        cash_facts={
            "InterimDuration": cash_facts(current),
            "Prior1InterimDuration": cash_facts(prior),
        },
        extra_rows=[
            (ppe_sale, "InterimDuration" + suffix, "JPY", "175000000"),
            (ppe_sale, "InterimDuration" + other, "JPY", "999"),
            (ppe_sale, "InterimDuration_SegmentMember" + suffix, "JPY", "999"),
            (ppe_sale.replace("jppfs_cor:", "issuer:"), "InterimDuration" + suffix, "JPY", "999"),
            (
                "jppfs_cor:ProceedsFromSalesOfNoncurrentAssetsInvCF",
                "InterimDuration" + suffix,
                "JPY",
                "999",
            ),
            (narrow_get, "InterimDuration" + suffix, "JPY", "39477000"),
            (narrow_pay, "InterimDuration" + other, "JPY", "-999"),
            (broad_pay, "InterimInstant" + suffix, "JPY", "-999"),
            (broad_get, "InterimDuration_SegmentMember" + suffix, "JPY", "999"),
            (
                narrow_pay.replace("jppfs_cor:", "issuer:"),
                "InterimDuration" + suffix,
                "JPY",
                "-999",
            ),
            (
                "jppfs_cor:RepaymentsOfGuaranteeDepositsReceivedInvCF",
                "InterimDuration" + suffix,
                "JPY",
                "-999",
            ),
        ],
    )
    sources = select()["1234"]
    result = read_cash_bridge("1234", sources, archives, basis=basis, cutoff=AT)
    assert result is not None

    def facts(context, values):
        return (
            [
                _allocation_fact(concept, context + suffix, amount, kinds[concept], "investing")
                for concept, amount in sorted(values.items())
            ]
            if standard == "Japan GAAP"
            else []
        )

    key = "reported_capital_allocation_facts"
    for name, context, values in (
        ("annual", "CurrentYearDuration", annual),
        ("interim", "InterimDuration", current),
        ("comparative_interim", "Prior1InterimDuration", prior),
    ):
        assert result["periods"][name].pop(key, []) == facts(context, values)
    assert result["arithmetic_fcf"] == 115
    assert all(fact["source_concept"] not in kinds for fact in result["reported_cash_ttm_evidence"])
    with monkeypatch.context() as old:
        for concept in kinds:
            old.delitem(owner._CAPITAL_ALLOCATION_CONCEPTS, concept)
        assert result == read_cash_bridge("1234", sources, archives, basis=basis, cutoff=AT)
    annual_only = owner.read_annual_cash_research(
        "1234",
        archives,
        doc_id=sources.annual.doc_id,
        submitted_at=sources.annual.submitted_at,
        expected_period=(date(2025, 5, 1), date(2026, 4, 30)),
        basis=basis,
        cutoff=AT,
    )
    interim_only = dict(
        owner.read_selected_interim_research(
            "1234",
            owner.SelectedEdinetResearchReader(archives, sources.interim.doc_id),
            doc_id=sources.interim.doc_id,
            submitted_at=sources.interim.submitted_at,
            expected_period=(date(2026, 5, 1), date(2027, 4, 30)),
            basis=basis,
            cutoff=AT,
        )
    ).get("interim_cash_flow")
    assert annual_only is not None
    assert interim_only is not None
    assert annual_only["period"].get(key, []) == facts("CurrentYearDuration", annual)
    assert interim_only["period"].get(key, []) == facts("InterimDuration", current)


_INVESTMENT_IN_CAPITAL_PAY = "jppfs_cor:PaymentsForInvestmentsInCapitalInvCF"
_INVESTMENT_IN_CAPITAL_GET = "jppfs_cor:CollectionOfInvestmentsInCapitalInvCF"
_INVESTMENT_IN_CAPITAL_KINDS = {
    _INVESTMENT_IN_CAPITAL_PAY: "investment_in_capital_payment",
    _INVESTMENT_IN_CAPITAL_GET: "investment_in_capital_collection",
}


@pytest.mark.parametrize("standard", ["Japan GAAP", "IFRS"])
def test_investment_in_capital_cash_is_reported_separately_in_three_periods(
    tmp_path, monkeypatch, standard
):
    # Exact Type5 public 9467 S100YET5/S100ZGYB reported amounts;
    # other rows, period metadata, and receipt identities are synthetic.
    pay, get = _INVESTMENT_IN_CAPITAL_PAY, _INVESTMENT_IN_CAPITAL_GET
    annual = {pay: -282_073_000, get: 114_964_000}
    current = {pay: -358_919_000, get: 34_092_000}
    prior = {pay: -134_855_000, get: 69_546_000}
    # A separate existing supplemental kind must survive unchanged.
    existing = "jppfs_cor:PaymentsForGuaranteeDepositsInvCF"

    def cash_facts(values):
        return [(concept, "JPY", str(value)) for concept, value in {**values, existing: -7}.items()]

    _, _, archives, select = saved(
        tmp_path,
        monkeypatch,
        standard=standard,
        basis="consolidated",
        annual_case={"cash_facts": {"CurrentYearDuration": cash_facts(annual)}},
        deis={"CurrentFiscalYearEndDate": "2027-04-30"},
        cash_facts={
            "InterimDuration": cash_facts(current),
            "Prior1InterimDuration": cash_facts(prior),
        },
        extra_rows=[
            (pay, "InterimDuration", "JPY", str(current[pay])),
            (get, "InterimDuration_NonConsolidatedMember", "JPY", "999"),
            (pay, "InterimInstant", "JPY", "-999"),
            (get, "InterimDuration_SegmentMember", "JPY", "999"),
            (pay.replace("jppfs_cor:", "issuer:"), "InterimDuration", "JPY", "-999"),
            ("jppfs_cor:PurchaseOfInvestmentSecuritiesInvCF", "InterimDuration", "JPY", "-999"),
            ("jppfs_cor:PaymentsForInvestmentsInCapitalFinCF", "InterimDuration", "JPY", "-999"),
        ],
    )
    pair = select()["1234"]
    result = read_cash_bridge("1234", pair, archives, basis="consolidated", cutoff=AT)
    assert result is not None
    key = "reported_capital_allocation_facts"

    def facts(values, context):
        return (
            [
                _allocation_fact(
                    concept, context, amount, _INVESTMENT_IN_CAPITAL_KINDS[concept], "investing"
                )
                for concept, amount in sorted(values.items())
            ]
            if standard == "Japan GAAP"
            else []
        )

    for name, context, values in (
        ("annual", "CurrentYearDuration", annual),
        ("interim", "InterimDuration", current),
        ("comparative_interim", "Prior1InterimDuration", prior),
    ):
        period = result["periods"][name]
        rows = period.get(key, [])
        assert [r for r in rows if r["source_concept"] in _INVESTMENT_IN_CAPITAL_KINDS] == facts(
            values, context
        )
        if standard == "Japan GAAP":
            period[key] = [
                r for r in rows if r["source_concept"] not in _INVESTMENT_IN_CAPITAL_KINDS
            ]
            assert period[key] == [
                _allocation_fact(existing, context, -7, "guarantee_deposit_payment", "investing")
            ]
        else:
            assert key not in period
    assert result["arithmetic_fcf"] == 115
    assert all(
        r["source_concept"] not in _INVESTMENT_IN_CAPITAL_KINDS
        for r in result["reported_cash_ttm_evidence"]
    )
    with monkeypatch.context() as old:
        for concept in _INVESTMENT_IN_CAPITAL_KINDS:
            old.delitem(owner._CAPITAL_ALLOCATION_CONCEPTS, concept)
        assert result == read_cash_bridge("1234", pair, archives, basis="consolidated", cutoff=AT)

    interim = dict(
        owner.read_selected_interim_research(
            "1234",
            owner.SelectedEdinetResearchReader(archives, pair.interim.doc_id),
            doc_id=pair.interim.doc_id,
            submitted_at=pair.interim.submitted_at,
            expected_period=(date(2026, 5, 1), date(2027, 4, 30)),
            basis="consolidated",
            cutoff=AT,
        )
    ).get("interim_cash_flow")
    assert interim is not None
    assert [
        r
        for r in interim["period"].get(key, [])
        if r["source_concept"] in _INVESTMENT_IN_CAPITAL_KINDS
    ] == facts(current, "InterimDuration")


def test_9159_annual_standalone_paid_capital_and_absent_collection_keep_periods_separate(
    tmp_path, monkeypatch
):
    _, _, native = native_edinet_store(tmp_path, monkeypatch)
    current = "CurrentYearDuration_NonConsolidatedMember"
    prior = "Prior1YearDuration_NonConsolidatedMember"
    pay, get = _INVESTMENT_IN_CAPITAL_PAY, _INVESTMENT_IN_CAPITAL_GET
    # Fixed S100Z2G0 actual standalone payments; the collection QName has no
    # cells in either period. Other statement/receipt inputs are synthetic.
    raw = body(
        True,
        standard="Japan GAAP",
        basis="non_consolidated",
        deis={
            "EDINETCode": "E38687",
            "SecurityCode": "91590",
            "CurrentFiscalYearStartDate": "2025-07-01",
            "CurrentFiscalYearEndDate": "2026-06-30",
            "PreviousFiscalYearStartDate": "2024-07-01",
            "PreviousFiscalYearEndDate": "2025-06-30",
        },
        extra_rows=[
            (pay, current, "JPY", "-20000000"),
            (pay, prior, "JPY", "-40000000"),
            (get, "CurrentYearDuration", "JPY", "999"),
            ("jppfs_cor:NetCashProvidedByUsedInOperatingActivities", prior, "JPY", "50"),
        ],
    )
    original = NativeArchive.from_response("S100Z2G0", 5, EdinetResponse(AT, raw))
    archives = native.publish([original])

    def read():
        return owner.read_annual_cash_research(
            "9159",
            archives,
            doc_id=original.metadata.doc_id,
            submitted_at=datetime(2026, 9, 18, tzinfo=UTC),
            expected_period=(date(2025, 7, 1), date(2026, 6, 30)),
            basis="non_consolidated",
            cutoff=AT,
        )

    result = read()
    assert result is not None
    key = "reported_capital_allocation_facts"
    for name, context, value in (
        ("period", current, -20_000_000),
        ("comparative_annual", prior, -40_000_000),
    ):
        assert result[name].pop(key) == [
            _allocation_fact(pay, context, value, _INVESTMENT_IN_CAPITAL_KINDS[pay], "investing")
        ]
    with monkeypatch.context() as old:
        for concept in _INVESTMENT_IN_CAPITAL_KINDS:
            old.delitem(owner._CAPITAL_ALLOCATION_CONCEPTS, concept)
        assert result == read()


@pytest.mark.parametrize(
    ("entries", "expected"),
    [
        ([("JPY", "0")], 0),
        ([("JPY", "20")], 20),
        ([("JPY", "-20"), ("JPY", "-20")], -20),
        ([("JPY", "-20"), ("JPY", "-21")], None),
        ([("JPY", "-20"), ("USD", "-20")], None),
        ([("JPY", "－")], None),
    ],
)
def test_investment_in_capital_conflicts_do_not_infer_an_amount_or_erase_other_reported_line(
    tmp_path, monkeypatch, entries, expected
):
    pay, get = _INVESTMENT_IN_CAPITAL_PAY, _INVESTMENT_IN_CAPITAL_GET
    _, _, archives, select = saved(
        tmp_path,
        monkeypatch,
        standard="Japan GAAP",
        basis="consolidated",
        extra_rows=[
            *[(pay, "InterimDuration", unit, value) for unit, value in entries],
            (get, "InterimDuration", "JPY", "10"),
        ],
    )
    result = read_cash_bridge("1234", select()["1234"], archives, basis="consolidated", cutoff=AT)
    assert result is not None
    facts = result["periods"]["interim"]["reported_capital_allocation_facts"]
    values = {r["source_concept"]: r["amount_jpy"] for r in facts}
    assert values == ({get: 10} if expected is None else {pay: expected, get: 10})
    assert result["arithmetic_fcf"] == 115


_LONG_TERM_PREPAID_EXPENSES = "jppfs_cor:PurchaseOfLongTermPrepaidExpensesInvCF"
_LONG_TERM_PREPAID_KIND = "long_term_prepaid_expenses_purchase"


def test_369a_annual_long_term_prepayments_are_separate_reported_period_facts(
    tmp_path, monkeypatch
):
    # Retained S100ZK71 standalone JPY reported amounts; other statement
    # metadata and core cash inputs are fixture values.
    _, _, native = native_edinet_store(tmp_path, monkeypatch)
    current = "CurrentYearDuration_NonConsolidatedMember"
    prior = "Prior1YearDuration_NonConsolidatedMember"
    concept = _LONG_TERM_PREPAID_EXPENSES
    raw = body(
        True,
        standard="Japan GAAP",
        basis="non_consolidated",
        deis={
            "SecurityCode": "369A0",
            "CurrentFiscalYearStartDate": "2025-09-01",
            "CurrentFiscalYearEndDate": "2026-08-31",
            "PreviousFiscalYearStartDate": "2024-09-01",
            "PreviousFiscalYearEndDate": "2025-08-31",
        },
        extra_rows=[
            (concept, current, "JPY", "-809849000"),
            (concept, prior, "JPY", "-817062000"),
            (concept, "CurrentYearDuration", "JPY", "-999"),
            (concept, "CurrentYearInstant_NonConsolidatedMember", "JPY", "-999"),
            (concept.replace("jppfs_cor:", "issuer:"), current, "JPY", "-999"),
            ("jppfs_cor:NetCashProvidedByUsedInOperatingActivities", prior, "JPY", "50"),
        ],
    )
    original = NativeArchive.from_response("S100ZK71", 5, EdinetResponse(AT, raw))
    archives = native.publish([original])

    def read():
        return owner.read_annual_cash_research(
            "369A",
            archives,
            doc_id=original.metadata.doc_id,
            submitted_at=datetime(2026, 11, 26, tzinfo=UTC),
            expected_period=(date(2025, 9, 1), date(2026, 8, 31)),
            basis="non_consolidated",
            cutoff=AT,
        )

    result = read()
    assert result is not None
    key = "reported_capital_allocation_facts"
    for name, context, amount in (
        ("period", current, -809_849_000),
        ("comparative_annual", prior, -817_062_000),
    ):
        assert result[name].pop(key) == [
            _allocation_fact(concept, context, amount, _LONG_TERM_PREPAID_KIND, "investing")
        ]
    with monkeypatch.context() as old:
        old.delitem(owner._CAPITAL_ALLOCATION_CONCEPTS, concept)
        assert result == read()


@pytest.mark.parametrize("standard", ["Japan GAAP", "IFRS"])
def test_6848_long_term_prepayments_do_not_change_fcf_or_create_a_ttm(
    tmp_path, monkeypatch, standard
):
    # Retained S100YFF9 / S100ZDB8 consolidated JPY investment cash payments.
    # The remaining statement rows, periods and identities are synthetic.
    concept = _LONG_TERM_PREPAID_EXPENSES
    existing = "jppfs_cor:PaymentsForGuaranteeDepositsInvCF"
    annual, current, prior = -379_000_000, -217_000_000, -78_000_000

    def rows(amount):
        return [(concept, "JPY", str(amount)), (existing, "JPY", "-7")]

    _, _, archives, select = saved(
        tmp_path,
        monkeypatch,
        standard=standard,
        basis="consolidated",
        annual_case={"cash_facts": {"CurrentYearDuration": rows(annual)}},
        deis={"CurrentFiscalYearEndDate": "2027-04-30"},
        cash_facts={
            "InterimDuration": rows(current),
            "Prior1InterimDuration": rows(prior),
        },
        extra_rows=[
            (concept, "InterimDuration", "JPY", str(current)),
            (concept, "InterimDuration_NonConsolidatedMember", "JPY", "-999"),
            (concept, "InterimInstant", "JPY", "-999"),
            (concept.replace("jppfs_cor:", "issuer:"), "InterimDuration", "JPY", "-999"),
        ],
    )
    pair = select()["1234"]
    result = read_cash_bridge("1234", pair, archives, basis="consolidated", cutoff=AT)
    assert result is not None
    key = "reported_capital_allocation_facts"
    for name, context, value in (
        ("annual", "CurrentYearDuration", annual),
        ("interim", "InterimDuration", current),
        ("comparative_interim", "Prior1InterimDuration", prior),
    ):
        period = result["periods"][name]
        facts = period.get(key, [])
        if standard == "Japan GAAP":
            assert [r for r in facts if r["source_concept"] == concept] == [
                _allocation_fact(concept, context, value, _LONG_TERM_PREPAID_KIND, "investing")
            ]
            period[key] = [r for r in facts if r["source_concept"] != concept]
            assert period[key] == [
                _allocation_fact(existing, context, -7, "guarantee_deposit_payment", "investing")
            ]
        else:
            assert key not in period
    assert result["arithmetic_fcf"] == 115
    assert all(r["source_concept"] != concept for r in result["reported_cash_ttm_evidence"])
    with monkeypatch.context() as old:
        old.delitem(owner._CAPITAL_ALLOCATION_CONCEPTS, concept)
        assert result == read_cash_bridge("1234", pair, archives, basis="consolidated", cutoff=AT)


_OPERATING_INVESTMENT_SECURITIES = "jppfs_cor:DecreaseIncreaseInInvestmentSecuritiesForSaleOpeCF"
_INVESTMENT_PARTNERSHIP_RESULT = "jppfs_cor:LossGainOnInvestmentsInPartnershipOpeCF"
_OPERATING_INVESTMENT_FACTS_KEY = "reported_operating_investment_adjustment_facts"


def _operating_investment_fact(concept, context, amount):
    return {
        "source_concept": concept,
        "source_context": context,
        "amount_jpy": amount,
        "role": "operating",
        "read_semantics": "reported_operating_investment_adjustment_not_cash_receipt_or_ttm",
    }


@pytest.mark.parametrize(
    ("ticker", "issuer", "doc_id", "start", "end", "submission", "current", "prior"),
    [
        (
            "4495",
            "E35578",
            "S100Z39X",
            date(2025, 7, 1),
            date(2026, 6, 30),
            datetime(2026, 9, 25, tzinfo=UTC),
            (72_612_000, 19_687_000),
            (49_087_000, 17_696_000),
        ),
        (
            "3668",
            "E27062",
            "S100ZOB7",
            date(2025, 10, 1),
            date(2026, 9, 30),
            datetime(2026, 12, 16, tzinfo=UTC),
            (915_000_000, None),
            (747_000_000, None),
        ),
        (
            "3300",
            "E30880",
            "S100Z3CP",
            date(2025, 7, 1),
            date(2026, 6, 30),
            datetime(2026, 9, 24, tzinfo=UTC),
            (82_125_000, -5_906_000),
            (-42_071_000, -8_847_000),
        ),
    ],
)
def test_actual_operating_investment_adjustments_are_period_evidence(
    tmp_path,
    monkeypatch,
    ticker,
    issuer,
    doc_id,
    start,
    end,
    submission,
    current,
    prior,
):
    # Exact retained Type5 adjustment amounts only; supporting CFO, dates of
    # receipt/submission and other fixture facts are synthetic.
    _, _, native = native_edinet_store(tmp_path, monkeypatch)
    receipt = datetime(2026, 12, 30, tzinfo=UTC)
    concepts = (_OPERATING_INVESTMENT_SECURITIES, _INVESTMENT_PARTNERSHIP_RESULT)
    current_context, prior_context = "CurrentYearDuration", "Prior1YearDuration"
    extra = [
        (
            "jppfs_cor:NetCashProvidedByUsedInOperatingActivities",
            prior_context,
            "JPY",
            "50",
        ),
    ]
    expected = []
    for context, amounts in ((current_context, current), (prior_context, prior)):
        pairs = {
            concept: amount
            for concept, amount in zip(concepts, amounts, strict=True)
            if amount is not None
        }
        extra.extend((concept, context, "JPY", str(amount)) for concept, amount in pairs.items())
        expected.append(
            [
                _operating_investment_fact(concept, context, amount)
                for concept, amount in pairs.items()
            ]
        )
    raw = body(
        True,
        standard="Japan GAAP",
        basis="consolidated",
        deis={
            "EDINETCode": issuer,
            "SecurityCode": ticker + "0",
            "CurrentFiscalYearStartDate": start.isoformat(),
            "CurrentFiscalYearEndDate": end.isoformat(),
            "PreviousFiscalYearStartDate": start.replace(year=start.year - 1).isoformat(),
            "PreviousFiscalYearEndDate": end.replace(year=end.year - 1).isoformat(),
        },
        extra_rows=extra,
    )
    original = NativeArchive.from_response(doc_id, 5, EdinetResponse(receipt, raw))
    archives = native.publish([original])

    def read():
        return owner.read_annual_cash_research(
            ticker,
            archives,
            doc_id=doc_id,
            submitted_at=submission,
            expected_period=(start, end),
            basis="consolidated",
            cutoff=receipt,
        )

    result = read()
    assert result is not None
    for period, wanted in zip(("period", "comparative_annual"), expected, strict=True):
        assert result[period].pop(_OPERATING_INVESTMENT_FACTS_KEY) == wanted
    with monkeypatch.context() as old:
        old.setattr(owner, "_OPERATING_INVESTMENT_ADJUSTMENT_CONCEPTS", ())
        assert result == read()


@pytest.mark.parametrize("standard", ["Japan GAAP", "IFRS"])
@pytest.mark.parametrize("basis", ["consolidated", "non_consolidated"])
@pytest.mark.parametrize("prior_cfo", ["－", "50"])
def test_operating_investment_adjustments_keep_exact_scope_and_prior_cfo(
    tmp_path, monkeypatch, standard, basis, prior_cfo
):
    securities, partnership = (
        _OPERATING_INVESTMENT_SECURITIES,
        _INVESTMENT_PARTNERSHIP_RESULT,
    )
    suffix = "_NonConsolidatedMember" if basis == "non_consolidated" else ""
    opposite = "" if suffix else "_NonConsolidatedMember"
    current, prior = "InterimDuration" + suffix, "Prior1InterimDuration" + suffix
    _, _, archives, select = saved(
        tmp_path,
        monkeypatch,
        standard=standard,
        basis=basis,
        prior=(prior_cfo, "-7", "-3"),
        extra_rows=[
            (securities, current, "JPY", "0"),
            (securities, current, "JPY", "0"),
            (partnership, current, "JPY", "-5"),
            (securities, prior, "JPY", "17"),
            (partnership, prior, "JPY", "18"),
            (securities, "InterimDuration" + opposite, "JPY", "999"),
            (partnership, "InterimInstant" + suffix, "JPY", "999"),
            (partnership, "InterimDuration_SegmentMember" + suffix, "JPY", "999"),
            ("issuer:LossGainOnInvestmentsInPartnershipOpeCF", current, "JPY", "999"),
            ("jppfs_cor:PaymentsForInvestmentsInCapitalInvCF", current, "JPY", "-9"),
        ],
    )
    result = read_cash_bridge("1234", select()["1234"], archives, basis=basis, cutoff=AT)
    assert result is not None
    assert result["arithmetic_fcf"] == (None if prior_cfo == "－" else 115)
    periods = result["periods"]
    assert _OPERATING_INVESTMENT_FACTS_KEY not in periods["annual"]
    if standard == "Japan GAAP" and prior_cfo == "50":
        assert periods["comparative_interim"].pop(_OPERATING_INVESTMENT_FACTS_KEY) == [
            _operating_investment_fact(securities, prior, 17),
            _operating_investment_fact(partnership, prior, 18),
        ]
    else:
        assert _OPERATING_INVESTMENT_FACTS_KEY not in periods["comparative_interim"]
    if standard == "Japan GAAP":
        assert periods["interim"].pop(_OPERATING_INVESTMENT_FACTS_KEY) == [
            _operating_investment_fact(securities, current, 0),
            _operating_investment_fact(partnership, current, -5),
        ]
    else:
        assert _OPERATING_INVESTMENT_FACTS_KEY not in periods["interim"]
    assert result["reported_cash_ttm_evidence"] == []
    with monkeypatch.context() as old:
        old.setattr(owner, "_OPERATING_INVESTMENT_ADJUSTMENT_CONCEPTS", ())
        assert result == read_cash_bridge(
            "1234", select()["1234"], archives, basis=basis, cutoff=AT
        )


@pytest.mark.parametrize(
    "invalid",
    [(("JPY", "7"), ("JPY", "8")), (("JPY", "7"), ("USD", "7")), (("JPY", "－"),)],
)
def test_operating_investment_conflict_keeps_other_reported_adjustment(
    tmp_path, monkeypatch, invalid
):
    securities, partnership = (
        _OPERATING_INVESTMENT_SECURITIES,
        _INVESTMENT_PARTNERSHIP_RESULT,
    )
    context = "InterimDuration"
    _, _, archives, select = saved(
        tmp_path,
        monkeypatch,
        standard="Japan GAAP",
        basis="consolidated",
        extra_rows=[
            *[(securities, context, unit, value) for unit, value in invalid],
            (partnership, context, "JPY", "9"),
        ],
    )
    result = read_cash_bridge("1234", select()["1234"], archives, basis="consolidated", cutoff=AT)
    assert result is not None
    assert result["arithmetic_fcf"] == 115
    assert result["periods"]["interim"][_OPERATING_INVESTMENT_FACTS_KEY] == [
        _operating_investment_fact(partnership, context, 9)
    ]


_USGAAP_SUMMARY = (
    ("jpcrp_cor:RevenuesUSGAAPSummaryOfBusinessResults", "InterimDuration", "2158639000000"),
    ("jpcrp_cor:TotalAssetsUSGAAPSummaryOfBusinessResults", "InterimInstant", "6527174000000"),
    (
        "jpcrp_cor:CashFlowsFromUsedInOperatingActivitiesUSGAAPSummaryOfBusinessResults",
        "InterimDuration",
        "139312000000",
    ),
    (
        "jpcrp_cor:CashAndCashEquivalentsUSGAAPSummaryOfBusinessResults",
        "InterimInstant",
        "381338000000",
    ),
)


@pytest.mark.parametrize(
    "case",
    [
        "actual",
        "known_basis",
        "wrong_issuer",
        "wrong_period",
        "wrong_standard",
        "missing_scope",
        "conflicting_scope",
        "amended",
        "wrong_unit",
        "conflicting_amount",
        "unknown_receipt",
        "unlisted_request",
        "label_request",
    ],
)
def test_selected_usgaap_summary_original_cells_only(tmp_path, monkeypatch, case):
    # S100ZF9F exact publicly disclosed DEI and four summary cells. The test
    # ZIP is a reduced source excerpt; mutations are synthetic counterexamples.
    text = (Path(__file__).parents[4] / "fixtures" / "edinet" / "S100ZF9F.tsv").read_text()
    lines = text.splitlines()
    if case == "wrong_issuer":
        text = text.replace('"63010"', '"99990"')
    elif case == "wrong_standard":
        text = text.replace('"US GAAP"', '"IFRS"')
    elif case in {"missing_scope", "conflicting_scope"}:
        scope = next(
            line for line in lines if "WhetherConsolidatedFinancialStatementsArePreparedDEI" in line
        )
        if case == "missing_scope":
            text = text.replace(scope + "\n", "")
        else:
            text += scope.replace('"true"', '"false"') + "\n"
    elif case == "amended":
        flag = next(line for line in lines if ":ReportAmendmentFlagDEI" in line)
        text = text.replace(flag, flag.replace('"false"', '"true"'))
    elif case == "wrong_unit":
        text = text.replace('"JPY"\t"円"\t"139312000000"', '"USD"\t"ドル"\t"139312000000"')
    elif case == "conflicting_amount":
        amount = next(line for line in lines if '"139312000000"' in line)
        text += amount.replace('"139312000000"', '"1"') + "\n"
    _, _, native = native_edinet_store(tmp_path, monkeypatch)
    doc = "S100ZF9F"
    raw = csv_archive(text, encoding="utf-16-le")
    artifact = NativeArchive.from_response(doc, 5, EdinetResponse(AT, raw))
    if case == "unknown_receipt":
        artifact = NativeArchive(
            artifact.metadata.model_copy(update={"received_at_utc": None}), raw
        )
    fixed = native.publish((artifact,))
    reader = owner.SelectedEdinetResearchReader(fixed, doc)
    requests = tuple((qname, context) for qname, context, _ in _USGAAP_SUMMARY)
    if case == "unlisted_request":
        requests += ((_SOFTWARE, "InterimDuration"),)
    result = owner.read_selected_edinet_fields(
        "6301",
        reader,
        doc_id=doc,
        document_type="160",
        submitted_at=datetime(2026, 11, 12, 2, 6, tzinfo=UTC),
        expected_period=(
            date(2026, 4, 1),
            date(2027, 4, 30) if case == "wrong_period" else date(2027, 3, 31),
        ),
        basis="consolidated" if case == "known_basis" else None,
        cutoff=AT,
        requests=requests,
        labels=(("営業", "InterimDuration"),) if case == "label_request" else (),
    )
    if case != "actual":
        assert result is None
        return
    assert result is not None
    assert (
        result["read_semantics"] == "reported_usgaap_jpy_summary_not_main_statement_or_model_metric"
    )
    assert result["issuer"] == "E01532"
    assert result["accounting_standard"] == "US GAAP"
    assert result["consolidation_basis"] == "consolidated"
    assert result["reported_current_period_end"] == "2026-09-30"
    assert result["source"]["sha256"] == artifact.metadata.sha256
    assert [
        (field["source_concept"], field["source_context"], field["rows"][0]["raw_value"])
        for field in result["fields"]
    ] == list(_USGAAP_SUMMARY)
    assert all(field["rows"][0]["unit_id"] == "JPY" for field in result["fields"])


def test_selected_usgaap_summary_requires_explicit_unsupported_model_and_field_request():
    from baibai_engine.cli.opportunity import _selected_edinet_source

    period = {"start": "2026-04-01", "end": "2027-03-31"}
    financial = {
        "edinet_document_type": "160",
        "edinet_source_doc_id": "S100ZF9F",
        "edinet_source_submit_datetime": "2026-11-12 11:06",
        "consolidation_basis": None,
        "edinet_failure_reasons": "accounting_standard_dei_unsupported",
        "edinet_source_period_start": period["start"],
        "edinet_source_period_end": period["end"],
        "edinet_reported_flows": {
            "source_doc_id": "S100ZF9F",
            "period_kind": "interim",
            "consolidation_basis": None,
            "filing_fiscal_period": period,
        },
    }
    requests = tuple((qname, context) for qname, context, _ in _USGAAP_SUMMARY)
    requested = owner.usgaap_summary_source_requests(requests, ())
    assert requested
    assert _selected_edinet_source(financial, "160", usgaap_summary_requested=requested) == (
        "S100ZF9F",
        "2026-11-12 11:06",
        None,
        "2026-04-01",
        "2027-03-31",
    )
    assert _selected_edinet_source(financial, "160") is None
    for changed in (
        {"edinet_failure_reasons": "consolidation_dei_unavailable"},
        {"edinet_source_period_end": "2027-04-30"},
        {"cash_bridge_sources": {"interim": {"doc_id": "S100ZF9F"}}},
        {"consolidation_basis": "consolidated"},
    ):
        assert (
            _selected_edinet_source(
                {**financial, **changed}, "160", usgaap_summary_requested=requested
            )
            is None
        )


@pytest.mark.parametrize("standard", ["IFRS", "Japan GAAP"])
@pytest.mark.parametrize("ambiguous_purchase", [False, True])
def test_ifrs_investment_purchase_and_sale_are_separate_reported_cash_lines(
    tmp_path, monkeypatch, standard, ambiguous_purchase
):
    # Actual S100ZDGN current/prior amounts; the other periods/context and
    # contradictory inputs are synthetic, not additional source observations.
    purchase = "jpigp_cor:PurchaseOfInvestmentsInvCFIFRS"
    sale = "jpigp_cor:ProceedsFromSaleOfInvestmentsInvCFIFRS"
    _, _, archives, select = saved(
        tmp_path,
        monkeypatch,
        standard=standard,
        basis="consolidated",
        annual_case={"cash_facts": {"CurrentYearDuration": _facts({purchase: "0", sale: "12"})}},
        cash_facts={
            "InterimDuration": _facts({purchase: "-432942000000", sale: "267879000000"}),
            "Prior1InterimDuration": _facts({purchase: "-90702000000", sale: "22512000000"}),
        },
        extra_rows=[
            (purchase, "CurrentYearDuration", "JPY", "-7"),
            (sale, "InterimDuration_NonConsolidatedMember", "JPY", "999"),
            (purchase, "InterimInstant", "JPY", "-999"),
            *([(purchase, "InterimDuration", "USD", "-999")] if ambiguous_purchase else []),
            (sale.replace("jpigp_cor:", "issuer:"), "InterimDuration", "JPY", "999"),
            (
                "jpigp_cor:PaymentsForAcquisitionOfBusinessesInvCFIFRS",
                "InterimDuration",
                "JPY",
                "-9",
            ),
        ],
    )

    def read():
        return read_cash_bridge("1234", select()["1234"], archives, basis="consolidated", cutoff=AT)

    result = read()
    assert result is not None
    key = "reported_capital_allocation_facts"
    for name, context, values in (
        ("annual", "CurrentYearDuration", (0, 12)),
        ("interim", "InterimDuration", (-432_942_000_000, 267_879_000_000)),
        ("comparative_interim", "Prior1InterimDuration", (-90_702_000_000, 22_512_000_000)),
    ):
        period = result["periods"][name]
        facts = period.get(key, [])
        investment = [row for row in facts if row["source_concept"] in (purchase, sale)]
        if standard == "IFRS":
            expected = [
                _allocation_fact(sale, context, values[1], "investment_sale_proceeds", "investing"),
                _allocation_fact(purchase, context, values[0], "investment_purchase", "investing"),
            ]
            if ambiguous_purchase and name == "interim":
                expected = expected[:1]
            assert investment == expected
            remainder = [row for row in facts if row not in investment]
            if remainder:
                period[key] = remainder
            else:
                period.pop(key)
        else:
            assert not investment
    assert result["arithmetic_fcf"] == 115
    assert all(
        row["source_concept"] not in (purchase, sale)
        for row in result["reported_cash_ttm_evidence"]
    )
    with monkeypatch.context() as baseline:
        baseline.delitem(owner._CAPITAL_ALLOCATION_CONCEPTS, purchase)
        baseline.delitem(owner._CAPITAL_ALLOCATION_CONCEPTS, sale)
        assert result == read()


def _synthetic_pinned_pair(archives):
    # Deliberately bypass selection to exercise older saved pair references at
    # the read boundary; never a claim that an impossible receipt was observed.
    return CashBridgeSources(
        annual=Filing(
            doc_id=FY,
            sha256=archives.metadata(FY, 5).sha256,
            submitted_at=datetime(2026, 7, 1, 6, tzinfo=UTC),
        ),
        interim=Filing(
            doc_id=H,
            sha256=archives.metadata(H, 5).sha256,
            submitted_at=datetime(2026, 12, 5, 6, tzinfo=UTC),
        ),
    )


@pytest.mark.parametrize(
    ("which", "delta", "known", "accepted"),
    [
        ("annual", timedelta(days=-1), True, False),
        ("annual", timedelta(days=-1), False, False),
        ("annual", timedelta(hours=-1), True, False),
        ("annual", timedelta(hours=-1), False, True),
        ("annual", timedelta(0), True, True),
        ("annual", timedelta(hours=1), True, True),
        ("interim", timedelta(days=-1), False, False),
        ("interim", timedelta(hours=-1), True, False),
        ("interim", timedelta(hours=-1), False, True),
        ("interim", timedelta(0), True, True),
    ],
)
def test_cash_source_receipt_cannot_precede_known_submission(
    tmp_path, monkeypatch, which, delta, known, accepted
):
    submitted = (
        datetime(2026, 7, 1, 6, tzinfo=UTC)
        if which == "annual"
        else datetime(2026, 12, 5, 6, tzinfo=UTC)
    )
    store, _, archives, select = saved(
        tmp_path,
        monkeypatch,
        standard="Japan GAAP",
        basis="consolidated",
        receipt_at=submitted + delta if which == "interim" else AT,
        annual_receipt_at=submitted + delta if which == "annual" else AT,
        receipt_time_known=known,
        deis={"TypeOfCurrentPeriod": "HY"},
        extra_rows=[(EDINET_POST_PERIOD_ISSUE_ELEMENT, "InterimDuration", "－", "決議済。")],
    )
    references = select()
    assert bool(references) is accepted
    pair = _synthetic_pinned_pair(archives)
    reads = []
    get = store.get_bytes

    def tracked(key):
        if key.endswith(".zip"):
            reads.append(key)
        return get(key)

    monkeypatch.setattr(store, "get_bytes", tracked)
    result = dict(
        owner.read_edinet_pair_research("1234", pair, archives, basis="consolidated", cutoff=AT)
    )
    if accepted:
        assert result["cash_flow"]["arithmetic_fcf"] == 115
        assert result["post_period_events_note"]["reported_text"] == "決議済。"
        assert len(reads) == 2
    elif which == "annual":
        assert "cash_flow" not in result
        assert result["post_period_events_note"]["reported_text"] == "決議済。"
        assert len(reads) == 1
    else:
        assert not result
        assert not reads
    reads.clear()
    annual = owner.read_annual_cash_research(
        "1234",
        archives,
        doc_id=FY,
        submitted_at=pair.annual.submitted_at,
        expected_period=(date(2025, 5, 1), date(2026, 4, 30)),
        basis="consolidated",
        cutoff=AT,
    )
    valid_annual = accepted or which == "interim"
    assert (annual is not None) == valid_annual
    assert len(reads) == int(valid_annual)


@pytest.mark.parametrize("case", ["matched", "after_cutoff", "wrong_type1_issuer"])
def test_selected_annual_borrowing_text_block_keeps_table_cells(tmp_path, monkeypatch, case):
    # The existing 1873 source excerpt retains the actual tables; the DEI
    # and receipt/selection envelope below are synthetic, not new facts.
    _, _, native = native_edinet_store(tmp_path, monkeypatch)
    ticker, issuer = "1873", "E00197"
    concept = "jpcrp_cor:AnnexedConsolidatedDetailedScheduleOfBorrowingsTextBlock"
    context = "CurrentYearDuration"
    dei = {
        "SecurityCode": ticker + "0",
        "EDINETCode": issuer,
        "AccountingStandards": "Japan GAAP",
        "WhetherConsolidatedFinancialStatementsArePrepared": "true",
        "CurrentFiscalYearStartDate": "2025-05-01",
        "CurrentFiscalYearEndDate": "2026-04-30",
        "CurrentPeriodEndDate": "2026-04-30",
        "TypeOfCurrentPeriod": "FY",
        "AmendmentFlag": "false",
    }
    raw = body(
        True,
        standard="Japan GAAP",
        basis="consolidated",
        deis=dei,
        extra_rows=[(concept, context, "－", "flattened table text")],
    )
    xbrl_dei = {**dei, **({"EDINETCode": "E00000"} if case == "wrong_type1_issuer" else {})}
    excerpt = source_zip(
        "S100YR5P",
        replace={
            "</xbrli:xbrl>": (
                '<xbrli:context id="FilingDateInstant"><xbrli:entity>'
                '<xbrli:identifier scheme="http://disclosure.edinet-fsa.go.jp">E00197-000'
                "</xbrli:identifier></xbrli:entity><xbrli:period>"
                "<xbrli:instant>2026-07-22</xbrli:instant></xbrli:period></xbrli:context>"
                + "".join(
                    f'<jpdei_cor:{name}DEI contextRef="FilingDateInstant">{value}'
                    f"</jpdei_cor:{name}DEI>"
                    for name, value in xbrl_dei.items()
                )
                + "</xbrli:xbrl>"
            )
        },
    )
    csv = NativeArchive.from_response("S100YR5P", 5, EdinetResponse(AT, raw))
    xbrl = NativeArchive.from_response(
        "S100YR5P",
        1,
        EdinetResponse(AT + timedelta(days=1) if case == "after_cutoff" else AT, excerpt),
    )
    archives = native.publish((csv, xbrl))
    result = owner.read_selected_edinet_fields(
        ticker,
        owner.SelectedEdinetResearchReader(archives, "S100YR5P"),
        doc_id="S100YR5P",
        document_type="120",
        submitted_at=datetime(2026, 7, 22, 1, tzinfo=UTC),
        expected_period=(date(2025, 5, 1), date(2026, 4, 30)),
        basis="consolidated",
        cutoff=AT,
        requests=((concept, context),),
    )
    assert result is not None
    field = result["fields"][0]
    assert field["rows"][0]["raw_value"] == "flattened table text"
    if case != "matched":
        assert "structured_annual_borrowing_tables" not in field
        return
    evidence = field["structured_annual_borrowing_tables"]
    assert evidence["source"]["source_type"] == 1
    assert evidence["source"]["sha256"] == xbrl.metadata.sha256
    assert evidence["source"]["submitted_at"] == "2026-07-22T01:00:00+00:00"
    assert evidence["period_end"] == "2026-04-30"
    assert evidence["consolidation_basis"] == "consolidated"
    assert evidence["source_context"] == context
    first, later = evidence["tables"]
    assert first["source_locator"].endswith("/table[0]")
    assert first["cells"][0][2] == "当期末残高(百万円)"
    current_lease = next(row for row in first["cells"] if row[0] == "1年以内に返済予定のリース債務")
    assert current_lease[2] == "331"
    assert later["source_locator"].endswith("/table[1]")
    assert later["cells"][-1] == ["リース債務", "275", "52", "8", "-"]
    assert any("加重平均利率" in note for note in evidence["notes"])

    # Reading another exact field never opens type-1.
    def unexpected_read(_doc_id):
        pytest.fail("unrequested type-1 read")

    monkeypatch.setattr(archives, "read_xbrl_zip", unexpected_read)
    other = owner.read_selected_edinet_fields(
        ticker,
        owner.SelectedEdinetResearchReader(archives, "S100YR5P"),
        doc_id="S100YR5P",
        document_type="120",
        submitted_at=datetime(2026, 7, 22, 1, tzinfo=UTC),
        expected_period=(date(2025, 5, 1), date(2026, 4, 30)),
        basis="consolidated",
        cutoff=AT,
        requests=(("jpdei_cor:CurrentFiscalYearStartDateDEI", "FilingDateInstant"),),
    )
    assert other is not None
    assert "structured_annual_borrowing_tables" not in other["fields"][0]


@pytest.mark.parametrize("case", ["matched", "wrong_risk_scenario", "wrong_unit"])
def test_selected_ifrs_financial_risk_keeps_exact_current_tables(tmp_path, monkeypatch, case):
    # Synthetic identity and a reduced observed table layout. The source values
    # are raw cells from the 4503 form; this fixture is not a new issuer filing.
    _, _, native = native_edinet_store(tmp_path, monkeypatch)
    ticker, issuer = "1873", "E00197"
    concept = "jpigp_cor:NotesFinancialInstrumentsConsolidatedFinancialStatementsIFRSTextBlock"
    context = "CurrentYearDuration"
    dei = {
        "SecurityCode": ticker + "0",
        "EDINETCode": issuer,
        "AccountingStandards": "IFRS",
        "WhetherConsolidatedFinancialStatementsArePrepared": "true",
        "CurrentFiscalYearStartDate": "2025-05-01",
        "CurrentFiscalYearEndDate": "2026-04-30",
        "CurrentPeriodEndDate": "2026-04-30",
        "TypeOfCurrentPeriod": "FY",
        "AmendmentFlag": "false",
    }
    unit = "千円" if case == "wrong_unit" else "百万円"
    scenario = (
        "為替が1%上昇した場合"
        if case == "wrong_risk_scenario"
        else "変動金利の借入金の金利が1%上昇した場合"
    )
    sensitivity = (
        "<table><tr><td></td><td></td><td>(単位:百万円)</td></tr>"
        "<tr><td>項目</td><td>前連結会計年度(自2024年5月1日至2025年4月30日)</td>"
        "<td>当連結会計年度(自2025年5月1日至2026年4月30日)</td></tr>"
        "<tr><td>税引前利益への影響額</td><td>△2,981</td><td>△2,458</td></tr></table>"
    )
    note = (
        "<p>当連結会計年度(2026年4月30日)</p>"
        f'<table><tr><td colspan="7">(単位:{unit})</td></tr>'
        "<tr><td></td><td>帳簿価額</td><td>契約上のキャッシュ・フロー</td>"
        "<td>1年以内</td><td>1年超2年以内</td><td>2年超5年以内</td><td>5年超</td></tr>"
        "<tr><td>社債及び借入金</td><td>565,952</td><td>574,348</td><td>250,125</td>"
        "<td>122,200</td><td>181,920</td><td>20,104</td></tr></table>"
        # Same table headings, but a different preceding risk scenario.
        "<p>米ドル及びユーロに対して10%円高になった場合の税引前利益に与える影響額</p>"
        "<p>なお、その他の変動要因は一定であることを前提としています。</p>"
        + sensitivity
        + f"<p>{scenario}の税引前利益に与える影響額は、以下のとおりです。</p>"
        "<p>なお、その他の変動要因は一定であることを前提としています。</p>"
        + sensitivity
        + "<p>(注)上表の△は、金利が1%上昇した場合に、税引前利益に与える"
        "マイナスの影響額を意味しています。</p>"
    )
    raw = body(
        True,
        standard="IFRS",
        basis="consolidated",
        deis=dei,
        extra_rows=[(concept, context, "－", "flattened financial risk tables")],
    )
    excerpt = source_zip(
        "S100YR5P",
        replace={
            "<xbrli:xbrl ": (
                '<xbrli:xbrl xmlns:jpigp_cor="http://disclosure.edinet-fsa.go.jp/'
                'taxonomy/jpigp/2025-11-01/jpigp_cor" '
            ),
            "</xbrli:xbrl>": (
                '<xbrli:context id="FilingDateInstant"><xbrli:entity>'
                '<xbrli:identifier scheme="http://disclosure.edinet-fsa.go.jp">E00197-000'
                "</xbrli:identifier></xbrli:entity><xbrli:period>"
                "<xbrli:instant>2026-07-22</xbrli:instant></xbrli:period></xbrli:context>"
                + "".join(
                    f'<jpdei_cor:{name}DEI contextRef="FilingDateInstant">{value}</jpdei_cor:{name}DEI>'
                    for name, value in dei.items()
                )
                + f'<{concept} contextRef="{context}">{escape(note)}</{concept}>'
                + "</xbrli:xbrl>"
            ),
        },
    )
    csv = NativeArchive.from_response("S100YR5P", 5, EdinetResponse(AT, raw))
    xbrl = NativeArchive.from_response("S100YR5P", 1, EdinetResponse(AT, excerpt))
    fixed = native.publish((csv, xbrl))
    result = owner.read_selected_edinet_fields(
        ticker,
        owner.SelectedEdinetResearchReader(fixed, "S100YR5P"),
        doc_id="S100YR5P",
        document_type="120",
        submitted_at=datetime(2026, 7, 22, 1, tzinfo=UTC),
        expected_period=(date(2025, 5, 1), date(2026, 4, 30)),
        basis="consolidated",
        cutoff=AT,
        requests=((concept, context),),
    )
    assert result is not None
    field = result["fields"][0]
    assert field["rows"][0]["raw_value"] == "flattened financial risk tables"
    if case != "matched":
        assert "structured_annual_ifrs_financial_risk_tables" not in field
        return
    evidence = field["structured_annual_ifrs_financial_risk_tables"]
    assert evidence["source"]["sha256"] == xbrl.metadata.sha256
    assert evidence["period_end"] == "2026-04-30"
    maturity, risk = evidence["tables"]
    assert maturity["source_locator"].endswith("/table[0]")
    assert maturity["heading"] == "当連結会計年度(2026年4月30日)"
    assert maturity["unit_header"] == "(単位:百万円)"
    assert maturity["cells"][1] == [
        "社債及び借入金",
        "565,952",
        "574,348",
        "250,125",
        "122,200",
        "181,920",
        "20,104",
    ]
    assert risk["source_locator"].endswith("/table[2]")  # Not the FX table[1].
    assert risk["cells"][2] == ["税引前利益への影響額", "△2,981", "△2,458"]
    assert "変動金利の借入金の金利が1%上昇" in risk["scenario_text"][0]
    assert "マイナスの影響額" in risk["notes"][0]
