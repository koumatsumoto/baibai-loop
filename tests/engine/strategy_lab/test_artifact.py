"""Strategy identity and private-input boundary; synthetic map only here."""

from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError

from baibai_engine.strategy_lab.artifact import (
    artifact_bytes,
    build_strategy_artifact,
    decode_artifact,
    decode_strategy_view,
    publish_strategy_view,
)
from baibai_engine.strategy_lab.definition import StrategyMap, current_strategy_map

NOW = datetime(2026, 1, 1, tzinfo=UTC)


def test_map_only_is_not_a_fake_comparison_and_publication_does_not_change_identity():
    artifact = build_strategy_artifact(current_strategy_map(), None, None)
    assert decode_artifact(artifact_bytes(artifact)) == artifact
    assert artifact.experiment is None
    assert artifact.source_receipt is None
    assert artifact.input_seed_sha256 is None
    assert artifact.source_input is None
    view = publish_strategy_view(artifact, now=NOW)
    later = publish_strategy_view(artifact, now=NOW + timedelta(days=1))
    assert view.generation == artifact.generation == later.generation
    assert view.published_at != later.published_at
    assert "source_input" not in view.model_dump()
    assert "source_input" not in view.model_json_schema()["properties"]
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
    artifact = build_strategy_artifact(current_strategy_map(), result, fixed)
    assert decode_artifact(artifact_bytes(artifact)).source_input == fixed
    view = publish_strategy_view(artifact, now=NOW)
    assert view.input_seed_sha256 == fixed.seed_sha256
    assert view.source_receipt == receipt
    assert view.experiment == result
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
