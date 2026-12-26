"""JSON observation of signed terms for an intended listed successor, not an outcome."""

from datetime import date, datetime
from typing import Annotated, Literal, TypedDict

from pydantic import ConfigDict, Field, TypeAdapter, ValidationError, with_config

from baibai_engine.machine_analysis.observations.disclosures.listed_successor import (
    old_issuer_aliases,
)
from baibai_engine.machine_analysis.observations.financials.pdf_statements import (
    disclosure_identity,
)
from baibai_engine.primitives.time import JST

_WIRE = ConfigDict(strict=True, extra="forbid")
type StockCode = Annotated[str, Field(pattern=r"^[0-9A-Z]{4}$")]
type PositiveRatio = Annotated[
    str, Field(pattern=r"^(?:[1-9][0-9]*(?:\.[0-9]*[1-9])?|0\.[0-9]*[1-9])$")
]
type NonemptyText = Annotated[str, Field(min_length=1)]
type PlanCondition = Literal["shareholder_approval", "regulatory_approval"]


@with_config(_WIRE)
class ListedSuccessorParticipant(TypedDict):
    ticker: StockCode
    legal_name: NonemptyText
    successor_shares_per_old_ordinary_share: PositiveRatio


@with_config(_WIRE)
class ListedSuccessorPlan(TypedDict):
    source_ticker: StockCode
    participants: Annotated[list[ListedSuccessorParticipant], Field(min_length=2, max_length=2)]
    source_url: NonemptyText
    source_sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    disclosure_number: Annotated[str, Field(pattern=r"^[0-9]{14}$")]
    received_at: str
    published_on: str
    initial_agreement_on: str
    successor_legal_name: NonemptyText
    planned_effective_date: str
    planned_last_trading_date: str
    planned_delisting_date: str
    planned_listing_date: str
    listing_market: Literal["プライム", "スタンダード", "グロース"]
    conditions: Annotated[list[PlanCondition], Field(min_length=2, max_length=2)]


_PLAN = TypeAdapter(ListedSuccessorPlan)


def parse_listed_successor_plan(
    value: object, *, ticker: str, as_of: date, cutoff: datetime
) -> ListedSuccessorPlan | None:
    """Use the retained plan for a participant at the cutoff; do not infer effectiveness."""
    if value is None:
        return None
    try:
        record = _PLAN.validate_python(value, strict=True)
        published = date.fromisoformat(record["published_on"])
        initial = date.fromisoformat(record["initial_agreement_on"])
        last = date.fromisoformat(record["planned_last_trading_date"])
        delisting = date.fromisoformat(record["planned_delisting_date"])
        effective = date.fromisoformat(record["planned_effective_date"])
        listing = date.fromisoformat(record["planned_listing_date"])
        received = datetime.fromisoformat(record["received_at"])
        source = disclosure_identity(record["source_url"])
    except (ValidationError, ValueError):
        return None
    participants = {item["ticker"] for item in record["participants"]}
    names = [item["legal_name"] for item in record["participants"]]
    if (
        received.utcoffset() is None
        or received > cutoff
        or published > min(as_of, received.astimezone(JST).date())
        or not initial < published < last < delisting <= effective <= listing
        or len(participants) != len(record["participants"])
        or old_issuer_aliases(names) is None
        or record["successor_legal_name"] in names
        or not {ticker, record["source_ticker"]} <= participants
        or source != (record["source_ticker"], record["disclosure_number"])
        or set(record["conditions"]) != {"shareholder_approval", "regulatory_approval"}
    ):
        return None
    return record
