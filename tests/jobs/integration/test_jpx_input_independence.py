"""JPX取得は空inputを経由せず、成功・部分受領を既存stageへ保持する。"""

import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta

import pytest
import requests
from tests.helpers.edinet_native import empty_edinet_input
from tests.helpers.http_doubles import FakeSession, html_response, response
from tests.helpers.jpx_earnings import (
    FILE_A,
    FILING_DEADLINES_EMPTY,
    FIXTURES,
    SOURCE_FILES,
    _workbook,
    earnings,
)
from tests.helpers.r2_store import MemoryR2Store

from baibai_engine.data_collection.providers.jpx.discovery import FILING_DEADLINES_URL
from baibai_engine.data_collection.providers.jpx.http import JPXHTTP
from baibai_engine.data_collection.providers.jpx.receipts import (
    read_bundle,
    read_complete_bundle,
)
from baibai_engine.machine_analysis.observations.disclosures.jpx_rebuild import rebuild_jpx_snapshot
from baibai_engine.machine_analysis.observations.disclosures.jpx_sources import (
    JPX_EARNINGS_CALENDAR_INDEX_URL,
    JPX_REGULATION_URLS,
)
from baibai_engine.storage.sqlite.source_cache.schema import open_connection
from baibai_jobs.acquisition import jpx_native
from baibai_jobs.acquisition.receipts import available_handoffs
from baibai_jobs.integration import source_handoff
from baibai_jobs.integration.jpx_handoff import import_handoff
from baibai_jobs.integration.sources import apply

STAMP = datetime(2026, 10, 15, 7, tzinfo=UTC)


class Clock(datetime):
    @classmethod
    def now(cls, tz=None):
        return STAMP.astimezone(tz) if tz else STAMP.replace(tzinfo=None)


def refuse(*args, **kwargs):
    raise AssertionError("external connection or source input was requested")


@pytest.mark.parametrize("source", ["jpx-earnings", "jpx-regulations"])
@pytest.mark.parametrize("failure", ["none", "first_http", "partial_http", "parse"])
def test_actual_acquisition_stage_and_daily_apply(source, failure, tmp_path, monkeypatch):
    for key in ("JQUANTS_API_KEY", "EDINET_API_KEY", "BAIBAI_ACQUISITION_DEADLINE"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(requests, "Session", refuse)
    monkeypatch.setattr(source_handoff, "Boto3R2Store", refuse)
    monkeypatch.setattr(source_handoff, "datetime", Clock)
    monkeypatch.setattr("baibai_jobs.acquisition.jpx_native.datetime", Clock)
    monkeypatch.setattr("baibai_engine.data_collection.providers.jpx.http.datetime", Clock)
    if source == "jpx-earnings":
        answers = {
            JPX_EARNINGS_CALENDAR_INDEX_URL: html_response(b"<a href='kessan.xlsx'>daily</a>"),
            FILE_A: response(
                _workbook("", [["2026-10-20", "130A"]]),
                content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            ),
        }
        if failure == "parse":
            answers[FILE_A] = response(
                b"invalid workbook",
                content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            )
    else:
        answers = {
            url: html_response((FIXTURES / SOURCE_FILES[name]).read_bytes())
            for name, url in JPX_REGULATION_URLS.items()
        }
        if failure == "parse":
            answers[list(answers)[-1]] = html_response(b"not a JPX table")
    if failure in {"first_http", "partial_http"}:
        answers[list(answers)[failure == "partial_http"]] = response(status_code=503)
    primary_count = len(answers)
    if source == "jpx-regulations":
        answers[FILING_DEADLINES_URL] = html_response(FILING_DEADLINES_EMPTY)
    for url, answer in answers.items():
        answer.url = url
    session = FakeSession(by_url=answers)
    monkeypatch.setattr(
        "baibai_engine.data_collection.providers.jpx.http.JPXHTTP",
        lambda: JPXHTTP(session=session),
    )
    db, packet, output = tmp_path / "fresh.sqlite", tmp_path / "packet", tmp_path / "github-output"
    assert not db.exists()
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    code = source_handoff.main(
        [
            "acquire",
            "--source",
            source,
            "--asof",
            STAMP.date().isoformat(),
            "--database",
            str(db),
            "--directory",
            str(packet),
        ]
    )
    assert code == (failure in {"first_http", "partial_http"})
    assert output.read_text() == "stage_ready=true\n"
    report = json.loads((packet / "result.json").read_bytes())
    assert "input_generation" not in report
    assert report["acquisition"]["status"] == (
        "failed" if failure in {"first_http", "partial_http"} else "received"
    )
    companion = source == "jpx-regulations" and failure in {"none", "parse"}
    bundle_count = 1 + int(companion)
    assert len(report["bundle_ids"]) == bundle_count
    bundle_id = report["bundle_ids"][0]
    expected_count = (
        0 if failure == "first_http" else 1 if failure == "partial_http" else primary_count
    )
    assert not db.exists()
    with closing(sqlite3.connect(packet / "receipts.sqlite")) as exported:
        received = read_bundle(exported, bundle_id)
        assert len(received.responses) == expected_count
        assert (received.completed_at is not None) == (failure in {"none", "parse"})
        assert (
            exported.execute(
                "SELECT name FROM sqlite_schema WHERE name='source_coverage'"
            ).fetchone()
            is None
        )
    store = MemoryR2Store()
    monkeypatch.setattr(source_handoff, "Boto3R2Store", lambda **kwargs: store)
    stage = source + "-probe"
    assert (
        source_handoff.main(
            ["stage", "--source", source, "--stage-id", stage, "--directory", str(packet)]
        )
        == 0
    )
    saved = {key: value.body for key, value in store.values.items()}
    downloaded, target = tmp_path / "downloaded", tmp_path / "canonical.sqlite"
    assert (
        source_handoff.main(
            ["download", "--source", source, "--stage-id", stage, "--directory", str(downloaded)]
        )
        == 0
    )
    before_http = list(session.calls)
    for repeat in range(2):
        if repeat:
            # Old generation-bearing packets remain valid for idempotent replay.
            report["input_generation"] = {"market": "previous-code-generation"}
            (downloaded / "result.json").write_text(json.dumps(report))
        replay_code = source_handoff.main(
            [
                "replay-copy",
                "--source",
                source,
                "--database",
                str(target),
                "--directory",
                str(downloaded),
            ]
        )
        assert replay_code == (failure != "none")
        with closing(open_connection(target)) as canonical:
            assert read_bundle(canonical, bundle_id) == received
            assert (
                canonical.execute("SELECT COUNT(*) FROM jpx_source_bundles").fetchone()[0]
                == bundle_count
            )
    assert session.calls == before_http
    assert {key: value.body for key, value in store.values.items()} == saved
    assert not any("source-inputs" in key for key in store.values)

    # Daily integration must accept the same original-only stage as replay-copy.
    # Use a fresh canonical DB so the manual replay above cannot hide a skipped L2.
    daily_market, work = tmp_path / "daily.sqlite", tmp_path / "daily"
    with closing(open_connection(daily_market)):
        pass
    edinet_input = empty_edinet_input(store, tmp_path)
    work.mkdir()
    (work / "plan.json").write_text(
        json.dumps(
            {
                "handoffs": available_handoffs(store),
                "edinet_input": edinet_input.model_dump(mode="json"),
            }
        )
    )
    projection_table = (
        "jpx_earnings_calendar" if source == "jpx-earnings" else "jpx_regulation_flags"
    )
    for repeat in range(2):
        applied = apply(store, work, market=daily_market, asof=STAMP.date())
        (outcome,) = applied["handoffs"]
        assert outcome["applied"] is True, outcome
        assert outcome["failed"] is (failure != "none")
        assert outcome["recovery"] is (failure != "none")
        assert outcome["result"]["raw_rows_added"] == (
            0 if repeat else 1 + expected_count + 2 * int(companion)
        )
        with closing(open_connection(daily_market)) as canonical:
            assert read_bundle(canonical, bundle_id) == received
            assert (
                canonical.execute("SELECT COUNT(*) FROM jpx_source_bundles").fetchone()[0]
                == bundle_count
            )
            projected = canonical.execute(f"SELECT COUNT(*) FROM {projection_table}").fetchone()[0]
            assert (projected > 0) is (failure == "none")
    assert session.calls == before_http


@pytest.mark.parametrize(
    ("final_url", "accepted"),
    [
        ("https://www.jpx.co.jp/official/moved-kessan.xlsx", True),
        ("https://other.example/moved-kessan.xlsx", False),
    ],
)
def test_final_delivery_origin_cannot_replace_a_prior_jpx_schedule(
    final_url, accepted, tmp_path, monkeypatch
):
    monkeypatch.setattr(jpx_native, "datetime", Clock)
    monkeypatch.setattr("baibai_engine.data_collection.providers.jpx.http.datetime", Clock)
    database = tmp_path / "canonical.sqlite"
    original_id = earnings(database, STAMP - timedelta(hours=1), "2026-10-19", "7203")
    rebuild_jpx_snapshot(database, original_id)
    with closing(open_connection(database)) as conn:
        original = read_complete_bundle(conn, original_id)

    index = html_response(b"<a href='kessan.xlsx'>daily</a>")
    index.url = JPX_EARNINGS_CALENDAR_INDEX_URL
    workbook = response(
        _workbook("", [["2026-10-20", "7203"]]),
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    workbook.url = final_url
    session = FakeSession(by_url={JPX_EARNINGS_CALENDAR_INDEX_URL: index, FILE_A: workbook})
    packet = tmp_path / "packet"
    exit_ok = jpx_native.acquire("jpx-earnings", STAMP.date(), packet, JPXHTTP(session))
    report = json.loads((packet / "result.json").read_bytes())
    raw = packet / "receipts.sqlite"
    raw_bytes = raw.read_bytes()
    bundle_ids = tuple(report["bundle_ids"])
    applied = import_handoff(raw, database, bundle_ids, collection="earnings_calendar")
    with closing(open_connection(database)) as conn:
        assert read_complete_bundle(conn, original_id) == original
        bundle = read_bundle(conn, bundle_ids[0])
        current = conn.execute(
            "SELECT announcement_date, ticker FROM jpx_earnings_calendar"
        ).fetchall()
    assert raw.read_bytes() == raw_bytes
    assert session.calls == [JPX_EARNINGS_CALENDAR_INDEX_URL, FILE_A]
    assert workbook.close_count == 1
    assert (exit_ok, applied.complete, current) == (
        accepted,
        accepted,
        [("2026-10-20" if accepted else "2026-10-19", "7203")],
    )
    assert report["acquisition"] == (
        {"status": "received", "error": None}
        if accepted
        else {"status": "failed", "error": "JPXAcquisitionError"}
    )
    assert (bundle.completed_at is not None) is accepted
    assert [item.resource_name for item in bundle.responses] == (
        ["index", "workbook:0"] if accepted else ["index"]
    )
    if accepted:
        assert bundle.responses[1].response.requested_url == FILE_A
        assert bundle.responses[1].response.body == workbook.content
