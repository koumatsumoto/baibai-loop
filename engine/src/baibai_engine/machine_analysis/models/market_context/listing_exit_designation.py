"""JPX現在一覧の明示指定。整理指定と特別注意を異なる事実として扱う。"""

from datetime import date, datetime
from typing import Annotated, Literal, TypedDict

from pydantic import ConfigDict, Field, TypeAdapter, ValidationError, with_config


@with_config(ConfigDict(strict=True, extra="forbid"))
class ListingExitDesignation(TypedDict):
    flag: Literal["整理銘柄"]
    observed_on: Annotated[str, Field(min_length=1)]
    observed_at: Annotated[str, Field(min_length=1)]


@with_config(ConfigDict(strict=True, extra="forbid"))
class SpecialCautionDesignation(TypedDict):
    flag: Literal["特別注意銘柄"]
    observed_on: Annotated[str, Field(min_length=1)]
    observed_at: Annotated[str, Field(min_length=1)]


_DESIGNATION = TypeAdapter(ListingExitDesignation)
_SPECIAL_CAUTION = TypeAdapter(SpecialCautionDesignation)


def _valid_observation_clock(
    record: ListingExitDesignation | SpecialCautionDesignation, *, as_of: date, cutoff: datetime
) -> bool:
    try:
        observed = date.fromisoformat(record["observed_on"])
        received = datetime.fromisoformat(record["observed_at"])
    except ValueError:
        return False
    return received.utcoffset() is not None and received <= cutoff and observed <= as_of


def parse_listing_exit_designation(
    value: object, *, as_of: date, cutoff: datetime
) -> ListingExitDesignation | None:
    if value is None:
        return None
    try:
        record = _DESIGNATION.validate_python(value, strict=True)
    except ValidationError:
        return None
    return record if _valid_observation_clock(record, as_of=as_of, cutoff=cutoff) else None


def parse_special_caution_designation(
    value: object, *, as_of: date, cutoff: datetime
) -> SpecialCautionDesignation | None:
    if value is None:
        return None
    try:
        record = _SPECIAL_CAUTION.validate_python(value, strict=True)
    except ValidationError:
        return None
    return record if _valid_observation_clock(record, as_of=as_of, cutoff=cutoff) else None
