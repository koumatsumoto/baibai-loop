"""固定した一覧と原本の組を共有し、受領時計とscopeをそのまま保持する。"""

from __future__ import annotations

import base64
import hashlib
import tempfile
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Final, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, field_validator

from baibai_engine.data_collection.providers.edinet.archive_native import FixedEdinetArchives
from baibai_engine.data_collection.providers.edinet.list_native import FixedEdinetLists
from baibai_engine.machine_analysis.generation.contracts import Digest, InputSnapshot
from baibai_engine.machine_analysis.observations.financials.capital_action_pdf import (
    EdinetCompletedOrdinaryIssueAction,
)
from baibai_engine.machine_analysis.observations.financials.edinet_models import (
    EdinetCompletedPostPeriodIssue,
    EdinetMetricRecord,
)
from baibai_engine.primitives.json import canonical_json
from baibai_engine.storage.objects.r2 import LakePublishError, ObjectMetadataReader, ObjectStore

INPUT_FORMAT: Final = "edinet-input-v1"
INPUT_PREFIX = "fixed-inputs/edinet/v1/"


class _Descriptor(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    format: Literal["edinet-input-v1"] = INPUT_FORMAT
    selection_sha256: Digest


class _Selection(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    format: Literal["edinet-selection-v1"] = "edinet-selection-v1"
    list_sha256: Digest
    archive_sha256: Digest
    selected_at: AwareDatetime

    @field_validator("selected_at")
    @classmethod
    def utc_clock(cls, value: datetime) -> datetime:
        if value.utcoffset() != timedelta(0):
            raise ValueError("EDINET selection clock must be UTC")
        return value


@dataclass(frozen=True, slots=True)
class EdinetModelInput:
    identity: InputSnapshot
    lists: FixedEdinetLists
    archives: FixedEdinetArchives
    selected_at: datetime


def bind_completed_edinet_issue(
    record: EdinetMetricRecord | None, archives: FixedEdinetArchives | None, cutoff: datetime
) -> EdinetCompletedOrdinaryIssueAction | None:
    """Use the same fixed source receipt, not the extraction or publication clock."""
    if cutoff.utcoffset() is None:
        raise ValueError("EDINET completed issue cutoff requires a timezone")
    if record is None or archives is None:
        return None
    issue = record.reported_ordinary_share_basis
    if not isinstance(issue, EdinetCompletedPostPeriodIssue):
        return None
    if (
        not record.source_doc_id
        or not record.source_submit_datetime
        or issue.archive_received_at_utc > cutoff
    ):
        return None
    receipt = archives.metadata(record.source_doc_id, 5)
    if receipt is None:
        return None
    if (
        receipt.sha256 != issue.archive_sha256
        or receipt.received_at_utc != issue.archive_received_at_utc
    ):
        raise ValueError("EDINET completed issue differs from its fixed type=5 source")
    return EdinetCompletedOrdinaryIssueAction(
        ticker=record.ticker,
        source_doc_id=record.source_doc_id,
        source_submit_datetime=record.source_submit_datetime,
        issue=issue,
    )


def _key(kind: str, digest: str) -> str:
    return INPUT_PREFIX + kind + "/" + digest + ".json"


def _read_if_present(store: ObjectStore, key: str, digest: str) -> bytes | None:
    # 固定データは、同じ GET の本文とメタデータを照合すればよい。
    if isinstance(store, ObjectMetadataReader):
        response = store.get_bytes_with_metadata(key)
        if response is None:
            return None
        payload, metadata = response
    else:
        before = store.head(key)
        if before is None:
            return None
        metadata = before
        payload = store.get_bytes(key)
    if (
        metadata.metadata.get("sha256") != digest
        or len(payload) != metadata.size
        or hashlib.sha256(payload).hexdigest() != digest
    ):
        raise LakePublishError("fixed EDINET input failed integrity")
    return payload


def _read(store: ObjectStore, kind: str, digest: str) -> bytes:
    payload = _read_if_present(store, _key(kind, digest), digest)
    if payload is None:
        raise LakePublishError("fixed EDINET input is unavailable")
    return payload


def _retain(store: ObjectStore, kind: str, value: dict[str, Any]) -> str:
    payload = canonical_json(value).encode()
    digest = hashlib.sha256(payload).hexdigest()
    key = _key(kind, digest)
    retained = _read_if_present(store, key, digest)
    if retained is None:
        with tempfile.TemporaryDirectory(prefix=".edinet-input-") as temporary:
            path = Path(temporary) / "input.json"
            path.write_bytes(payload)
            try:
                store.put_file(
                    key,
                    path,
                    sha256=digest,
                    content_md5=base64.b64encode(
                        hashlib.md5(payload, usedforsecurity=False).digest()
                    ).decode(),
                    content_type="application/json",
                    if_none_match=True,
                )
            except LakePublishError:
                # A lost acknowledgement only succeeds when these exact bytes survived.
                retained = _read_if_present(store, key, digest)
                if retained is None:
                    raise
            else:
                retained = _read(store, kind, digest)
    if retained != payload:
        raise LakePublishError("fixed EDINET input conflicts with retained bytes")
    return digest


def _validate_receipt_clocks(
    lists: FixedEdinetLists, archives: FixedEdinetArchives, selected_at: datetime
) -> None:
    for receipt in lists.value()["receipts"]:
        if datetime.fromisoformat(receipt["received_at_utc"]) > selected_at:
            raise ValueError("EDINET list receipt is later than its selection")
    for doc_id, source_type in archives.archive_keys:
        metadata = archives.metadata(doc_id, source_type)
        assert metadata is not None
        if metadata.stored_on > selected_at.date() or (
            metadata.received_at_utc is not None and metadata.received_at_utc > selected_at
        ):
            raise ValueError("EDINET archive receipt is later than its selection")


def retain_edinet_input(
    store: ObjectStore,
    lists: FixedEdinetLists,
    archives: FixedEdinetArchives,
    *,
    selected_at: datetime,
) -> InputSnapshot:
    """Retain metadata only; the two owners need not have matching receipt clocks."""
    if selected_at.utcoffset() is None:
        raise ValueError("EDINET selection clock requires a timezone")
    selected_at = selected_at.astimezone(UTC)
    _validate_receipt_clocks(lists, archives, selected_at)
    selection = _Selection(
        list_sha256=_retain(store, "lists", lists.value()),
        archive_sha256=_retain(store, "archives", archives.value()),
        selected_at=selected_at,
    )
    descriptor = _Descriptor(
        selection_sha256=_retain(store, "selections", selection.model_dump(mode="json"))
    ).model_dump(mode="json")
    digest = hashlib.sha256(canonical_json(descriptor).encode()).hexdigest()
    return InputSnapshot(
        kind="native_l1", reference="edinet-" + digest, sha256=digest, descriptor=descriptor
    )


def _read_selection(store: ObjectStore, saved: InputSnapshot) -> _Selection:
    saved = InputSnapshot.model_validate(vars(saved))
    if saved.kind != "native_l1" or saved.reference != "edinet-" + saved.sha256:
        raise ValueError("a digest-verified native EDINET input is required")
    descriptor = _Descriptor.model_validate(saved.descriptor)
    return _Selection.model_validate_json(_read(store, "selections", descriptor.selection_sha256))


def same_edinet_membership(
    store: ObjectStore, previous: InputSnapshot, current: EdinetModelInput
) -> bool:
    """Selection clocks differ on every freeze; the two native heads determine membership."""
    selection = _read_selection(store, previous)
    return (
        selection.list_sha256 == current.lists.identity
        and selection.archive_sha256 == current.archives.identity
    )


def read_edinet_input(store: ObjectStore, saved: InputSnapshot) -> EdinetModelInput:
    """現行head・L2・提供元の再取得に頼らず、保持済みobjectから組と時計を復元する。"""
    selection = _read_selection(store, saved)
    lists = FixedEdinetLists(store, _read(store, "lists", selection.list_sha256))
    archives = FixedEdinetArchives(store, _read(store, "archives", selection.archive_sha256))
    if lists.identity != selection.list_sha256 or archives.identity != selection.archive_sha256:
        raise ValueError("fixed EDINET heads are not canonical")
    _validate_receipt_clocks(lists, archives, selection.selected_at)
    return EdinetModelInput(saved, lists, archives, selection.selected_at)
