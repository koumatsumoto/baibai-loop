"""L3 reads one issuer and its L2 industry/macro context from the same Runs snapshot."""

import json

import pytest
from tests.helpers.model_generation import generation, publish_generation

from baibai_engine.cli.app import main
from baibai_engine.machine_analysis.generation.contracts import GeneratedModel, GenerationSubject


@pytest.mark.parametrize(("market", "subject"), [("JP", "1234"), ("US", "provider-instrument-id")])
def test_evidence_scope_is_the_named_issuer_plus_l2s_own_shared_context(
    tmp_path, capsys, market, subject
):
    seed = generation()
    sector = "industry-A"
    peer = "another-issuer"
    company_models = tuple(
        row.model_copy(update={"subject": subject}) for row in seed.models if row.subject == "1234"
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
                seed.result("market_context", "market"),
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
    assert {(row["subject"], row["model_id"]) for row in packet["models"]} == {
        (subject, "technical_analysis"),
        (subject, "company_financials"),
        (sector, "industry_trends"),
        ("market", "market_context"),
    }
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
    assert json.loads(capsys.readouterr().out)["observation"] == fixed.result(
        "company_financials", subject
    ).model_dump(mode="json")
    assert main([*args, "missing-issuer"]) == 1
    assert "no saved issuer observation" in capsys.readouterr().err

    for shared, model_id in (("market", "market_context"), (sector, "industry_trends")):
        for options in ([], ["--model", model_id]):
            assert main([*args, shared, *options]) == 1
            output = capsys.readouterr()
            assert output.out == ""
            assert "shared context instead of a stock" in output.err
        assert main(["investment-judgment", "shared-context", *args[2:], shared]) == 0
        assert json.loads(capsys.readouterr().out)["models"] == [
            fixed.result(model_id, shared).model_dump(mode="json")
        ]
