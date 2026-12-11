"""保存済みのResearchSelectionが持つ深掘り件数の制約。"""

from typing import Literal

from pydantic import BaseModel, ConfigDict, PositiveInt


class ResearchCapacity(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    policy_id: Literal["research-capacity-v1"] = "research-capacity-v1"
    max_deep_research_targets: PositiveInt = 3


CURRENT_RESEARCH_CAPACITY = ResearchCapacity()


def validate_capacity(target_count: int, capacity: ResearchCapacity) -> None:
    if not 0 <= target_count <= capacity.max_deep_research_targets:
        raise ValueError("selected targets exceed the saved research capacity")
