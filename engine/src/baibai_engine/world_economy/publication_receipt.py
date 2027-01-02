"""A verified readback of one exact world view, independent of its later refresh."""

from __future__ import annotations

from hashlib import sha256
from typing import Literal, Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from baibai_engine.machine_analysis.observations.world_economy.contracts import Digest
from baibai_engine.world_economy.view import WorldView, decode_world_view


class WorldCanonicalCheck(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    sha256: Digest
    etag: str = Field(min_length=1)
    size: int = Field(gt=0)
    checked_at: AwareDatetime
    changed: bool


class WorldViewReceipt(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    format: Literal["world-view-readback-v1"] = "world-view-readback-v1"
    generation: Digest
    view_sha256: Digest
    serving_etag: str = Field(min_length=1)
    verified_at: AwareDatetime
    # A later read does not prove which canonical DB was used when the view was built.
    checked_canonical: WorldCanonicalCheck | None = None

    @model_validator(mode="after")
    def clocks(self) -> Self:
        if (
            self.checked_canonical is not None
            and self.checked_canonical.checked_at > self.verified_at
        ):
            raise ValueError("canonical check follows the world view readback")
        return self

    def bind(self, payload: bytes) -> WorldView:
        view = decode_world_view(payload)
        if (
            self.generation != view.generation
            or sha256(payload).hexdigest() != self.view_sha256
            or self.verified_at < view.published_at
        ):
            raise ValueError("world view differs from its fixed readback receipt")
        return view
