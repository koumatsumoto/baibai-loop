"""Synthetic fixed-source tests only. No private assessment or live access."""

import json
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256

import pytest

from baibai_engine.opportunities.model import (
    OpportunityAssessment,
    OpportunityReview,
    ReviewedOpportunity,
)
from baibai_engine.primitives.json import encode_json
from baibai_engine.strategy_lab.comparison import StrategyScope
from baibai_engine.strategy_lab.source import (
    AssessmentRoleBinding,
    ScenarioRoleBinding,
    StrategyBindingPlan,
    StrategySourceReceipt,
    bind_strategy_input,
    read_strategy_binding_plan,
    read_strategy_input,
    scenario_sha256,
)

ASOF = date(2025, 2, 4)
QUOTE_DATE = date(2025, 2, 3)
HORIZON = date(2025, 8, 31)
PUBLISHED = datetime(2025, 2, 4, 9, tzinfo=UTC)


def digest(data):
    return sha256(data).hexdigest()


def reviewed(ticker, *, horizon=HORIZON, valued=True, market="JP", usual_terminal="118"):
    draft = OpportunityAssessment.model_validate(
        {
            "market": market,
            "ticker": ticker,
            "company_name": "Synthetic company only",
            "share_class": "common",
            "currency": "JPY" if market == "JP" else "USD",
            "as_of": ASOF.isoformat(),
            "quote_date": QUOTE_DATE.isoformat(),
            "quote_price": "100",
            "horizon_end": horizon.isoformat(),
            "author": "Synthetic writer",
            "conclusion": "supported" if valued else "undetermined",
            "rationale": "Synthetic raw rationale marker, not exported to strategy.",
            "countercase": "Synthetic source countercase.",
            "revisit_when": "Synthetic source revisit.",
            "evidence": [{"label": "Synthetic source only"}],
            "current_value_per_share": "125" if valued else None,
            "scenarios": (
                [
                    {"label": "Case A", "terminal_value": "94", "distributions": "3"},
                    {"label": "Case B", "terminal_value": "140", "distributions": "6"},
                    {"label": "Case C", "terminal_value": usual_terminal, "distributions": "5"},
                ]
                if valued
                else []
            ),
        }
    )
    return ReviewedOpportunity(
        assessment=draft,
        review=OpportunityReview(
            assessment_sha256=draft.digest(),
            reviewer="Synthetic reviewer",
            reviewed_at=PUBLISHED - timedelta(hours=1),
        ),
    )


def serving_bytes(items, *, published_at=PUBLISHED, market="JP"):
    core = {"schema_version": 1, "market": market, "status": "ready", "items": items}
    return encode_json(
        {
            **core,
            "generation": digest(encode_json(core).encode()),
            "published_at": published_at.isoformat(),
        }
    ).encode()


def binding(row, *, recession=0):
    usual = ScenarioRoleBinding(
        index=2,
        scenario_sha256=scenario_sha256(row.assessment.scenarios[2]),
        reason="Synthetic middle scenario is the intended ordinary case.",
    )
    return AssessmentRoleBinding(
        assessment_id=row.assessment_id,
        usual=usual,
        recession=(
            ScenarioRoleBinding(
                index=recession,
                scenario_sha256=scenario_sha256(row.assessment.scenarios[recession]),
                reason="Synthetic explicitly chosen recession scenario.",
            )
            if recession is not None
            else None
        ),
        recession_unavailable_reason="Synthetic recession role is unresolved."
        if recession is None
        else None,
    )


def sample(*, market="JP", usual_terminal="118"):
    tickers = (
        ("1234", "2345", "3456", "5678") if market == "JP" else ("SYNAA", "SYNBB", "SYNCC", "SYNDD")
    )
    common = {"market": market, "usual_terminal": usual_terminal}
    records = tuple(
        sorted(
            (
                reviewed(tickers[0], **common),
                reviewed(tickers[1], horizon=date(2025, 10, 31), **common),
                reviewed(tickers[2], valued=False, **common),
                reviewed(tickers[3], **common),
            ),
            key=lambda row: row.assessment.ticker,
        )
    )
    source = encode_json(
        {
            "schema_version": 1,
            "market": market,
            "records": [r.model_dump(mode="json") for r in records],
        }
    ).encode()
    items = [
        row.public_view().model_dump(mode="json")
        for row in records
        if row.assessment.current_value_per_share is not None
    ]
    public = serving_bytes(items, market=market)
    receipt = StrategySourceReceipt(
        market=market,
        published_generation=json.loads(public)["generation"],
        reviewed_collection_sha256=digest(source),
        public_collection_sha256=digest(public),
        published_at=PUBLISHED,
        serving_last_modified_at=PUBLISHED + timedelta(seconds=1),
        public_report_count=len(items),
        selected_report_count=2,
    )
    scope = StrategyScope(
        market=market,
        as_of=ASOF,
        quote_date=QUOTE_DATE,
        horizon_end=HORIZON,
        collection_sha256=digest(source),
        report_count=2,
    )
    bindings = (binding(records[3], recession=None), binding(records[0]))
    return source, public, receipt, scope, bindings


def bind(source, public, receipt, scope, bindings):
    return bind_strategy_input(source, public, receipt=receipt, scope=scope, role_bindings=bindings)


def test_full_fixed_slice_and_explicit_roles(tmp_path):
    data = bind(*sample())
    first, second = data.subjects
    assert [s.ticker for s in data.subjects] == ["1234", "5678"]
    assert first.usual.index == 2
    assert first.usual.terminal_value == 118
    assert first.recession.index == 0
    assert first.quote_price == 100
    assert second.recession is None
    assert second.recession_unavailable_reason
    payload = data.model_dump_json()
    assert "Synthetic raw rationale marker" not in payload
    assert "distributions" not in payload
    path = tmp_path / "synthetic-input.json"
    path.write_text(payload, encoding="utf-8")
    assert read_strategy_input(path) == data
    assert read_strategy_input(path).seed_sha256 == data.seed_sha256


def test_binding_for_one_valued_report_cannot_hide_another():
    source, public, receipt, scope, bindings = sample()
    with pytest.raises(ValueError, match="complete fixed slice"):
        bind(source, public, receipt, scope, bindings[:1])


def test_role_digest_must_match_the_actual_original_scenario():
    source, public, receipt, scope, bindings = sample()
    bad_role = bindings[0].usual.model_copy(update={"scenario_sha256": "0" * 64})
    bad = bindings[0].model_copy(update={"usual": bad_role})
    with pytest.raises(ValueError, match="exact reviewed source"):
        bind(source, public, receipt, scope, (bad, bindings[1]))


def test_public_projection_amount_cannot_replace_reviewed_amount():
    source, public, receipt, scope, bindings = sample()
    items = json.loads(public)["items"]
    items[0]["scenarios"][2]["terminal_value"] = "999"
    changed = serving_bytes(items)
    changed_receipt = receipt.model_copy(
        update={
            "public_collection_sha256": digest(changed),
            "published_generation": json.loads(changed)["generation"],
        }
    )
    with pytest.raises(ValueError, match="serving valued membership or quoted amounts"):
        bind(source, changed, changed_receipt, scope, bindings)


def test_same_collection_generation_cannot_hide_missing_item():
    source, public, receipt, scope, bindings = sample()
    items = json.loads(public)["items"][:-1]
    changed = serving_bytes(items)
    changed_receipt = receipt.model_copy(
        update={
            "public_collection_sha256": digest(changed),
            "published_generation": json.loads(changed)["generation"],
            "public_report_count": len(items),
        }
    )
    with pytest.raises(ValueError, match="serving valued membership"):
        bind(source, changed, changed_receipt, scope, bindings)


def test_review_core_digest_must_still_match():
    source, public, receipt, scope, bindings = sample()
    obj = json.loads(source)
    obj["records"][0]["assessment"]["quote_price"] = "201"
    changed = encode_json(obj).encode()
    scope = scope.model_copy(update={"collection_sha256": digest(changed)})
    receipt = receipt.model_copy(update={"reviewed_collection_sha256": digest(changed)})
    with pytest.raises(ValueError, match="invalid reviewed source collection"):
        bind(changed, public, receipt, scope, bindings)


def test_source_and_public_digest_must_equal_the_verified_receipt():
    source, public, receipt, scope, bindings = sample()
    with pytest.raises(ValueError, match="fixed receipt"):
        bind(source + b" ", public, receipt, scope, bindings)
    with pytest.raises(ValueError, match="fixed receipt"):
        bind(source, public + b" ", receipt, scope, bindings)


def test_source_review_cannot_postdate_the_fixed_serving_snapshot():
    source, public, receipt, scope, bindings = sample()
    earlier = PUBLISHED - timedelta(hours=2)
    changed = serving_bytes(json.loads(public)["items"], published_at=earlier)
    receipt = receipt.model_copy(
        update={"public_collection_sha256": digest(changed), "published_at": earlier}
    )
    with pytest.raises(ValueError, match="serving receipt"):
        bind(source, changed, receipt, scope, bindings)


def test_reduced_input_requires_the_same_scope_on_every_row(tmp_path):
    data = bind(*sample()).model_dump(mode="json")
    data["subjects"][0]["quote_date"] = "2025-02-01"
    path = tmp_path / "synthetic-input.json"
    path.write_text(encode_json(data), encoding="utf-8")
    with pytest.raises(ValueError, match="invalid fixed strategy input"):
        read_strategy_input(path)


def test_explicit_binding_plan_reads_and_reproduces_seed(tmp_path):
    source, public, receipt, scope, bindings = sample()
    plan = StrategyBindingPlan(receipt=receipt, scope=scope, role_bindings=bindings)
    path = tmp_path / "synthetic-binding-plan.json"
    path.write_text(plan.model_dump_json(), encoding="utf-8")
    saved = read_strategy_binding_plan(path)
    assert saved == plan
    assert bind(source, public, saved.receipt, saved.scope, saved.role_bindings) == bind(*sample())


def test_serving_metadata_and_publication_can_share_one_wall_clock_second():
    _, _, receipt, _, _ = sample()
    payload = receipt.model_dump(mode="python")
    payload["published_at"] = PUBLISHED + timedelta(microseconds=999999)
    payload["serving_last_modified_at"] = PUBLISHED
    assert StrategySourceReceipt.model_validate(payload).published_at.microsecond == 999999
    payload["serving_last_modified_at"] = PUBLISHED - timedelta(seconds=1)
    with pytest.raises(ValueError, match="inconsistent strategy source receipt"):
        StrategySourceReceipt.model_validate(payload)


@pytest.mark.parametrize("kind", ["reviewed", "serving"])
def test_ambiguous_source_fails_even_with_a_matching_fixed_receipt(kind):
    source, public, receipt, scope, bindings = sample()
    if kind == "reviewed":
        bad = b'{"records":[],' + source[1:]
        assert json.loads(bad) == json.loads(source)
        source = bad
        receipt = receipt.model_copy(update={"reviewed_collection_sha256": digest(bad)})
        scope = scope.model_copy(update={"collection_sha256": digest(bad)})
        error = "invalid reviewed source collection"
    else:
        bad = b'{"market":"US",' + public[1:]
        assert json.loads(bad) == json.loads(public)
        public = bad
        receipt = receipt.model_copy(update={"public_collection_sha256": digest(bad)})
        error = "invalid serving collection"
    with pytest.raises(ValueError, match=error):
        bind(source, public, receipt, scope, bindings)
