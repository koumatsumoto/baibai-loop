"""財務の独立した発見を、テクニカルの欠測や不成立で妨げない。"""

from __future__ import annotations

from typing import Literal

type ScreeningLane = Literal[
    "growth_research",
    "input_review",
    "alternative_financial_research",
    "no_current_hypothesis",
    "conditional_event_research",
]


def financial_screening_lane(
    *,
    growth_state: str,
    technical_match: bool,
    financial_path_match: bool,
    financial_input_review: bool = False,
    nonpublic_related: bool = False,
) -> ScreeningLane:
    if nonpublic_related:
        return "conditional_event_research"
    if growth_state == "research_candidate":
        return "growth_research"
    if growth_state == "input_unresolved" and (
        technical_match or financial_path_match or financial_input_review
    ):
        return "input_review"
    if growth_state == "not_selected" and financial_path_match:
        return "alternative_financial_research"
    if growth_state == "not_selected" and financial_input_review:
        return "input_review"
    return "no_current_hypothesis"
