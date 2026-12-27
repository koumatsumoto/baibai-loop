"""Verify native header membership and exact selected public response bytes."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, cast

from baibai_engine.data_collection.receipts.public_pages.receipt_set import (
    ReceiptHeader,
    fixed_receipt_set,
    iter_selected_originals,
    receipt_objects,
)
from baibai_engine.data_collection.receipts.public_pages.snapshot_contracts import (
    EQUITY_WEB_RECEIPT_HEADERS,
    EQUITY_WEB_SOURCE_RESPONSES,
)
from baibai_engine.storage.snapshots.duck import LakeSession
from baibai_engine.storage.snapshots.objects import LakeObjectCache
from baibai_engine.storage.snapshots.reader import (
    FixedRelease,
    iter_partition_rows,
    materialize_partitions,
)
from baibai_engine.storage.snapshots.retained_rows import RowSetDigest
from baibai_jobs.publication.receipt_set import ReceiptSetHandoff, receipt_previous_keys


def verify_receipt_set(
    session: LakeSession,
    *,
    before: FixedRelease,
    release: FixedRelease,
    cache: LakeObjectCache,
    handoff: ReceiptSetHandoff,
    selected_digests: Mapping[str, str],
) -> None:
    """Verify the complete header projection and selected originals of a native release.

    The immutable prior object inventory is retained in full. Unlike legacy
    history verification, this does not reread the bytes of every old response
    in changed months. Only the selected original objects require body reads.
    """
    raw_name, header_name = EQUITY_WEB_SOURCE_RESPONSES.name, EQUITY_WEB_RECEIPT_HEADERS.name
    if (handoff.prior_release_id, handoff.prior_release_sha256) != (
        before.release_id,
        before.manifest_sha256,
    ):
        raise ValueError("native receipt readback belongs to a different prior release")
    if (release.release_id, release.manifest_sha256) == (before.release_id, before.manifest_sha256):
        raise ValueError("native receipt source seal requires the new verified Machine release")
    prior, raw = fixed_receipt_set(before), fixed_receipt_set(release)
    if (
        raw is None
        or raw.build_id != handoff.raw_build_id
        or release.dataset_manifest_sha256[raw_name] != handoff.raw_manifest_sha256
        or raw.totals.rows != handoff.header_rows
        or (old_keys := receipt_previous_keys(prior, raw)) is None
    ):
        raise ValueError("native receipt publication differs from the prepared original set")
    if len(old_keys) == raw.totals.objects and (
        release.dataset_manifest_sha256[raw_name] != before.dataset_manifest_sha256[raw_name]
        or release.dataset_manifest_sha256[header_name]
        != before.dataset_manifest_sha256[header_name]
    ):
        raise ValueError("unchanged native original set or headers were rewritten")

    identity = RowSetDigest()
    selected: dict[str, ReceiptHeader] = {}
    for partition in release.dataset_manifest(header_name).partitions:
        paths = materialize_partitions(
            cache, dataset=EQUITY_WEB_RECEIPT_HEADERS, partitions=(partition,)
        )
        for batch in iter_partition_rows(session, dataset=EQUITY_WEB_RECEIPT_HEADERS, paths=paths):
            identity.add(batch)
            for row in batch:
                receipt_id = cast(str, row[0])
                if receipt_id not in selected_digests:
                    continue
                header = ReceiptHeader(*cast(Any, row))
                if receipt_id in selected or header.response_digest != selected_digests[receipt_id]:
                    raise ValueError("native selected receipt header readback mismatch")
                selected[receipt_id] = header
    if identity.result() != (handoff.header_rows, handoff.header_sha256):
        raise ValueError("native receipt header readback differs from the prepared rows")
    if selected.keys() != selected_digests.keys():
        raise ValueError("native selected receipt is missing from the fixed headers")
    # Header comparison includes the exact canonical ACK digest and body SHA.
    # Exhaust the grouped reader before any marker can be written, while
    # retaining no cohort of decompressed originals in memory.
    for _ in iter_selected_originals(
        session, cache, objects=receipt_objects(raw), headers=selected
    ):
        pass
