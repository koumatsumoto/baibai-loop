"""Public HTML receipt identity, byte retention and fixed lake release behavior."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from contextlib import closing
from datetime import UTC, datetime, timedelta, timezone

import pytest
from tests.helpers.external_assessment_responses import seed_response
from tests.helpers.legacy_receipt_fixture import legacy_market_schema

from baibai_engine.data_collection.receipts.public_pages.contract import (
    EQUITY_WEB_SOURCE_RESPONSES_DDL,
)
from baibai_engine.data_collection.receipts.public_pages.receipts import (
    EquityWebReceiptError,
    read_responses,
)
from baibai_engine.storage.snapshots.duck import lake_session
from baibai_engine.storage.snapshots.hydrate import hydrate_market_store
from baibai_engine.storage.snapshots.objects import LakeObjectCache, LocalMirrorSource
from baibai_engine.storage.snapshots.reader import resolve_release
from baibai_engine.storage.snapshots.release import create_release
from baibai_engine.storage.snapshots.writer import (
    export_dataset_snapshot,
    sealed_sqlite_snapshot,
)
from baibai_engine.storage.sqlite.source_cache.schema import open_connection
from baibai_jobs.publication.datasets import RECEIPT_STORAGE_LEGACY_DATASETS
from baibai_jobs.publication.policy import release_policy_for_profile

DAY = datetime(2026, 9, 30, 23, 59, tzinfo=UTC)
DATASET = "equity_web.source_responses"


def _retain(conn, *, attempt_id=None, **overrides):
    fields = {
        "attempt_id": str(uuid.uuid4()) if attempt_id is None else attempt_id,
        "source": "monex",
        "requested_ticker": "9682",
        "role": "page",
        "parent_receipt_id": None,
        "requested_url": "https://scouter.monex.co.jp/report/theoryDps/9682",
        "received_at_utc": DAY,
        "selected_encoding": "shift_jis",
        "body": b"\x82\xa0\xff\x00",
    }
    fields.update(overrides)
    return seed_response(conn, **fields)


def test_rakuten_page_iframe_lineage_and_incomplete_attempts(tmp_path):
    with closing(sqlite3.connect(tmp_path / "receipts.sqlite")) as conn:
        conn.executescript(EQUITY_WEB_SOURCE_RESPONSES_DDL)
        attempt = str(uuid.uuid4())
        page = _retain(
            conn,
            attempt_id=attempt,
            source="rakuten",
            role="page",
            requested_url="https://www.rakuten-sec.co.jp/web/market/search/forecast.html?ric=9682",
        )
        iframe = _retain(
            conn,
            attempt_id=attempt,
            source="rakuten",
            role="iframe",
            parent_receipt_id=page,
            requested_url="https://rakuten-sec.ifis.co.jp/index.php?code=9682",
            received_at_utc=DAY + timedelta(minutes=2),
        )
        assert [item.role for item in read_responses(conn, [iframe, page])] == ["iframe", "page"]
        assert read_responses(conn, [iframe])[0].parent_receipt_id == page
        with pytest.raises(EquityWebReceiptError, match="parent"):
            _retain(conn, source="rakuten", role="iframe", parent_receipt_id=page)
        with pytest.raises(EquityWebReceiptError, match="parent"):
            _retain(
                conn,
                attempt_id=attempt,
                source="rakuten",
                requested_ticker="9709",
                role="iframe",
                parent_receipt_id=page,
            )
        with pytest.raises(EquityWebReceiptError, match="only a Rakuten iframe"):
            _retain(conn, source="monex", role="iframe", parent_receipt_id=page)
        incomplete = str(uuid.uuid4())
        _retain(conn, attempt_id=incomplete)
        _retain(
            conn,
            source="kabumap",
            requested_url="https://jp.kabumap.com/servlets/kabumap/Action?codetext=9682",
        )
        assert conn.execute("SELECT COUNT(*) FROM equity_web_source_responses").fetchone() == (4,)


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"attempt_id": "bad"}, "UUID"),
        ({"attempt_id": ""}, "UUID"),
        ({"attempt_id": str(uuid.uuid4()).upper()}, "UUID"),
        ({"source": "unknown"}, "source"),
        ({"role": "other"}, "role"),
        ({"requested_ticker": "9682 "}, "canonical"),
        ({"requested_ticker": "ab12"}, "canonical"),
        ({"requested_url": " "}, "nonempty"),
        ({"selected_encoding": ""}, "nonempty"),
        ({"received_at_utc": DAY.replace(tzinfo=None)}, "UTC aware"),
        ({"received_at_utc": DAY.astimezone(timezone(timedelta(hours=9)))}, "UTC aware"),
        ({"body": "not-bytes"}, "bytes"),
        ({"parent_receipt_id": str(uuid.uuid4())}, "parent"),
    ],
)
def test_invalid_receipts_do_not_mutate_store(tmp_path, overrides, message):
    with closing(sqlite3.connect(tmp_path / "receipts.sqlite")) as conn:
        conn.executescript(EQUITY_WEB_SOURCE_RESPONSES_DDL)
        with pytest.raises(EquityWebReceiptError, match=message):
            _retain(conn, **overrides)
        assert not conn.in_transaction
        assert conn.execute("SELECT COUNT(*) FROM equity_web_source_responses").fetchone() == (0,)


def test_read_responses_preserves_explicit_order_and_rejects_missing_ids(tmp_path):
    with closing(sqlite3.connect(tmp_path / "receipts.sqlite")) as conn:
        conn.executescript(EQUITY_WEB_SOURCE_RESPONSES_DDL)
        first = _retain(conn)
        second = _retain(conn)
        assert [item.receipt_id for item in read_responses(conn, [second, first, second])] == [
            second,
            first,
            second,
        ]
        with pytest.raises(EquityWebReceiptError, match="not retained"):
            read_responses(conn, [str(uuid.uuid4())])
        with pytest.raises(EquityWebReceiptError, match="UUID"):
            read_responses(conn, ["bad"])
        with pytest.raises(EquityWebReceiptError, match="sequence"):
            read_responses(conn, "not-a-sequence-of-IDs")
        assert not conn.in_transaction


def test_complete_and_incomplete_attempts_roundtrip_through_fixed_lake_release(
    tmp_path, monkeypatch
):
    legacy_market_schema(monkeypatch, datasets=(DATASET,))
    market = tmp_path / "market.sqlite"
    with closing(open_connection(market)) as conn:
        attempt = str(uuid.uuid4())
        page = _retain(conn, attempt_id=attempt, source="rakuten", role="page")
        iframe = _retain(
            conn,
            attempt_id=attempt,
            source="rakuten",
            role="iframe",
            parent_receipt_id=page,
            received_at_utc=DAY + timedelta(minutes=2),
        )
        incomplete = _retain(conn, received_at_utc=DAY + timedelta(minutes=3))
        original = read_responses(conn, [iframe, incomplete, page])
    mirror = tmp_path / "mirror"
    with sealed_sqlite_snapshot(sqlite_path=market, mirror_root=mirror) as snapshot:
        manifest = export_dataset_snapshot(
            dataset=RECEIPT_STORAGE_LEGACY_DATASETS[DATASET],
            mirror_root=mirror,
            producer_git_commit="a" * 40,
            source_snapshot=snapshot,
            build_id="equity-web-l1-test",
        ).manifest_path
    assert [part["values"] for part in json.loads(manifest.read_text())["partitions"]] == [
        {"year": 2026, "month": 9},
        {"year": 2026, "month": 10},
    ]
    manifest_path, _ = create_release(
        dataset_manifest_paths=[manifest],
        mirror_root=mirror,
        release_id="equity-web-fixed-test",
        catalog=RECEIPT_STORAGE_LEGACY_DATASETS,
        policy=release_policy_for_profile("production"),
    )
    digest = hashlib.sha256(manifest_path.read_bytes()).hexdigest()
    source = LocalMirrorSource(mirror)
    release = resolve_release(source, release_id="equity-web-fixed-test", manifest_sha256=digest)
    assert len(release.manifest.datasets) == 1
    cache = LakeObjectCache(root=mirror, source=source)
    restored = tmp_path / "restored.sqlite"
    open_connection(restored).close()
    with lake_session() as session:
        hydrate_market_store(
            session,
            release=release,
            cache=cache,
            store=restored,
            dataset_names=(DATASET,),
            catalog=RECEIPT_STORAGE_LEGACY_DATASETS,
        )
    with closing(sqlite3.connect(restored)) as conn:
        assert read_responses(conn, [iframe, incomplete, page]) == original
        assert conn.execute(
            "SELECT received_on, COUNT(*) FROM equity_web_source_responses "
            "GROUP BY received_on ORDER BY received_on"
        ).fetchall() == [("2026-09-30", 1), ("2026-10-01", 2)]
