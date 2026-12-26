"""Strategy identity and private-input boundary; synthetic map only here."""

from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError
from tests.engine.strategy_lab.test_discovery_method import example
from tests.engine.strategy_lab.test_discovery_method import fixed as method_fixed

from baibai_engine.strategy_lab.artifact import (
    StrategyReviews,
    TrialReview,
    artifact_bytes,
    build_strategy_artifact,
    comparison_sha256,
    decode_artifact,
    decode_strategy_view,
    publish_strategy_view,
)
from baibai_engine.strategy_lab.definition import StrategyMap, current_strategy_map
from baibai_engine.strategy_lab.discovery_method import compare_discovery_method

NOW = datetime(2026, 1, 1, tzinfo=UTC)


def review_for(result):
    return TrialReview(
        comparison_sha256=comparison_sha256(result),
        conclusion="Synthetic research conclusion",
        reason="Synthetic source-based reason",
        next_action="Synthetic next check",
    )


def test_map_only_is_not_a_fake_comparison_and_publication_does_not_change_identity():
    artifact = build_strategy_artifact(current_strategy_map(), None, None)
    assert decode_artifact(artifact_bytes(artifact)) == artifact
    assert artifact.experiment is None
    assert artifact.discovery_comparison is None
    assert artifact.discovery_input is None
    assert artifact.reviews == StrategyReviews(policy=None, discovery=None)
    assert artifact.source_receipt is None
    assert artifact.input_seed_sha256 is None
    assert artifact.source_input is None
    view = publish_strategy_view(artifact, now=NOW)
    later = publish_strategy_view(artifact, now=NOW + timedelta(days=1))
    assert view.generation == artifact.generation == later.generation
    assert view.published_at != later.published_at
    assert "source_input" not in view.model_dump()
    assert "source_input" not in view.model_json_schema()["properties"]
    assert "discovery_input" not in view.model_json_schema()["properties"]
    assert view.schema_version == 2
    assert decode_strategy_view(artifact_bytes(view)) == view


def test_changed_map_and_content_digest_are_not_interchangeable():
    current = current_strategy_map()
    changed = StrategyMap(
        revision="synthetic-change", objective="Synthetic objective", stages=current.stages
    )
    before = build_strategy_artifact(current, None, None)
    after = build_strategy_artifact(changed, None, None)
    assert before.generation != after.generation
    with pytest.raises(ValidationError, match="generation differs"):
        decode_artifact(artifact_bytes(before.model_copy(update={"objective": "Changed"})))
    with pytest.raises(ValueError, match="ambiguous JSON object"):
        decode_artifact(b'{"schema_version":1,"schema_version":1}')
    with pytest.raises(ValueError, match="timezone-aware"):
        publish_strategy_view(before, now=NOW.replace(tzinfo=None))


def test_fixed_reduced_source_is_replayable_private_and_result_cannot_be_substituted():
    from datetime import date
    from decimal import Decimal

    from baibai_engine.strategy_lab.comparison import (
        BoundScenario,
        StrategyScope,
        StrategySubject,
        compare_strategy,
    )
    from baibai_engine.strategy_lab.definition import initial_research_proposal
    from baibai_engine.strategy_lab.source import (
        AssessmentRoleBinding,
        ScenarioRoleBinding,
        StrategyInput,
        StrategySourceReceipt,
    )

    scope = StrategyScope(
        market="JP",
        as_of=date(2025, 12, 31),
        quote_date=date(2025, 12, 30),
        horizon_end=date(2026, 12, 31),
        collection_sha256="a" * 64,
        report_count=1,
    )
    receipt = StrategySourceReceipt(
        market="JP",
        published_generation="b" * 64,
        reviewed_collection_sha256="a" * 64,
        public_collection_sha256="c" * 64,
        published_at=NOW,
        serving_last_modified_at=NOW,
        public_report_count=2,
        selected_report_count=1,
    )
    subject = StrategySubject(
        assessment_id="d" * 64,
        market="JP",
        ticker="SYNTH",
        company_name="Synthetic",
        share_class="ordinary",
        quote_price=Decimal("100"),
        as_of=scope.as_of,
        quote_date=scope.quote_date,
        horizon_end=scope.horizon_end,
        reviewed_at=NOW,
        conclusion="supported",
        usual=BoundScenario(index=0, label="Synthetic usual", terminal_value=Decimal("120")),
        recession=BoundScenario(index=1, label="Synthetic weak", terminal_value=Decimal("95")),
    )
    fixed = StrategyInput(
        receipt=receipt,
        scope=scope,
        subjects=(subject,),
        role_bindings=(
            AssessmentRoleBinding(
                assessment_id=subject.assessment_id,
                usual=ScenarioRoleBinding(
                    index=0, scenario_sha256="e" * 64, reason="Synthetic role"
                ),
                recession=ScenarioRoleBinding(
                    index=1, scenario_sha256="f" * 64, reason="Synthetic weak role"
                ),
            ),
        ),
    )
    result = compare_strategy(fixed.subjects, initial_research_proposal(), fixed.scope)
    draft = build_strategy_artifact(current_strategy_map(), result, fixed)
    with pytest.raises(ValidationError, match="requires a review for each comparison"):
        publish_strategy_view(draft, now=NOW)
    artifact = build_strategy_artifact(
        current_strategy_map(),
        result,
        fixed,
        reviews=StrategyReviews(policy=review_for(result), discovery=None),
    )
    assert decode_artifact(artifact_bytes(artifact)).source_input == fixed
    view = publish_strategy_view(artifact, now=NOW)
    assert view.input_seed_sha256 == fixed.seed_sha256
    assert view.source_receipt == receipt
    assert view.experiment == result
    assert view.reviews.policy == review_for(result)
    assert b'"role_bindings"' not in artifact_bytes(view)
    assert b'"reviewed_at"' not in artifact_bytes(view)
    assert b'"source_input"' not in artifact_bytes(view)
    wrong = result.model_copy(
        update={"reference": result.reference.model_copy(update={"supported": 0})}
    )
    with pytest.raises(ValidationError, match="result differs from its fixed-input comparison"):
        build_strategy_artifact(current_strategy_map(), wrong, fixed)
    with pytest.raises(ValidationError, match="publication precedes its fixed source"):
        publish_strategy_view(artifact, now=NOW - timedelta(seconds=1))


def test_method_input_is_verified_and_not_a_second_signed_scenario_experiment():
    fixed = method_fixed(case=example())
    result = compare_discovery_method(fixed)
    draft = build_strategy_artifact(current_strategy_map(), None, None, discovery_input=fixed)
    with pytest.raises(ValidationError, match="requires a review for each comparison"):
        publish_strategy_view(draft, now=fixed.source.after.published_at)
    artifact = build_strategy_artifact(
        current_strategy_map(),
        None,
        None,
        discovery_input=fixed,
        reviews=StrategyReviews(policy=None, discovery=review_for(result)),
    )
    assert artifact.experiment is None
    assert artifact.discovery_comparison == result
    assert decode_artifact(artifact_bytes(artifact)).discovery_input == fixed
    now = fixed.source.after.published_at
    view = publish_strategy_view(artifact, now=now)
    assert view.discovery_comparison == result
    assert view.reviews.discovery == review_for(result)
    assert view.experiment is None
    assert decode_strategy_view(artifact_bytes(view)) == view
    wire = artifact_bytes(view)
    for private in (
        b'"discovery_input"',
        b'"generation_id"',
        b'"selection_id"',
        b'"header_sha256"',
        b'"selection_sha256"',
        b'"financial_payload_sha256"',
        b'"rows"',
    ):
        assert private not in wire
    with pytest.raises(ValidationError, match="precedes its fixed discovery sources"):
        publish_strategy_view(artifact, now=now - timedelta(seconds=1))
    with pytest.raises(ValidationError, match="requires its fixed reduced input"):
        decode_artifact(artifact_bytes(artifact.model_copy(update={"discovery_input": None})))
    changed = fixed.model_copy(
        update={"source": fixed.source.model_copy(update={"common_rows_sha256": "1" * 64})}
    )
    with pytest.raises(
        ValidationError, match="discovery result differs from its fixed-input comparison"
    ):
        decode_artifact(artifact_bytes(artifact.model_copy(update={"discovery_input": changed})))
    with pytest.raises(ValidationError, match="review differs from its exact comparison"):
        build_strategy_artifact(
            current_strategy_map(),
            None,
            None,
            discovery_input=changed,
            reviews=artifact.reviews,
        )
    with pytest.raises(ValidationError, match="review differs from its exact comparison"):
        build_strategy_artifact(current_strategy_map(), None, None, reviews=artifact.reviews)


def test_v2_requires_explicit_nullable_discovery_slot_and_current_schema_version():
    artifact = build_strategy_artifact(current_strategy_map(), None, None)
    wire = publish_strategy_view(artifact, now=NOW).model_dump(mode="json")
    from baibai_engine.primitives.json import encode_json

    for required in ("discovery_comparison", "reviews"):
        missing = {key: value for key, value in wire.items() if key != required}
        with pytest.raises(ValidationError):
            decode_strategy_view(encode_json(missing).encode())
    for wrong in (1, None):
        payload = dict(wire)
        if wrong is None:
            payload.pop("schema_version")
        else:
            payload["schema_version"] = wrong
        with pytest.raises(ValidationError):
            decode_strategy_view(encode_json(payload).encode())
