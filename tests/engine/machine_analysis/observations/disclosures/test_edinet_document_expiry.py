"""縦覧期限後の空欄は原届出の取消ではない。提出時の情報と現在の公開状態を分ける。"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
from tests.helpers.edinet_receipts import seed_list_response

from baibai_engine.machine_analysis.observations.disclosures.edinet_list_rebuild import (
    rebuild_edinet_document_day,
)
from baibai_engine.storage.sqlite.source_cache.schema import open_connection

_DAY = date(2026, 5, 1)

_SERVED = {
    "seqNumber": 1,
    "docID": "S100AAAA",
    "secCode": "72030",
    "docTypeCode": "220",
    "parentDocID": "S100PARENT",
    "submitDateTime": "2026-05-01 15:49",
    "docDescription": "自己株券買付状況報告書",
    "csvFlag": "1",
    "xbrlFlag": "1",
    "legalStatus": "1",
    "disclosureStatus": "0",
    "withdrawalStatus": "0",
    "edinetCode": "E00001",
    "issuerEdinetCode": "E00002",
    "subjectEdinetCode": "E00003",
}

_EXPIRED = {
    "seqNumber": 1,
    "docID": "S100AAAA",
    "secCode": None,
    "docTypeCode": None,
    "parentDocID": None,
    "submitDateTime": None,
    "docDescription": None,
    "csvFlag": "0",
    "xbrlFlag": "0",
    "legalStatus": "0",
    "disclosureStatus": "0",
    "withdrawalStatus": "0",
    "edinetCode": None,
    "issuerEdinetCode": None,
    "subjectEdinetCode": None,
}


def _relist(
    tmp_path: Path, first: list[dict[str, object]], latest: list[dict[str, object]]
) -> dict[int, sqlite3.Row]:
    path = tmp_path / "market.sqlite"
    for offset, records in enumerate((first, latest)):
        with closing(open_connection(path)) as conn:
            seed_list_response(
                conn,
                doc_date=_DAY,
                received_at=datetime(2026, 6, 1, tzinfo=UTC) + timedelta(seconds=offset),
                body=json.dumps(
                    {"metadata": {"resultset": {"count": len(records)}}, "results": records}
                ).encode(),
            )
        assert rebuild_edinet_document_day(path, _DAY).error is None

    with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        return {
            row["sequence_number"]: row for row in conn.execute("SELECT * FROM edinet_documents")
        }


def test_expiry_retains_filing_metadata_but_updates_availability(tmp_path: Path) -> None:
    row = _relist(tmp_path, [_SERVED], [_EXPIRED])[1]

    assert row["sec_code"] == "72030"
    assert row["doc_type_code"] == "220"
    assert row["parent_doc_id"] == "S100PARENT"
    assert row["submit_datetime"] == "2026-05-01 15:49"
    assert row["doc_description"] == "自己株券買付状況報告書"
    assert row["edinet_code"] == "E00001"
    assert row["issuer_edinet_code"] == "E00002"
    assert row["subject_edinet_code"] == "E00003"
    assert row["legal_status"] == "0"
    assert row["csv_flag"] == "0"
    assert row["xbrl_flag"] == "0"


def test_withdrawal_replaces_the_stored_status(tmp_path: Path) -> None:
    row = _relist(tmp_path, [_SERVED], [{**_SERVED, "withdrawalStatus": "2"}])[1]

    assert row["withdrawal_status"] == "2"


def test_served_response_fills_a_previously_expired_row(tmp_path: Path) -> None:
    row = _relist(tmp_path, [_EXPIRED], [_SERVED])[1]

    assert row["doc_type_code"] == "220"
    assert row["legal_status"] == "1"


def test_description_does_not_cross_documents_at_the_same_position(tmp_path: Path) -> None:
    row = _relist(tmp_path, [_SERVED], [{**_EXPIRED, "docID": "S100BBBB"}])[1]

    assert row["doc_id"] == "S100BBBB"
    assert row["sec_code"] is None
    assert row["doc_type_code"] is None


def test_expiry_does_not_carry_the_previous_operation_time(tmp_path: Path) -> None:
    row = _relist(tmp_path, [{**_SERVED, "opeDateTime": "2026-05-01 15:50"}], [_EXPIRED])[1]

    assert row["operation_datetime"] is None


# S100XCUA は同日の別の行で書類種別が異なる。書類IDだけでは元の行を特定できない。
_TWO_POSITIONS = (
    {
        "seqNumber": 204,
        "docID": "S100XCUA",
        "docTypeCode": "350",
        "parentDocID": None,
        "submitDateTime": "2026-01-29 09:00",
        "docDescription": "大量保有報告書",
        "legalStatus": "1",
        "withdrawalStatus": "0",
    },
    {
        "seqNumber": 206,
        "docID": "S100XCUA",
        "docTypeCode": "360",
        "parentDocID": "S100X9JM",
        "submitDateTime": "2026-01-29 09:05",
        "docDescription": "変更報告書",
        "legalStatus": "1",
        "withdrawalStatus": "0",
    },
)


@pytest.mark.parametrize("expired", [False, True])
def test_shared_document_id_keeps_form_and_parent_by_position(
    tmp_path: Path, expired: bool
) -> None:
    latest = (
        [
            {**_EXPIRED, "seqNumber": 204, "docID": "S100XCUA"},
            {**_EXPIRED, "seqNumber": 206, "docID": "S100XCUA"},
        ]
        if expired
        else list(_TWO_POSITIONS)
    )
    rows = _relist(tmp_path, list(_TWO_POSITIONS), latest)

    assert rows[204]["doc_type_code"] == "350"
    assert rows[204]["parent_doc_id"] is None
    assert rows[206]["doc_type_code"] == "360"
    assert rows[206]["parent_doc_id"] == "S100X9JM"
