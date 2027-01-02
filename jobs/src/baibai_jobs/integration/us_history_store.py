"""Store one terminal, scope-bound Alpaca SIP history batch in private R2."""

from __future__ import annotations

import re
from base64 import b64decode, b64encode
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime
from hashlib import sha256
from pathlib import Path
from typing import Annotated, Literal
from weakref import ReferenceType, ref
from zoneinfo import ZoneInfo

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from baibai_engine.data_collection.providers.alpaca import (
    MAX_PAGES,
    BarsCapture,
    BarsResponse,
    capture_daily_bars,
)
from baibai_engine.data_collection.providers.alpaca_http import BARS_BODY_MAX_BYTES
from baibai_engine.data_collection.providers.alpaca_sip_native import Digest
from baibai_engine.machine_analysis.observations.prices.alpaca_normalization import (
    AlpacaDailyObservation,
)
from baibai_engine.machine_analysis.observations.prices.us_sip_coverage import (
    AlpacaSIPDailyBatch,
    inspect_alpaca_sip_daily_batch,
)
from baibai_engine.primitives.json import canonical_json
from baibai_engine.storage.objects.json import SavedObject, put_private, read_private
from baibai_engine.storage.objects.r2 import (
    Boto3R2Store,
    CheckedObjectMetadataReader,
    LakeCASConflict,
    LakePublishError,
    ObjectStore,
    R2Error,
    R2OperationStopped,
)
from baibai_jobs.integration.us_history_scope import (
    history_period_prefix,
    is_completed_history_date,
)

_NY = ZoneInfo("America/New_York")
# 16 whole 128 KiB bodies grow to ~2.8 MB in Base64, before the bounded receipts.
_MAX_SHARD_BYTES = 3_000_000
type _EncodedBody = Annotated[str, Field(max_length=4 * ((BARS_BODY_MAX_BYTES + 2) // 3))]
# Only successful pages can reach a shard. Preserve exact bytes, URL and real receipt clock.
type _Page = tuple[str, AwareDatetime, Digest, _EncodedBody]


class HistoryStorageTrace:
    """Keep the actual failed request, not merely the last request a reconciliation attempted."""

    def __init__(self) -> None:
        self._failure: tuple[ReferenceType[BaseException], str] | None = None

    def call[**P, T](
        self, stage: str, operation: Callable[P, T], /, *args: P.args, **kwargs: P.kwargs
    ) -> T:
        try:
            return operation(*args, **kwargs)
        except (LakePublishError, R2OperationStopped) as error:
            self._failure = ref(error), stage
            raise

    def stage_for(self, error: BaseException) -> str | None:
        if self._failure is not None and self._failure[0]() is error:
            return self._failure[1]
        return None


class _Wire(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    format: Literal["alpaca-sip-history-shard-v1"]
    plan_sha256: Digest
    request_id: str
    pages: Annotated[tuple[_Page, ...], Field(min_length=1, max_length=MAX_PAGES)]


@dataclass(frozen=True, slots=True)
class SavedUSHistoryShard:
    """Terminal coverage of a query, not proof of historical listing identity."""

    sha256: str
    etag: str
    size: int
    pages: int
    expected: int
    priced: int
    zero_volume: int
    observations: tuple[AlpacaDailyObservation, ...]

    @property
    def missing(self) -> int:
        return self.expected - self.priced - self.zero_volume


def history_shard_key(year: int, index: int, *, through: date | None = None) -> str:
    if type(index) is not int or not 0 <= index <= 9999:
        raise ValueError("invalid SIP history shard index")
    return f"{history_period_prefix(year, through=through)}chunks/{index:04d}.json"


def _require_binding(
    key: str,
    batch: AlpacaSIPDailyBatch,
    plan_sha256: str,
    *,
    through: date | None,
    end_close_at: datetime | None,
) -> None:
    query = batch.query
    prefix = history_period_prefix(query.start.year, through=through) + "chunks/"
    qualified_close = (
        end_close_at is None
        if through is None
        else (
            query.end <= through
            and end_close_at is not None
            and end_close_at.utcoffset() is not None
            and end_close_at.astimezone(_NY).date() == query.end
        )
    )
    if (
        query.start.year != query.end.year
        or query.page_limit != 400
        or re.fullmatch(r"[0-9a-f]{64}", plan_sha256) is None
        or not key.startswith(prefix)
        or re.fullmatch(r"[0-9]{4}\.json", key[len(prefix) :]) is None
        or not qualified_close
    ):
        raise ValueError("SIP history shard does not match its exact year or plan")


def _observations(
    batch: AlpacaSIPDailyBatch, capture: BarsCapture, *, end_close_at: datetime | None
) -> tuple[AlpacaDailyObservation, ...]:
    if not capture.complete or capture.query != batch.query:
        raise ValueError("SIP history page chain does not prove coverage")
    last_day = batch.query.end if end_close_at is not None else date(batch.query.end.year, 12, 31)
    if any(
        not is_completed_history_date(last_day, at=page.response.received_at)
        or not 0 < len(page.response.body) <= BARS_BODY_MAX_BYTES
        for page in capture.pages
    ):
        raise ValueError("SIP history page has an invalid receipt clock or size")
    coverage = inspect_alpaca_sip_daily_batch(batch, capture)
    if coverage.failure is not None:
        raise ValueError("SIP history page chain does not prove coverage")
    rows = (*coverage.observations, *coverage.zero_volume)
    if any(len(row.sources) != 1 for row in rows):
        raise ValueError("SIP history repeats a symbol/session observation")
    return rows


def _decode(
    saved: SavedObject,
    *,
    batch: AlpacaSIPDailyBatch,
    plan_sha256: str,
    end_close_at: datetime | None,
    cutoff: datetime | None = None,
) -> SavedUSHistoryShard:
    wire = _Wire.model_validate_json(saved.payload)
    if wire.plan_sha256 != plan_sha256:
        raise ValueError("SIP history shard was acquired from another plan")
    pages = iter(wire.pages)

    def from_saved(expected_url: str) -> BarsResponse:
        page = next(pages, None)
        if page is None or page[0] != expected_url:
            raise ValueError("SIP history page does not match its fixed request")
        _, received_at, digest, encoded = page
        body = b64decode(encoded, validate=True)
        if not 0 < len(body) <= BARS_BODY_MAX_BYTES or sha256(body).hexdigest() != digest:
            raise ValueError("SIP history page has an invalid receipt digest or size")
        return BarsResponse(200, received_at, body)

    capture = capture_daily_bars(batch.query, request_id=wire.request_id, transport=from_saved)
    if next(pages, None) is not None:
        raise ValueError("SIP history shard contains pages after its terminal page")
    if cutoff is not None and (
        cutoff.utcoffset() is None
        or any(page.response.received_at > cutoff for page in capture.pages)
    ):
        raise ValueError("SIP history shard receipt follows the research cutoff")
    rows = _observations(batch, capture, end_close_at=end_close_at)
    return _shard_summary(saved, capture, batch, rows)


def _shard_summary(
    saved: SavedObject,
    capture: BarsCapture,
    batch: AlpacaSIPDailyBatch,
    rows: tuple[AlpacaDailyObservation, ...],
) -> SavedUSHistoryShard:
    zero_volume = sum(row.volume == 0 for row in rows)
    return SavedUSHistoryShard(
        sha256=sha256(saved.payload).hexdigest(),
        etag=saved.etag,
        size=len(saved.payload),
        pages=len(capture.pages),
        expected=len(batch.query.symbols) * len(batch.session_dates),
        priced=len(rows) - zero_volume,
        zero_volume=zero_volume,
        observations=rows,
    )


def read_history_shard(
    store: ObjectStore,
    key: str,
    *,
    batch: AlpacaSIPDailyBatch,
    plan_sha256: str,
    through: date | None = None,
    end_close_at: datetime | None = None,
) -> SavedUSHistoryShard | None:
    """Replay exact saved pages; only a definite 404 is absent on the R2 adapter."""
    _require_binding(key, batch, plan_sha256, through=through, end_close_at=end_close_at)
    saved = _read_shard_object(store, key)
    return (
        None
        if saved is None
        else _decode(saved, batch=batch, plan_sha256=plan_sha256, end_close_at=end_close_at)
    )


def read_fixed_history_shard(
    path: Path,
    key: str,
    *,
    batch: AlpacaSIPDailyBatch,
    plan_sha256: str,
    expected_sha256: str,
    expected_size: int,
    recorded_etag: str,
    cutoff: datetime,
    through: date | None = None,
    end_close_at: datetime | None = None,
) -> SavedUSHistoryShard:
    """Replay a local immutable shard using its sealed size, digest and recorded ETag."""
    _require_binding(key, batch, plan_sha256, through=through, end_close_at=end_close_at)
    if not 0 < expected_size <= _MAX_SHARD_BYTES or not recorded_etag:
        raise ValueError("invalid sealed SIP history shard reference")
    with path.open("rb") as stream:
        payload = stream.read(expected_size + 1)
    if len(payload) != expected_size or sha256(payload).hexdigest() != expected_sha256:
        raise ValueError("local SIP history shard does not match the sealed original")
    return _decode(
        SavedObject(payload, recorded_etag),
        batch=batch,
        plan_sha256=plan_sha256,
        end_close_at=end_close_at,
        cutoff=cutoff,
    )


def _read_shard_object(store: ObjectStore, key: str) -> SavedObject | None:
    if isinstance(store, Boto3R2Store):
        found = store.get_checked_object(key, max_bytes=_MAX_SHARD_BYTES, single_attempt=True)
    elif isinstance(store, CheckedObjectMetadataReader):
        found = store.get_checked_object(key, max_bytes=_MAX_SHARD_BYTES)
    else:
        return read_private(store, key, max_bytes=_MAX_SHARD_BYTES)
    if found is None:
        return None
    payload, metadata = found
    if not metadata.etag:
        raise LakePublishError("SIP history shard lacks its verified object tag")
    return SavedObject(payload, metadata.etag)


def save_history_shard(
    store: ObjectStore,
    key: str,
    *,
    batch: AlpacaSIPDailyBatch,
    plan_sha256: str,
    capture: BarsCapture,
    through: date | None = None,
    end_close_at: datetime | None = None,
    trace: HistoryStorageTrace | None = None,
) -> tuple[Literal["saved", "already_saved"], SavedUSHistoryShard]:
    """Create once; verify the result without replacing or re-fetching its provider pages."""
    _require_binding(key, batch, plan_sha256, through=through, end_close_at=end_close_at)
    rows = _observations(batch, capture, end_close_at=end_close_at)
    payload = canonical_json(
        {
            "format": "alpaca-sip-history-shard-v1",
            "plan_sha256": plan_sha256,
            "request_id": capture.request_id,
            "pages": [
                (
                    page.request_url,
                    page.response.received_at.isoformat(),
                    page.body_sha256,
                    b64encode(page.response.body).decode("ascii"),
                )
                for page in capture.pages
            ],
        }
    ).encode()
    digest = sha256(payload).hexdigest()

    storage = trace if trace is not None else HistoryStorageTrace()

    def readback() -> SavedUSHistoryShard | None:
        saved = _read_shard_object(store, key)
        if saved is None:
            return None
        if saved.payload == payload:
            return _shard_summary(saved, capture, batch, rows)
        # A competing writer may have a different, valid capture for this same plan.
        return _decode(saved, batch=batch, plan_sha256=plan_sha256, end_close_at=end_close_at)

    try:
        storage.call(
            "shard_create",
            put_private,
            store,
            key,
            payload,
            previous_etag=None,
            max_bytes=_MAX_SHARD_BYTES,
            single_attempt=True,
        )
    except LakeCASConflict:
        winner = storage.call("shard_reconcile", readback)
        if winner is None:
            raise
        return "already_saved", winner
    except LakePublishError as error:
        if isinstance(error, R2Error) and error.http_status in {401, 403, 429}:
            raise
        # A lost response does not entitle us to retry against this or another object.
        checked = storage.call("shard_reconcile", readback)
        if checked is None or checked.sha256 != digest:
            raise
    else:
        checked = storage.call("shard_readback", readback)
        if checked is None or checked.sha256 != digest:
            raise LakePublishError("SIP history shard readback does not match its write")
    return "saved", checked
