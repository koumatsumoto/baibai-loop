"""JPXの整理指定。廃止日や受取条件・決済をこの一覧から推定しない。"""

from datetime import date, datetime
from typing import Annotated, Literal, TypedDict

from pydantic import ConfigDict, Field, TypeAdapter, ValidationError, with_config


@with_config(ConfigDict(strict=True, extra="forbid"))
class ListingExitDesignation(TypedDict):
    flag: Literal["整理銘柄"]
    observed_on: Annotated[str, Field(min_length=1)]
    observed_at: Annotated[str, Field(min_length=1)]


_DESIGNATION = TypeAdapter(ListingExitDesignation)


def parse_listing_exit_designation(
    value: object, *, as_of: date, cutoff: datetime
) -> ListingExitDesignation | None:
    if value is None:
        return None
    try:
        record = _DESIGNATION.validate_python(value, strict=True)
        observed = date.fromisoformat(record["observed_on"])
        received = datetime.fromisoformat(record["observed_at"])
    except (ValidationError, ValueError):
        return None
    if received.utcoffset() is None or received > cutoff or observed > as_of:
        return None
    return record
