"""非公開化関連の観測根拠。公開買付けの進捗や成立を判定しない。"""

from datetime import date, datetime
from typing import Annotated, Literal, TypedDict

from pydantic import ConfigDict, Field, TypeAdapter, ValidationError, with_config


@with_config(ConfigDict(strict=True, extra="forbid"))
class NonpublicEvent(TypedDict):
    flag: Literal["監理銘柄（確認中）"]
    reason_kind: Literal["nonpublic_related"]
    observed_on: Annotated[str, Field(min_length=1)]
    observed_at: Annotated[str, Field(min_length=1)]
    designated_on: Annotated[str, Field(min_length=1)]
    list_bundle_id: Annotated[str, Field(min_length=1)]
    list_resource_name: Annotated[str, Field(min_length=1)]
    reason_bundle_id: Annotated[str, Field(min_length=1)]
    reason_resource_name: Annotated[str, Field(min_length=1)]


_EVENT = TypeAdapter(NonpublicEvent)


def parse_nonpublic_event(value: object, *, as_of: date, cutoff: datetime) -> NonpublicEvent | None:
    """未解決・不完全・未来の根拠を非公開化の観測に昇格しない。"""
    if value is None:
        return None
    try:
        record = _EVENT.validate_python(value, strict=True)
        observed = date.fromisoformat(record["observed_on"])
        designated = date.fromisoformat(record["designated_on"])
        received = datetime.fromisoformat(record["observed_at"])
    except (ValidationError, ValueError):
        return None
    if received.utcoffset() is None or received > cutoff or not designated <= observed <= as_of:
        return None
    return record
