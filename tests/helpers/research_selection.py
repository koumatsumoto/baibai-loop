"""合成Research依頼・固定入力。実保有やprovider rawを含めない。"""

from uuid import uuid4

from baibai_engine.investment_judgment.workflow.operation.models import (
    OperationPayload,
    OperationSession,
)
from baibai_engine.investment_judgment.workflow.selection import SelectedTarget


def selected_target(ticker="1234", purpose="new"):
    return SelectedTarget(
        ticker=ticker,
        purpose=purpose,
        rationale="合成例：根拠を比較した",
        research_question="正常利益を確認できるか",
        key_risk="一時利益の誤認",
    )


def historical_operation(value):
    """保存されたOperationのfixture。入力収集や新規startは行わない。"""
    holding = value.request.scope == "review_positions"
    return OperationSession(
        operation_id=f"research-op-{uuid4().hex}",
        session_kind="position-review" if holding else "capital-allocation",
        status="active",
        as_of=value.research_as_of,
        ticker=value.targets[0].ticker if holding and len(value.targets) == 1 else None,
        started_at=value.input_known_at,
        payload=OperationPayload(
            checkpoint="historical saved selection", artifacts=(value.model_dump(mode="json"),)
        ),
    )
