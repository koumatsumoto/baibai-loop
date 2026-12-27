"""モデル生成の共通外枠。各モデルの意味と候補政策をここへ集約しない。"""

from __future__ import annotations

import hashlib
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from datetime import date
from typing import Annotated, Literal, Self

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    field_validator,
    model_validator,
)

from baibai_engine.primitives.json import canonical_json

type GenerationMarket = Literal["JP", "US"]
type Identifier = Annotated[str, Field(min_length=1)]
type Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class InputSnapshot(BaseModel):
    """使用した入力の同一性。これだけで過去の受領時点への巻戻しを保証しない。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal["lake_release", "sqlite_snapshot", "native_l1", "current_listing_master"]
    reference: Identifier
    sha256: Digest
    # Native inputs retain their fixed selection descriptor. A current listing
    # descriptor describes the pinned input only; it promises no historical copy.
    descriptor: dict[str, JsonValue] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def fixed_descriptor(self) -> Self:
        if self.kind in ("native_l1", "current_listing_master"):
            if (
                self.descriptor is None
                or hashlib.sha256(canonical_json(self.descriptor).encode()).hexdigest()
                != self.sha256
            ):
                label = "native L1" if self.kind == "native_l1" else "current listing master"
                raise ValueError(f"{label} input requires its digest-matching fixed descriptor")
        elif self.descriptor is not None:
            raise ValueError("snapshot and release identities do not carry a descriptor")
        return self


class GeneratedModel(BaseModel):
    """payloadはownerの結果形式を保持し、異なるモデルの値を平坦化しない。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    model_id: Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]*$")]
    subject: Identifier
    calculation_revision: Identifier
    payload: dict[str, JsonValue]


class GenerationSubject(BaseModel):
    """一世代で扱う対象と予定モデル。候補政策・重み・実行DAGは含めない。"""

    model_config = ConfigDict(extra="forbid", frozen=True)
    scope: Literal["stock", "sector", "market"]
    model_ids: tuple[Identifier, ...]
    related_subjects: tuple[Identifier, ...] = ()
    # A recorded relation is not whole-company exposure or survey membership.
    # Older inputs keep their missing explanation; do not use today's defaults.
    related_subject_basis: dict[Identifier, str] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def unique_members(self) -> Self:
        if len(set(self.model_ids)) != len(self.model_ids):
            raise ValueError("planned model IDs must be unique")
        if len(set(self.related_subjects)) != len(self.related_subjects):
            raise ValueError("related subjects must be unique")
        if self.related_subject_basis is not None and set(self.related_subject_basis) - set(
            self.related_subjects
        ):
            raise ValueError("relation basis must refer to a related subject")
        return self


class StoragePredecessor(BaseModel):
    """Original fixed publication carried without economic recalculation."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    market_release_id: Identifier
    market_manifest_sha256: Digest
    runs_member_key: Identifier
    runs_member_size: Annotated[int, Field(gt=0)]
    runs_sha256: Digest
    generation_id: Identifier
    selection_id: Identifier
    selection_payload_sha256: Digest
    published_at: AwareDatetime

    @model_validator(mode="after")
    def publication_identity(self) -> Self:
        if self.generation_id != f"models-{self.market_release_id}" or not (
            self.selection_id.startswith(f"selection-{self.generation_id}-")
        ):
            raise ValueError("storage predecessor does not identify its former fixed publication")
        return self


class GenerationMetadata(BaseModel):
    """計算対象日・実行時刻と固定入力。モデルを読み込まない一覧にも使う。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal[2]
    generation_id: Identifier
    # A US generation is explicit. Existing JP headers keep their original bytes.
    market: GenerationMarket = Field(default="JP", exclude_if=lambda market: market == "JP")
    as_of: date
    evaluation_time: AwareDatetime
    inputs: dict[Identifier, InputSnapshot] = Field(min_length=1)
    # A recorded Machine generation can prove its producer recipe separately
    # from the full Git provenance in its bound Lake release. Older generations
    # do not prove recipe equivalence and must be regenerated before retaining.
    producer_recipe_sha256: Digest | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    storage_predecessor: StoragePredecessor | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    # The fixed plan is part of the identity; never infer one from stored models.
    subject_plan: dict[Identifier, GenerationSubject]

    @model_validator(mode="after")
    def storage_carry_identity(self) -> Self:
        if (previous := self.storage_predecessor) is not None:
            market = self.inputs.get("market")
            if (
                self.market != "JP"
                or market is None
                or market.kind != "lake_release"
                or self.generation_id != f"models-{market.reference}"
                or market.reference == previous.market_release_id
                or self.evaluation_time > previous.published_at
            ):
                raise ValueError(
                    "storage carry requires a new fixed JP envelope of an old evaluation"
                )
        return self

    def require_stock_target(self, subject: str) -> None:
        definition = self.subject_plan.get(subject)
        if definition is not None and definition.scope != "stock":
            raise ValueError("research target names a shared context instead of a stock")


def validate_full_plan(metadata: GenerationMetadata) -> None:
    plan = metadata.subject_plan
    for subject, definition in plan.items():
        for related in definition.related_subjects:
            if related not in plan or plan[related].scope == "stock" or related == subject:
                raise ValueError("related subject must name another planned shared context")


def research_subjects(metadata: GenerationMetadata, targets: Sequence[str]) -> tuple[str, ...]:
    """対象株とその共有文脈を解決する。別企業を候補へ増やさない。"""
    plan = metadata.subject_plan
    selected = set(targets)
    for target in selected:
        metadata.require_stock_target(target)
    selected.update(subject for subject, definition in plan.items() if definition.scope == "market")
    pending = list(selected)
    while pending:
        subject = pending.pop()
        if subject not in plan:
            continue  # Preserve explicit/held stocks without inventing a model plan.
        for related in plan[subject].related_subjects:
            if related not in plan or plan[related].scope == "stock":
                raise ValueError("fixed model input is missing its shared subject context")
            if related not in selected:
                selected.add(related)
                pending.append(related)
    return tuple(sorted(selected))


def validate_model_scope(metadata: GenerationMetadata, model: GeneratedModel) -> None:
    definition = metadata.subject_plan.get(model.subject)
    if definition is None or model.model_id not in definition.model_ids:
        raise ValueError("generated model is outside the generation subject plan")


class _ModelCollection(GenerationMetadata):
    """固定入力に属する結果。完全生成と対象別sliceを区別する。"""

    models: tuple[GeneratedModel, ...]

    @field_validator("models")
    @classmethod
    def canonical_model_order(
        cls, models: tuple[GeneratedModel, ...]
    ) -> tuple[GeneratedModel, ...]:
        return tuple(sorted(models, key=lambda model: (model.model_id, model.subject)))

    @model_validator(mode="after")
    def unique_model_subjects(self) -> Self:
        identities = {(model.model_id, model.subject) for model in self.models}
        if len(identities) != len(self.models):
            raise ValueError("a generation must have one result per model and subject")
        for model in self.models:
            validate_model_scope(self, model)
        return self

    def result(self, model_id: str, subject: str) -> GeneratedModel | None:
        """明示されたモデルだけ参照する。未生成を0点や他モデルで代用しない。"""
        return next(
            (item for item in self.models if (item.model_id, item.subject) == (model_id, subject)),
            None,
        )


class ModelGeneration(_ModelCollection):
    """同じ入力集合からの完全な生成結果。モデル追加は候補政策を変更しない。"""


class ModelInputSlice(_ModelCollection):
    """L3等の対象別入力。取得範囲外を未生成と取り違えて再選定に使わない。"""

    subjects: tuple[Identifier, ...]

    @model_validator(mode="after")
    def bounded_subjects(self) -> Self:
        declared = set(self.subjects)
        if len(declared) != len(self.subjects):
            raise ValueError("input slice subjects must be unique")
        if not declared.issuperset(self.subject_plan):
            raise ValueError("subject plan is outside the input slice scope")
        if any(model.subject not in declared for model in self.models):
            raise ValueError("model is outside the input slice subjects")
        return self


@dataclass(frozen=True, slots=True)
class ModelGenerationStream:
    """One-shot models iterator; keep its fixed generation input in scope until consumed."""

    metadata: GenerationMetadata
    subjects: tuple[str, ...]
    models: Iterator[GeneratedModel]
