"""L3 reads one issuer and its L2 industry/macro context from the same Runs snapshot."""

import json
import sqlite3
from datetime import UTC, date, datetime
from hashlib import sha256

import pytest
from tests.helpers.model_generation import fixture_plan, generation, publish_generation

from baibai_engine.cli.app import main
from baibai_engine.machine_analysis.generation.contracts import (
    GeneratedModel,
    GenerationSubject,
    InputSnapshot,
)
from baibai_engine.primitives.json import canonical_json
from baibai_engine.storage.objects import r2


@pytest.mark.parametrize(
    ("market", "subject", "industry", "snapshot", "cash_reason"),
    [
        ("JP", "1234", "銀行業", "2026-10-24", "bank_funding_flows"),
        ("JP", "1234", "機械", "2026-10-24", None),
        ("JP", "1234", "機械", "2026-10-26", "business_model_unverified"),
        ("JP", "1234", None, "2026-10-24", "business_model_unverified"),
        ("US", "provider-instrument-id", "銀行業", "2026-10-24", None),
    ],
)
def test_evidence_scope_is_the_named_issuer_plus_l2s_own_shared_context(
    tmp_path, capsys, market, subject, industry, snapshot, cash_reason
):
    seed = generation()
    sector = "SECT"
    peer = "another-issuer"
    company_models = tuple(
        row.model_copy(update={"subject": subject}) for row in seed.models if row.subject == "1234"
    )
    issuer = GeneratedModel(
        subject=subject,
        model_id="market_context",
        calculation_revision="v1",
        payload={"master": {"sector_33": industry, "snapshot_date": snapshot}},
    )
    if industry is not None:
        company_models = (*company_models, issuer)
    shared_market = seed.result("market_context", "market")
    shared_market.payload["master"] = {"sector_33": "機械", "snapshot_date": "2026-10-24"}
    # 立会・連結範囲・残高根拠年度の違いは、両方の個社財務の取得経路で伝える。
    financial = next(m for m in company_models if m.model_id == "company_financials")
    period = {"start": "2025-07-01", "end": "2026-06-30"}
    financial.payload.update(
        earnings_price={"price_date": "2026-10-22"},
        expected_price_date="2026-10-23",
        financial={
            "edinet_source_doc_id": "annual",
            "edinet_capex_source": "purchase_of_fixed_assets",
            "edinet_reported_balances": {
                "consolidation_basis": "consolidated",
                "document_type": "120",
                "source_doc_id": "annual",
                "filing_fiscal_period": period,
            },
            "book_equity": {
                "statement_basis": "nonconsolidated",
                "measurement_date": "2026-09-30",
            },
            "net_cash_to_market_cap": 0,
            "edinet_reported_flows": {
                "period_kind": "annual",
                "amount_unit": "JPY",
                "source_doc_id": "annual",
                "amounts": {
                    "operating_cash_flow": 60,
                    "capex_ppe_reported": 40,
                    "capex_intangible_reported": 20,
                    "capex": 60,
                    "free_cash_flow": 0,
                },
                "filing_fiscal_period": period,
                "consolidation_basis": "non_consolidated",
            },
            "ev_ebitda": 3.12,
            "ttm_quality_ev_ebitda": "exact",
            "fcf_yield": 0.0,
            "ocf_yield": 0.2,
            "pcfr": 5.0,
            "ttm_quality_fcf_yield": "exact",
            "ocf_ttm_period": {"start": "2025-10-01", "end": "2026-09-30"},
        },
    )
    sector_model = GeneratedModel(
        subject=sector,
        model_id="industry_trends",
        calculation_revision="v1",
        payload={"growth": None},
    )
    peer_model = company_models[0].model_copy(update={"subject": peer})
    plan = {
        subject: GenerationSubject(
            scope="stock",
            model_ids=tuple(m.model_id for m in company_models),
            related_subjects=(sector,),
            related_subject_basis={sector: "reported industry grouping"},
        ),
        peer: GenerationSubject(scope="stock", model_ids=(peer_model.model_id,)),
        sector: GenerationSubject(scope="sector", model_ids=("industry_trends",)),
        "market": GenerationSubject(scope="market", model_ids=("market_context",)),
    }
    fixed = seed.model_copy(
        update={
            "schema_version": 2,
            "market": market,
            "subject_plan": plan,
            "models": (
                *company_models,
                sector_model,
                shared_market,
                peer_model,
            ),
        }
    )
    runs = tmp_path / "runs.sqlite"
    publish_generation(fixed, path=runs)
    args = [
        "opportunity",
        "evidence",
        "--runs-path",
        str(runs),
        "--market",
        market,
        "--generation-id",
        fixed.generation_id,
        "--subject",
    ]
    assert main([*args, subject]) == 0
    packet = json.loads(capsys.readouterr().out)
    assert (packet["market"], packet["subject"], packet["generation_id"]) == (
        market,
        subject,
        fixed.generation_id,
    )
    expected_models = {
        (subject, "technical_analysis"),
        (subject, "company_financials"),
        (sector, "industry_trends"),
        ("market", "market_context"),
    }
    if industry is not None:
        expected_models.add((subject, "market_context"))
    assert {(row["subject"], row["model_id"]) for row in packet["models"]} == expected_models
    assert packet["subject_plan"][subject]["related_subject_basis"] == {
        sector: "reported industry grouping"
    }
    assert peer not in packet["subject_plan"]
    assert {
        "quote_price",
        "current_value_per_share",
        "expected_return",
        "probability_of_gain",
    }.isdisjoint(packet)
    assert main([*args, subject, "--model", "company_financials"]) == 0
    single = json.loads(capsys.readouterr().out)
    assert single["observation"] == financial.model_dump(mode="json")
    assert single["observation"] in packet["models"]
    if cash_reason is None:
        assert "cash_flow_warning" not in packet
    else:
        assert packet["cash_flow_warning"]["reason"] == cash_reason
        assert packet["cash_flow_warning"]["affected_ratios"] == ["fcf_yield", "ocf_yield", "pcfr"]
    assert single.get("cash_flow_warning") == packet.get("cash_flow_warning")
    assert {"models", "subject_plan"}.isdisjoint(single)
    for result in (packet, single):
        if market == "JP":
            cash = result["reported_cash_after_ppe"]
            assert cash["operating_cash_flow_after_ppe"] == 20
            assert cash["capex_intangible_reported"] == 20
            assert cash["operating_cash_flow_after_ppe_and_intangible"] == 0
            if "cash_flow_warning" in result:
                assert result["cash_flow_warning"]["affected_amounts"] == [
                    "operating_cash_flow_after_ppe",
                    "operating_cash_flow_after_ppe_and_intangible",
                ]
            assert cash["consolidation_basis"] == "non_consolidated"
            assert result["valuation_price_warning"]["observed_price_date"] == "2026-10-22"
            assert result["valuation_scope_warning"]["affected_ratios"] == [
                "ev_ebitda",
                "net_cash_to_market_cap",
            ]
            assert result["reported_balance_filing"] == {
                "edinet_source_doc_id": "annual",
                "edinet_fiscal_year_end": "2026-06-30",
                "jquants_book_measurement_date": "2026-09-30",
                "ratios": ["ev_ebitda", "net_cash_to_market_cap"],
            }
            basis = result["reported_annual_basis"]
            assert basis["affected_ratios"] == ["fcf_yield", "ev_ebitda"]
            assert basis["filing_fiscal_period"] == period
            assert basis["consolidation_basis"] == "non_consolidated"
        else:
            assert "reported_cash_after_ppe" not in result
            assert "reported_annual_basis" not in result
            assert "valuation_price_warning" not in result
            assert "valuation_scope_warning" not in result
            assert "reported_balance_filing" not in result
    assert main([*args, subject, "--model", "technical_analysis"]) == 0
    technical = json.loads(capsys.readouterr().out)
    assert "valuation_price_warning" not in technical
    assert "valuation_scope_warning" not in technical
    assert "reported_balance_filing" not in technical
    assert "cash_flow_warning" not in technical
    assert "reported_annual_basis" not in technical
    missing = "9999" if market == "JP" else "missing-issuer"
    assert main([*args, missing]) == 1
    assert "no saved issuer observation" in capsys.readouterr().err

    for shared, model_id in (("market", "market_context"), (sector, "industry_trends")):
        for options in ([], ["--model", model_id]):
            assert main([*args, shared, *options]) == 1
            output = capsys.readouterr()
            assert output.out == ""
            reason = (
                "ticker must be a 4-character ASCII alphanumeric string"
                if market == "JP" and shared == "market"
                else "shared context instead of a stock"
            )
            assert reason in output.err
        assert main(["investment-judgment", "shared-context", *args[2:], shared]) == 0
        assert json.loads(capsys.readouterr().out)["models"] == [
            fixed.result(model_id, shared).model_dump(mode="json")
        ]


@pytest.mark.parametrize(
    ("ocf", "ppe", "expected"),
    [(100, 128, -28), (-10, 0, -10), (0, 0, 0), (None, 4, None), (8, None, None), (8, -3, None)],
)
def test_interim_cash_uses_only_the_same_filing_even_without_a_yield(
    tmp_path, capsys, ocf, ppe, expected
):
    fixed = generation()
    financial = fixed.result("company_financials", "1234")
    financial.payload["financial"] = {
        "ocf_ttm": 955,
        "fcf_yield": None,
        "edinet_reported_flows": {
            "period_kind": "interim",
            "filing_fiscal_period": {"start": "2026-04-01", "end": "2027-03-31"},
            "source_doc_id": "interim",
            "consolidation_basis": "consolidated",
            "amount_unit": "JPY",
            "amounts": {
                "operating_cash_flow": ocf,
                "capex_ppe_reported": ppe,
                "capex_intangible_reported": None,
                "free_cash_flow": None,
            },
        },
    }
    runs = tmp_path / "runs.sqlite"
    publish_generation(fixed, path=runs)
    args = [
        "opportunity",
        "evidence",
        "--runs-path",
        str(runs),
        "--market",
        "JP",
        "--generation-id",
        fixed.generation_id,
        "--subject",
        "1234",
        "--model",
        "company_financials",
    ]
    assert main(args) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["observation"] == financial.model_dump(mode="json")
    assert "reported_annual_basis" not in result
    if expected is None:
        assert "reported_cash_after_ppe" not in result
        return
    cash = result["reported_cash_after_ppe"]
    assert cash["source_doc_id"] == "interim"
    assert cash["period_kind"] == "interim"
    assert cash["operating_cash_flow_after_ppe"] == expected
    assert cash["capex_ppe_reported"] == ppe
    assert "取得科目だけを差し引いた額" in cash["interpretation"]
    assert "別掲の取得支出は加味していない" in cash["interpretation"]
    # 書類自身に保存済みの年度は中間期の実測CF期間ではない。
    assert (
        cash["filing_fiscal_period"]
        == financial.payload["financial"]["edinet_reported_flows"]["filing_fiscal_period"]
    )
    assert "measurement_period" not in cash
    assert "source_submit_datetime" not in cash
    assert "中間期の報告額（直近12か月ではない）" in cash["interpretation"]
    assert cash["operating_cash_flow"] == ocf
    assert result["cash_flow_warning"]["affected_amounts"] == ["operating_cash_flow_after_ppe"]


@pytest.mark.parametrize("model_args", [[], ["--model", "company_financials"]])
@pytest.mark.parametrize("http_status", [403, 429])
@pytest.mark.parametrize("basis", ["non_consolidated", None])
def test_optional_edinet_storage_stop_preserves_saved_issuer_context(
    tmp_path, capsys, monkeypatch, model_args, http_status, basis
):
    fixed = generation()
    financial = fixed.result("company_financials", "1234")
    financial.payload["financial"] = {
        "consolidation_basis": basis,
        "cash_bridge_sources": {
            "annual": {
                "doc_id": "S1000001",
                "sha256": "a" * 64,
                "submitted_at": "2026-06-18T00:00:00Z",
            },
            "interim": {
                "doc_id": "S1000002",
                "sha256": "b" * 64,
                "submitted_at": "2026-10-22T00:00:00Z",
            },
        },
    }
    selection = "c" * 64
    descriptor = {"format": "edinet-input-v1", "selection_sha256": selection}
    digest = sha256(canonical_json(descriptor).encode()).hexdigest()
    fixed.inputs["edinet"] = InputSnapshot(
        kind="native_l1", reference=f"edinet-{digest}", sha256=digest, descriptor=descriptor
    )
    runs = tmp_path / "runs.sqlite"
    publish_generation(fixed, path=runs)
    calls = []

    class StoppedStorage:
        def get_bytes_with_metadata(self, key):
            calls.append(key)
            raise r2.R2OperationStopped("private test sentinel", http_status=http_status)

        def close(self):
            calls.append("closed")

    monkeypatch.setattr(r2, "Boto3R2Store", lambda **_: StoppedStorage())
    args = [
        "opportunity",
        "evidence",
        "--runs-path",
        str(runs),
        "--market",
        "JP",
        "--generation-id",
        fixed.generation_id,
        "--subject",
        "1234",
        *model_args,
    ]
    assert main(args) == 0
    core = json.loads(capsys.readouterr().out)
    assert calls == []
    assert main([*args, "--edinet-cash-flow"]) == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out) == {
        **core,
        "supplemental_edinet_cash_flow": None,
        "edinet_cash_flow_unavailable": "no_eligible_retained_source_pair"
        if basis is None
        else "retained_source_read_failed",
    }
    if basis is None:
        assert calls == []
        assert not captured.err
    else:
        assert calls == [f"fixed-inputs/edinet/v1/selections/{selection}.json", "closed"]
        assert "R2OperationStopped" in captured.err
    assert "private test sentinel" not in captured.err


@pytest.mark.parametrize(
    ("submitted", "book_date", "book_scope", "has_ratio", "expected"),
    [
        ("2026-05-14 15:45", "2026-09-30", "consolidated", True, True),
        ("2026-09-30 00:01", "2026-09-30", "consolidated", True, False),
        ("2026-09-29T15:01:00+00:00", "2026-09-30", "consolidated", True, False),
        ("2026-10-01 15:45", "2026-09-30", "consolidated", True, False),
        ("unknown", "2026-09-30", "consolidated", True, False),
        (None, "2026-09-30", "consolidated", True, False),
        ("2026-05-14 15:45", None, "consolidated", True, False),
        ("2026-05-14 15:45", "2026-09-30", "nonconsolidated", True, False),
        ("2026-05-14 15:45", "2026-09-30", "consolidated", False, False),
    ],
)
def test_older_same_scope_interim_balance_filing_is_identified_in_named_evidence(
    tmp_path, capsys, submitted, book_date, book_scope, has_ratio, expected
):
    # 7505: the May EDINET half-year filing and the November earnings release
    # share a fiscal year and consolidation scope, but not a balance sheet.
    seed = generation()
    financial = seed.result("company_financials", "1234").model_copy(update={"subject": "7505"})
    ratio = 4_092_301_000 / 18_708_099_200 if has_ratio else None
    financial.payload["financial"] = {
        "net_cash_to_market_cap": ratio,
        "edinet_reported_balances": {
            "document_type": "160",
            "source_doc_id": "S100Y3LN",
            "source_submit_datetime": submitted,
            "consolidation_basis": "consolidated",
            "filing_fiscal_period": {"start": "2025-10-01", "end": "2026-09-30"},
            "measurement_date": {"date": None, "reason": "fact_date_not_retained"},
            "amounts": {"cash": 5_347_380_000, "debt": 1_255_079_000, "net_cash": 4_092_301_000},
        },
        "book_equity": {
            "statement_basis": book_scope,
            "measurement_date": book_date,
            "disclosure_number": "20261110572093",
            "disclosed_at": "2026-11-11",
        },
    }
    fixed = seed.model_copy(
        update={
            "as_of": date(2026, 11, 27),
            "evaluation_time": datetime(2026, 11, 28, tzinfo=UTC),
            "subject_plan": fixture_plan(stocks=("7505",)),
            "models": (financial,),
        }
    )
    runs = tmp_path / "runs.sqlite"
    assert publish_generation(fixed, path=runs)
    before = runs.read_bytes()
    args = [
        "opportunity",
        "evidence",
        "--runs-path",
        str(runs),
        "--market",
        "JP",
        "--generation-id",
        fixed.generation_id,
        "--subject",
        "7505",
    ]
    for options in ([], ["--model", "company_financials"]):
        assert main([*args, *options]) == 0
        result = json.loads(capsys.readouterr().out)
        if expected:
            assert result["reported_balance_filing"] == {
                "edinet_source_doc_id": "S100Y3LN",
                "edinet_source_submit_date": "2026-05-14",
                "jquants_book_measurement_date": "2026-09-30",
                "ratios": ["net_cash_to_market_cap"],
            }
            assert "valuation_scope_warning" not in result
        else:
            assert "reported_balance_filing" not in result
        observed = result["observation"] if options else result["models"][0]
        assert observed == financial.model_dump(mode="json")
    assert runs.read_bytes() == before


@pytest.mark.parametrize("market", ["JP", "US"])
def test_full_multi_evidence_restores_each_issuer_and_owned_context_once(
    tmp_path, monkeypatch, capsys, market
):
    from baibai_engine.machine_analysis.generation import query

    seed = generation()
    if market == "JP":
        first, second, missing, unrelated = "123A", "5678", "9999", "2468"
    else:
        first, second, missing, unrelated = (
            "us:provider:A",
            "us:provider:a",
            "us:provider:missing",
            "us:provider:unrelated",
        )
    sector_a, sector_b, ancestor, outside = "SECA", "SECB", "ANCE", "OUTS"
    financial = seed.result("company_financials", "1234")
    shared = seed.result("market_context", "market")
    assert financial is not None
    assert shared is not None
    financials = tuple(
        financial.model_copy(
            update={
                "subject": subject,
                "payload": {
                    "earnings_price": {"price_date": price},
                    "expected_price_date": "2026-10-23",
                    "financial": {"fcf_yield": 0.10, "ocf_yield": 0.2, "pcfr": 5.0},
                },
            }
        )
        for subject, price in ((first, "2026-10-22"), (second, "2026-10-23"))
    )
    issuer_contexts = tuple(
        GeneratedModel(
            subject=subject,
            model_id="market_context",
            calculation_revision="v1",
            payload={
                "master": {"sector_33": industry, "snapshot_date": "2026-10-24"},
                "price": {"source": subject},
                **(
                    {"listed_successor_plan": {"conditions": ["approval"]}}
                    if subject == first
                    else {}
                ),
            },
        )
        for subject, industry in ((first, "銀行業"), (second, "機械"))
    )
    sector_models = tuple(
        shared.model_copy(update={"subject": subject, "payload": {"sector": subject}})
        for subject in (sector_a, sector_b, ancestor, outside)
    )
    models = (
        *financials,
        *issuer_contexts,
        shared,
        *sector_models,
        financial.model_copy(update={"subject": unrelated}),
    )
    plan = {
        first: GenerationSubject(
            scope="stock",
            model_ids=("company_financials", "market_context"),
            related_subjects=(sector_a,),
        ),
        second: GenerationSubject(
            scope="stock",
            model_ids=("company_financials", "market_context"),
            related_subjects=(sector_b,),
        ),
        missing: GenerationSubject(scope="stock", model_ids=("company_financials",)),
        unrelated: GenerationSubject(scope="stock", model_ids=("company_financials",)),
        sector_a: GenerationSubject(
            scope="sector", model_ids=("market_context",), related_subjects=(ancestor,)
        ),
        sector_b: GenerationSubject(scope="sector", model_ids=("market_context",)),
        ancestor: GenerationSubject(scope="sector", model_ids=("market_context",)),
        outside: GenerationSubject(scope="sector", model_ids=("market_context",)),
        "market": GenerationSubject(scope="market", model_ids=("market_context",)),
    }
    fixed = seed.model_copy(update={"market": market, "subject_plan": plan, "models": models})
    runs = tmp_path / "runs.sqlite"
    publish_generation(fixed, path=runs)
    # Unselected corrupt rows must not be decoded or leak into another issuer's slice.
    with sqlite3.connect(runs) as db:
        db.execute(
            "UPDATE generated_model SET payload_gzip=? WHERE subject IN (?, ?)",
            (b"invalid", unrelated, outside),
        )
    original = runs.read_bytes()
    args = [
        "opportunity",
        "evidence",
        "--runs-path",
        str(runs),
        "--market",
        market,
        "--generation-id",
        fixed.generation_id,
    ]
    calls = []
    read = query.read_research_model_inputs

    def counted(*args, **kwargs):
        calls.append(tuple(kwargs["targets"]))
        return read(*args, **kwargs)

    monkeypatch.setattr(query, "read_research_model_inputs", counted)
    monkeypatch.setattr(
        r2, "Boto3R2Store", lambda **_: pytest.fail("ordinary full evidence must be local")
    )
    single = {}
    for subject in (first, second):
        assert main([*args, "--subject", subject]) == 0
        single[subject] = json.loads(capsys.readouterr().out)
    calls.clear()
    for order in ((second, first), (first, second)):
        assert main([*args, "--subject", order[0], "--subject", order[1]]) == 0
        assert calls.pop() == order
        assert not calls
        batch = json.loads(capsys.readouterr().out)
        entries = batch.pop("subjects")
        assert [entry["subject"] for entry in entries] == list(order)
        assert {row["subject"] for row in batch["models"]} == set(plan) - {
            missing,
            unrelated,
            outside,
        }
        assert len({(row["subject"], row["model_id"]) for row in batch["models"]}) == len(
            batch["models"]
        )
        for entry in entries:
            subject = entry["subject"]
            closure = set(entry.pop("observation_subjects"))
            assert closure == (
                {first, sector_a, ancestor, "market"}
                if subject == first
                else {second, sector_b, "market"}
            )
            restored = {
                **batch,
                **entry,
                "subject_plan": {
                    key: value for key, value in batch["subject_plan"].items() if key in closure
                },
                "models": [row for row in batch["models"] if row["subject"] in closure],
            }
            assert restored == single[subject]
    assert runs.read_bytes() == original
    # Missing, shared target or normalized duplicate must not emit partial JSON.
    for subject, reason in (
        (missing, "no saved issuer observation"),
        ("9998" if market == "JP" else "us:provider:absent", "no saved issuer observation"),
        (sector_a, "shared context instead of a stock"),
        (first.lower() if market == "JP" else first, "duplicate evidence subjects"),
    ):
        assert main([*args, "--subject", first, "--subject", subject]) == 1
        out = capsys.readouterr()
        assert not out.out
        assert reason in out.err
    calls.clear()
    for option in (
        ["--edinet-cash-flow"],
        ["--edinet-source-field", "jppfs_cor:PurchaseOfSoftwareInvCF", "InterimDuration"],
        ["--edinet-source-label", "自己株式", "InterimDuration"],
    ):
        assert main([*args, "--subject", first, "--subject", second, *option]) == 1
        out = capsys.readouterr()
        assert not out.out
        assert "optional EDINET source reads" in out.err
    assert not calls
    for flag, value in (
        ("--market", "US" if market == "JP" else "JP"),
        ("--generation-id", "absent"),
    ):
        wrong = list(args)
        wrong[wrong.index(flag) + 1] = value
        # The requested identifier must be syntactically valid in the chosen market.
        targets = (
            (first, second) if flag == "--generation-id" or market == "JP" else ("1234", "5678")
        )
        assert main([*wrong, "--subject", targets[0], "--subject", targets[1]]) == 1
        out = capsys.readouterr()
        assert not out.out
        assert "generation not found for the requested market" in out.err
    # A chosen corrupt payload is different: the entire batch must fail.
    with sqlite3.connect(runs) as db:
        db.execute(
            "UPDATE generated_model SET payload_gzip=? WHERE subject=? AND model_id=?",
            (b"invalid", first, "company_financials"),
        )
    corrupted = runs.read_bytes()
    assert main([*args, "--subject", second, "--subject", first]) == 1
    out = capsys.readouterr()
    assert not out.out
    assert "Not a gzipped file" in out.err
    assert runs.read_bytes() == corrupted


@pytest.mark.parametrize("market", ["JP", "US"])
def test_selected_models_share_one_read_without_changing_single_model_results(
    tmp_path, monkeypatch, capsys, market
):
    from baibai_engine.machine_analysis.generation import query

    seed = generation()
    first, second = ("123A", "5678") if market == "JP" else ("us:provider:A", "us:provider:a")
    financial = seed.result("company_financials", "1234")
    shared = seed.result("market_context", "market")
    assert financial is not None
    assert shared is not None
    models = (
        financial.model_copy(
            update={
                "subject": first,
                "payload": {
                    "earnings_price": {"price_date": "2026-10-22"},
                    "expected_price_date": "2026-10-23",
                    "financial": {"fcf_yield": 0.10, "ocf_yield": 0.20},
                },
            }
        ),
        financial.model_copy(update={"subject": second}),
        GeneratedModel(
            subject=first,
            model_id="market_context",
            calculation_revision="v1",
            payload={
                "master": {"sector_33": "銀行業", "snapshot_date": "2026-10-24"},
                "price": {"turnover_window": {"median_yen": 123456}},
            },
        ),
        shared,
    )
    fixed = seed.model_copy(
        update={
            "market": market,
            "subject_plan": fixture_plan(models, stocks=(first, second), market=True),
            "models": models,
        }
    )
    runs = tmp_path / "runs.sqlite"
    publish_generation(fixed, path=runs)
    original = runs.read_bytes()
    args = [
        "opportunity",
        "evidence",
        "--runs-path",
        str(runs),
        "--market",
        market,
        "--generation-id",
        fixed.generation_id,
    ]
    subjects = ["--subject", second, "--subject", first]
    requested = ("market_context", "company_financials", "company_growth")
    singles = {}
    for model_id in requested:
        assert main([*args, *subjects, "--model", model_id]) == 0
        singles[model_id] = json.loads(capsys.readouterr().out)
    read = query.stream_generation_subjects
    calls = []

    def counted(*args, **kwargs):
        calls.append((tuple(kwargs["subjects"]), tuple(kwargs["model_ids"])))
        return read(*args, **kwargs)

    monkeypatch.setattr(query, "stream_generation_subjects", counted)
    monkeypatch.setattr(
        r2, "Boto3R2Store", lambda **_: pytest.fail("selected-model evidence must remain local")
    )
    options = [flag for model_id in requested for flag in ("--model", model_id)]
    assert main([*args, *subjects, *options]) == 0
    result = json.loads(capsys.readouterr().out)
    assert calls == [((second, first), requested)]
    assert [item["subject"] for item in result["observations"]] == [second, first]
    for index, entry in enumerate(result["observations"]):
        assert [item["model_id"] for item in entry["models"]] == list(requested)
        for model in entry["models"]:
            model_id = model["model_id"]
            assert {
                "subject": entry["subject"],
                **{key: value for key, value in model.items() if key != "model_id"},
            } == singles[model_id]["observations"][index]
    assert result["observations"][0]["models"][0] == {
        "model_id": "market_context",
        "observation": None,
        "reason": "no_saved_observation",
    }
    assert (
        result["observations"][1]["models"][0]["observation"]["payload"]["price"][
            "turnover_window"
        ]["median_yen"]
        == 123456
    )
    assert all(item["subject"] != "market" for item in result["observations"])
    common = {k: v for k, v in result.items() if k != "observations"}
    assert all(
        {k: v for k, v in single.items() if k != "observations"} == common
        for single in singles.values()
    )
    # A single issuer may request several models; missing planned results keep their cells.
    assert main([*args, "--subject", first, *options]) == 0
    one = json.loads(capsys.readouterr().out)
    assert [item["model_id"] for item in one["observations"][0]["models"]] == list(requested)
    # Financial notes reuse the issuer market model, without exposing it when not requested.
    calls.clear()
    assert main([*args, *subjects, *options[2:]]) == 0
    implicit_context = json.loads(capsys.readouterr().out)
    assert implicit_context["observations"] == [
        {"subject": entry["subject"], "models": entry["models"][1:]}
        for entry in result["observations"]
    ]
    assert calls == [
        ((second, first), (*requested[1:], "market_context") if market == "JP" else requested[1:])
    ]
    calls.clear()
    for extra, reason in (
        (
            ["--model", "company_financials", "--model", "company_financials"],
            "duplicate evidence models",
        ),
        (
            [*options, "--edinet-cash-flow"],
            "multiple models cannot use optional EDINET source reads",
        ),
        (
            [
                *options,
                "--edinet-source-field",
                "jppfs_cor:PurchaseOfSoftwareInvCF",
                "InterimDuration",
            ],
            "multiple models cannot use optional EDINET source reads",
        ),
        (
            [*options, "--edinet-source-label", "自己株式", "InterimDuration"],
            "multiple models cannot use optional EDINET source reads",
        ),
    ):
        assert main([*args, "--subject", first, *extra]) == 1
        out = capsys.readouterr()
        assert not out.out
        assert reason in out.err
    assert not calls
    assert main([*args, "--subject", first, *options, "--model", "misspelled"]) == 1
    out = capsys.readouterr()
    assert not out.out
    assert "no saved observation or planned stock model" in out.err
    assert runs.read_bytes() == original
    with sqlite3.connect(runs) as db:
        db.execute(
            "UPDATE generated_model SET payload_gzip=? WHERE subject=? AND model_id=?",
            (b"invalid", first, "company_financials"),
        )
    corrupted = runs.read_bytes()
    assert main([*args, *subjects, *options]) == 1
    out = capsys.readouterr()
    assert not out.out
    assert "Not a gzipped file" in out.err
    assert runs.read_bytes() == corrupted
