"""A complete list and optional immutable reason receipt share one source stage."""

from __future__ import annotations

import json
import os
from contextlib import closing
from datetime import UTC, date, datetime
from pathlib import Path

import pytest
from tests.engine.machine_analysis.observations.disclosures.test_jpx_supervision import (
    DETAIL,
    html,
    row_html,
    section,
)
from tests.helpers.jpx_earnings import FIXTURES, SOURCE_FILES

from baibai_engine.data_collection.providers.jpx.discovery import REGULATION_URLS
from baibai_engine.data_collection.providers.jpx.models import JPXAcquisitionError, JPXResponse
from baibai_engine.data_collection.providers.jpx.supervision import CHECK, REVIEW
from baibai_engine.storage.sqlite.source_cache.schema import open_connection
from baibai_jobs.acquisition.jpx_native import acquire
from baibai_jobs.integration.jpx_handoff import export_handoff, import_handoff

DAY = date(2026, 12, 25)
SUPERVISION = REGULATION_URLS["整理銘柄"]


class Client:
    def __init__(self, supervision: bytes, pdfs: dict[str, bytes] | None = None):
        self.calls: list[str] = []
        self.bodies = {
            url: ("text/html", (FIXTURES / SOURCE_FILES[name]).read_bytes())
            for name, url in REGULATION_URLS.items()
        }
        self.bodies[SUPERVISION] = ("text/html", supervision)
        self.bodies.update({url: ("application/pdf", body) for url, body in (pdfs or {}).items()})

    def fetch(self, url: str) -> JPXResponse:
        self.calls.append(url)
        if url not in self.bodies:
            raise JPXAcquisitionError("fixture unavailable")
        media, body = self.bodies[url]
        return JPXResponse(url, datetime.now(UTC), media, body)


def report(packet: Path) -> dict:
    return json.loads((packet / "result.json").read_text(encoding="utf-8"))


def replay(packet: Path, target: Path):
    return import_handoff(
        packet / "receipts.sqlite",
        target,
        tuple(report(packet)["bundle_ids"]),
        collection="regulations",
    )


def rows(target: Path):
    with closing(open_connection(target)) as conn:
        return conn.execute(
            "SELECT ticker,reason_kind,list_bundle_id,reason_bundle_id,reason_resource_name,designated_on "
            "FROM jpx_regulation_flags WHERE flag=? ORDER BY ticker",
            (CHECK,),
        ).fetchall()


def test_reuse_exact_reason_then_changed_row_unknown_then_complete_absence(tmp_path, monkeypatch):
    # The actual PDF decoder is covered independently with all 34 fixed JPX originals.
    monkeypatch.setattr(
        "baibai_engine.machine_analysis.observations.disclosures.jpx_rebuild.classify_reason",
        lambda content, row: "nonpublic_related",
    )
    target = tmp_path / "market.sqlite"
    first_list = html(section(CHECK, row_html("7630")), section(REVIEW))
    first = tmp_path / "first"
    client = Client(first_list, {DETAIL: b"%PDF-1.7\nfixture"})
    assert acquire("jpx-regulations", DAY, first, client)
    assert report(first)["supervision_reasons"] == {
        "expected": 1,
        "received": 1,
        "reused": 0,
        "failed": [],
    }
    assert len(client.calls) == 5
    assert replay(first, target).complete
    (old,) = rows(target)
    assert old[0:2] == ("7630", "nonpublic_related")
    assert old[2] != old[3]
    assert old[4]
    assert old[5] == DAY.isoformat()
    with closing(open_connection(target)) as conn:
        stamp = conn.execute(
            "SELECT received_at_utc FROM jpx_source_responses WHERE bundle_id=? AND resource_name=?",
            old[3:5],
        ).fetchone()[0]
    second = tmp_path / "second"
    second_client = Client(first_list)
    assert acquire(
        "jpx-regulations",
        DAY,
        second,
        second_client,
        prior_loader=lambda a, t: first / "receipts.sqlite",
    )
    assert len(second_client.calls) == 4
    assert report(second)["supervision_reasons"] == {
        "expected": 1,
        "received": 0,
        "reused": 1,
        "failed": [],
    }
    assert replay(second, target).complete
    (reused,) = rows(target)
    assert reused[2] != old[2]
    assert reused[3:] == old[3:]
    with closing(open_connection(target)) as conn:
        assert (
            conn.execute(
                "SELECT received_at_utc FROM jpx_source_responses WHERE bundle_id=? AND resource_name=?",
                reused[3:5],
            ).fetchone()[0]
            == stamp
        )
    # Explicit export after the original reason capture includes the exact old
    # receipt, so deterministic replay does not depend on an existing cache.
    exported = tmp_path / "exported.sqlite"
    selected = export_handoff(
        target,
        exported,
        since=datetime.fromisoformat(report(second)["started_at"]),
        collection="regulations",
    )
    fresh = tmp_path / "fresh.sqlite"
    assert old[3] in selected
    assert import_handoff(exported, fresh, selected, collection="regulations").complete
    assert rows(fresh) == [reused]
    # Changed note means re-observe even for the same link; HTTP failure cannot
    # be treated as a new unrelated/absent reason or fabricated fresh old bytes.
    third = tmp_path / "third"
    third_client = Client(html(section(CHECK, row_html("7630", note="変更")), section(REVIEW)))
    assert not acquire(
        "jpx-regulations",
        DAY,
        third,
        third_client,
        prior_loader=lambda a, t: second / "receipts.sqlite",
    )
    assert report(third)["supervision_list_status"] == "received"
    assert report(third)["supervision_reasons"]["failed"]
    assert not replay(third, target).complete
    (unknown,) = rows(target)
    assert unknown[0:2] == ("7630", "unknown")
    assert unknown[3:5] == (None, None)
    # Incomplete list does not overwrite the successfully observed current row.
    incomplete = tmp_path / "incomplete"
    assert not acquire("jpx-regulations", DAY, incomplete, Client(html(section(CHECK))))
    assert not replay(incomplete, target).complete
    assert rows(target) == [unknown]
    # Only complete explicit current list absence removes current designation;
    # there is no inference of completed/failed TOB when the row disappears.
    fourth = tmp_path / "fourth"
    assert acquire("jpx-regulations", DAY, fourth, Client(html(section(CHECK), section(REVIEW))))
    assert replay(fourth, target).complete
    assert rows(target) == []
    with closing(open_connection(target)) as conn:
        assert conn.execute(
            "SELECT source_name FROM jpx_regulation_sources WHERE asof_date=? AND source_name=?",
            (DAY.isoformat(), CHECK),
        ).fetchall() == [(CHECK,)]


def test_actual_current_corpus_staged_and_replayed_once(tmp_path):
    root = os.environ.get("BAIBAI_JPX_SUPERVISION_CORPUS")
    expected_path = os.environ.get("BAIBAI_JPX_SUPERVISION_EXPECTATIONS")
    if not root or not expected_path:
        pytest.skip("set local fixed JPX original corpus for exact acquisition regression")
    path = Path(root)
    expected = json.loads(Path(expected_path).read_text(encoding="utf-8"))
    pdfs = {
        row["detail_url"]: (path / "supervision-detail" / (row["ticker"] + ".pdf")).read_bytes()
        for row in expected["rows"]
    }
    body = (path / "jpx-supervision.html").read_bytes()
    first, second, target = tmp_path / "first", tmp_path / "second", tmp_path / "market.sqlite"
    client = Client(body, pdfs)
    assert acquire("jpx-regulations", DAY, first, client)
    assert len(client.calls) == 4 + 34
    assert replay(first, target).complete
    prior = rows(target)
    assert len(prior) == 34
    assert {ticker for ticker, kind, *_ in prior if kind == "nonpublic_related"} == {
        row["ticker"] for row in expected["rows"] if row["expected_reason"] == "nonpublic_related"
    }
    assert {ticker for ticker, kind, *_ in prior if kind == "other"} == {
        "2673",
        "5380",
        "7034",
        "7886",
    }
    assert all(item[3] and item[4] for item in prior)
    second_client = Client(body)
    assert acquire(
        "jpx-regulations",
        DAY,
        second,
        second_client,
        prior_loader=lambda a, t: first / "receipts.sqlite",
    )
    assert len(second_client.calls) == 4
    assert report(second)["supervision_reasons"] == {
        "expected": 34,
        "received": 0,
        "reused": 34,
        "failed": [],
    }
    assert replay(second, target).complete
    newer = rows(target)
    assert [(item[:2], item[3:]) for item in newer] == [(item[:2], item[3:]) for item in prior]
    assert all(a[2] != b[2] for a, b in zip(prior, newer, strict=True))
