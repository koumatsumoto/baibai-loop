"""Bind a small, fixed Strategy input from authorized reviewed and serving bytes.

No access to a live opportunity head, account, provider, or production writer.
Real inputs and explicit role bindings are prepared privately, never seeded in
the application source tree.
"""

import json
from datetime import UTC
from hashlib import sha256
from pathlib import Path
from typing import Annotated, Literal, Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from baibai_engine.opportunities.model import ReviewedOpportunity, Scenario, Text
from baibai_engine.opportunities.public_view import OpportunityItem, OpportunityView
from baibai_engine.primitives.json import encode_json, unique_json_object

from .comparison import BoundScenario, Count, Digest, Market, StrategyScope, StrategySubject


class _Record(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)


class StrategySourceReceipt(_Record):
    """Evidence of a fixed reviewed collection and its serving readback.

    The publication timestamp is for the collection, not first publication of
    each assessment. Both byte digests are kept because these are distinct
    artifacts produced by the existing opportunity owners.
    """

    schema_version: Literal[1] = 1
    market: Market
    published_generation: Digest
    reviewed_collection_sha256: Digest
    public_collection_sha256: Digest
    published_at: AwareDatetime
    serving_last_modified_at: AwareDatetime
    public_report_count: Annotated[int, Field(gt=0)]
    selected_report_count: Annotated[int, Field(gt=0)]

    @model_validator(mode="after")
    def coherent_counts_and_time(self) -> Self:
        if (
            self.selected_report_count > self.public_report_count
            # R2 LastModified is a whole-second timestamp. The published
            # payload can contain the fractional second of that same write.
            or self.serving_last_modified_at < self.published_at.replace(microsecond=0)
        ):
            raise ValueError("inconsistent strategy source receipt")
        return self


class ScenarioRoleBinding(_Record):
    """An explicit interpretation of one unchanged reviewed scenario."""

    index: Count
    scenario_sha256: Digest
    reason: Text


class AssessmentRoleBinding(_Record):
    assessment_id: Digest
    usual: ScenarioRoleBinding
    recession: ScenarioRoleBinding | None
    recession_unavailable_reason: Text | None = None

    @model_validator(mode="after")
    def coherent_roles(self) -> Self:
        if self.recession and self.usual.index == self.recession.index:
            raise ValueError("distinct roles must bind distinct scenarios")
        if (self.recession is None) != (self.recession_unavailable_reason is not None):
            raise ValueError("unbound recession role requires its reason only")
        return self


class StrategyBindingPlan(_Record):
    """Private receipt and role choices fixed before reducing source bytes."""

    schema_version: Literal[1] = 1
    receipt: StrategySourceReceipt
    scope: StrategyScope
    role_bindings: tuple[AssessmentRoleBinding, ...]


class StrategyInput(_Record):
    """Reduced private input, fixed before the policy comparison."""

    schema_version: Literal[1] = 1
    receipt: StrategySourceReceipt
    scope: StrategyScope
    subjects: tuple[StrategySubject, ...]
    role_bindings: tuple[AssessmentRoleBinding, ...]

    @model_validator(mode="after")
    def fixed_membership(self) -> Self:
        receipt, scope = self.receipt, self.scope
        subjects = self.subjects
        if (
            receipt.market != scope.market
            or receipt.reviewed_collection_sha256 != scope.collection_sha256
            or receipt.selected_report_count != scope.report_count
            or len(subjects) != scope.report_count
            or len(self.role_bindings) != scope.report_count
            or not scope.quote_date <= scope.as_of < scope.horizon_end
        ):
            raise ValueError("strategy input differs from its fixed scope")
        if tuple(subjects) != tuple(sorted(subjects, key=_subject_key)):
            raise ValueError("strategy input subject order is not canonical")
        ids = tuple(subject.assessment_id for subject in subjects)
        if (
            len(set(ids)) != len(ids)
            or len({(s.ticker, s.share_class) for s in subjects}) != len(ids)
            or ids != tuple(binding.assessment_id for binding in self.role_bindings)
        ):
            raise ValueError("strategy input must have one role binding per fixed security")
        for subject, binding in zip(subjects, self.role_bindings, strict=True):
            if (
                (subject.market, subject.as_of, subject.quote_date, subject.horizon_end)
                != (scope.market, scope.as_of, scope.quote_date, scope.horizon_end)
                or subject.reviewed_at > receipt.published_at
                or subject.usual is None
                or subject.usual.index != binding.usual.index
                or (subject.recession is None) != (binding.recession is None)
                or (
                    subject.recession is not None
                    and binding.recession is not None
                    and subject.recession.index != binding.recession.index
                )
                or subject.recession_unavailable_reason != binding.recession_unavailable_reason
            ):
                raise ValueError("strategy input differs from its review-bound source roles")
        return self

    @property
    def seed_sha256(self) -> str:
        return _digest(encode_json(self.model_dump(mode="json")).encode("utf-8"))


def _subject_key(subject: StrategySubject) -> tuple[str, str, str]:
    return subject.ticker, subject.share_class, subject.assessment_id


def _digest(content: bytes) -> str:
    return sha256(content).hexdigest()


def scenario_sha256(scenario: Scenario) -> str:
    """Digest the exact original scenario, including distributions and probability.

    The comparison does not use those fields, but the binding is to the entire
    reviewed original scenario, not to a reconstructed terminal-price number.
    """
    return _digest(encode_json(scenario.model_dump(mode="json")).encode("utf-8"))


def _reviewed_collection(content: bytes, market: Market) -> tuple[ReviewedOpportunity, ...]:
    try:
        obj = json.loads(content, object_pairs_hook=unique_json_object)
        if (
            not isinstance(obj, dict)
            or obj.get("schema_version") != 1
            or obj.get("market") != market
            or not isinstance(rows := obj.get("records"), list)
            or not rows
        ):
            raise ValueError("invalid reviewed source collection")
        reviewed = tuple(ReviewedOpportunity.model_validate(row) for row in rows)
    except ValueError:
        raise ValueError("invalid reviewed source collection") from None
    keys = [(r.assessment.ticker, r.assessment.share_class) for r in reviewed]
    if (
        any(r.assessment.market != market for r in reviewed)
        or keys != sorted(set(keys))
        or len({r.assessment_id for r in reviewed}) != len(reviewed)
    ):
        raise ValueError("reviewed source membership differs")
    return reviewed


def _serving_collection(content: bytes) -> OpportunityView:
    try:
        obj = json.loads(content, object_pairs_hook=unique_json_object)
        if not isinstance(obj, dict):
            raise ValueError("invalid serving collection")
        view = OpportunityView.model_validate(obj)
        # Same generation meaning as the existing publication owner. Use the
        # original wire bytes' fields, not a projection that drops new fields.
        core = {k: v for k, v in obj.items() if k not in {"generation", "published_at"}}
        if _digest(encode_json(core).encode("utf-8")) != view.generation:
            raise ValueError("serving generation does not match its content")
        return view
    except ValueError:
        raise ValueError("invalid serving collection") from None


def _same_reviewed_projection(reviewed: ReviewedOpportunity, item: OpportunityItem) -> bool:
    source = reviewed.assessment.model_dump(mode="json")
    public = item.model_dump(mode="json")
    fields = (
        "market",
        "ticker",
        "share_class",
        "company_name",
        "primary_mic",
        "currency",
        "as_of",
        "quote_date",
        "quote_price",
        "horizon_end",
        "conclusion",
        "current_value_per_share",
    )
    scenario_fields = ("label", "terminal_value", "distributions", "probability")
    return (
        item.assessment_id == reviewed.assessment_id
        and all(source.get(field) == public.get(field) for field in fields)
        and len(reviewed.assessment.scenarios) == len(item.scenarios)
        and all(
            all(a.get(field) == b.get(field) for field in scenario_fields)
            for a, b in zip(source["scenarios"], public["scenarios"], strict=True)
        )
    )


def _bind_scenario(reviewed: ReviewedOpportunity, binding: ScenarioRoleBinding) -> BoundScenario:
    cases = reviewed.assessment.scenarios
    if binding.index >= len(cases):
        raise ValueError("scenario role is outside its reviewed source")
    case = cases[binding.index]
    if scenario_sha256(case) != binding.scenario_sha256:
        raise ValueError("scenario role differs from its exact reviewed source")
    return BoundScenario(index=binding.index, label=case.label, terminal_value=case.terminal_value)


def bind_strategy_input(
    reviewed_source: bytes,
    serving_source: bytes,
    *,
    receipt: StrategySourceReceipt,
    scope: StrategyScope,
    role_bindings: tuple[AssessmentRoleBinding, ...],
) -> StrategyInput:
    """Validate the entire fixed membership and bind one comparable valued slice.

    This has no IO. The caller supplies previously authorized local bytes,
    verified collection metadata, and explicit role hypotheses. It never
    chooses roles by ordering, label regex, or the highest/lowest price.
    """
    if (
        _digest(reviewed_source) != receipt.reviewed_collection_sha256
        or _digest(serving_source) != receipt.public_collection_sha256
        or receipt.reviewed_collection_sha256 != scope.collection_sha256
        or receipt.market != scope.market
    ):
        raise ValueError("strategy source does not match the fixed receipt")
    reviewed = _reviewed_collection(reviewed_source, scope.market)
    serving = _serving_collection(serving_source)
    if (
        serving.status != "ready"
        or serving.market != scope.market
        or serving.generation != receipt.published_generation
        or serving.published_at != receipt.published_at
        or len(serving.items) != receipt.public_report_count
        or any(r.review.reviewed_at.astimezone(UTC) > receipt.published_at for r in reviewed)
    ):
        raise ValueError("strategy serving receipt does not match reviewed source")
    # The existing publisher excludes unvalued reports. Do not quietly select
    # a favourable subset or admit results not present in the verified view.
    valued = tuple(r for r in reviewed if r.assessment.current_value_per_share is not None)
    if len(valued) != len(serving.items) or not all(
        _same_reviewed_projection(r, item) for r, item in zip(valued, serving.items, strict=True)
    ):
        raise ValueError("serving valued membership or quoted amounts differ from reviewed source")
    selected = tuple(
        row
        for row in valued
        if (row.assessment.as_of, row.assessment.quote_date, row.assessment.horizon_end)
        == (scope.as_of, scope.quote_date, scope.horizon_end)
    )
    bindings = {row.assessment_id: row for row in role_bindings}
    if (
        len(bindings) != len(role_bindings)
        or len(selected) != scope.report_count
        or {row.assessment_id for row in selected} != bindings.keys()
    ):
        raise ValueError("strategy role bindings differ from the complete fixed slice")
    subjects = []
    for row in selected:
        assessment = row.assessment
        binding = bindings[row.assessment_id]
        subjects.append(
            StrategySubject(
                assessment_id=row.assessment_id,
                market=assessment.market,
                ticker=assessment.ticker,
                company_name=assessment.company_name,
                share_class=assessment.share_class,
                quote_price=assessment.quote_price,
                as_of=assessment.as_of,
                quote_date=assessment.quote_date,
                horizon_end=assessment.horizon_end,
                reviewed_at=row.review.reviewed_at,
                conclusion=assessment.conclusion,
                usual=_bind_scenario(row, binding.usual),
                recession=_bind_scenario(row, binding.recession) if binding.recession else None,
                recession_unavailable_reason=binding.recession_unavailable_reason,
            )
        )
    ordered = tuple(sorted(subjects, key=_subject_key))
    return StrategyInput(
        receipt=receipt,
        scope=scope,
        subjects=ordered,
        role_bindings=tuple(bindings[subject.assessment_id] for subject in ordered),
    )


def read_strategy_input(path: Path) -> StrategyInput:
    """Read a previously verified, explicitly supplied private reduced input."""
    try:
        body = json.loads(path.read_bytes(), object_pairs_hook=unique_json_object)
        return StrategyInput.model_validate(body)
    except ValueError:
        raise ValueError("invalid fixed strategy input") from None


def read_strategy_binding_plan(path: Path) -> StrategyBindingPlan:
    """Read the explicit private plan for an offline source binding."""
    try:
        body = json.loads(path.read_bytes(), object_pairs_hook=unique_json_object)
        return StrategyBindingPlan.model_validate(body)
    except ValueError:
        raise ValueError("invalid fixed strategy binding plan") from None
