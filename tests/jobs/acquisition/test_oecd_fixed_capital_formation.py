"""The bounded P51G original is independent of World and uses the shared native intake."""

import csv
import io
import json
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from unittest.mock import Mock

import pytest

from baibai_engine.data_collection.acquisition.policy import acquisition_groups, selected_sources
from baibai_engine.data_collection.catalog import require_source
from baibai_engine.data_collection.providers import world_oecd_fixed_capital_formation
from baibai_engine.data_collection.providers.world_oecd_fixed_capital_formation import (
    MAX_BYTES,
    SOURCE_ID,
    SOURCE_URL,
    WorldOecdFixedCapitalFormationSource,
    accepted_document,
    read_fixed_capital_document,
    read_fixed_capital_rows,
)
from baibai_engine.data_collection.transport.context import IndicatorsProviderError
from baibai_jobs.acquisition.economic_cli import main

_RECEIVED = datetime(2026, 10, 1, 12, tzinfo=UTC)
_FIXED = {
    "STRUCTURE": "DATAFLOW",
    "STRUCTURE_ID": "OECD.SDD.NAD:DSD_NAMAIN1@DF_QNA_EXPENDITURE_GROWTH_G20(1.1)",
    "ACTION": "I",
    "FREQ": "Q",
    "ADJUSTMENT": "Y",
    "SECTOR": "S1",
    "COUNTERPART_SECTOR": "S1",
    "TRANSACTION": "P51G",
    "INSTR_ASSET": "_Z",
    "ACTIVITY": "_T",
    "EXPENDITURE": "_Z",
    "UNIT_MEASURE": "PC",
    "PRICE_BASE": "L",
    "TABLE_IDENTIFIER": "T0102",
    "UNIT_MULT": "0",
    "CURRENCY": "_Z",
    "CONF_STATUS": "F",
    "OBS_STATUS": "A",
    "DECIMALS": "1",
    "OBS_VALUE": "1.23456789",
}


def _fixture() -> list[dict[str, str]]:
    # Synthetic values; the actual official raw bytes are not part of the repo.
    return [
        {**_FIXED, "REF_AREA": area, "TIME_PERIOD": f"{year}-Q{q}", "TRANSFORMATION": tr}
        for area in ("DEU", "EA", "IDN", "IND", "JPN", "USA")
        for year in range(2017, 2027)
        for q in range(1, 5)
        if year < 2026 or q <= 3
        for tr in ("G1", "GY")
    ]


def _body(rows: list[dict[str, str]]) -> bytes:
    stream = io.StringIO()
    writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
    writer.writeheader()
    writer.writerows(rows)
    return stream.getvalue().encode()


def test_fixed_capital_native_statuses_and_receipt_binding() -> None:
    rows = _fixture()
    rows[0]["OBS_VALUE"] = "0"
    rows[1]["OBS_STATUS"] = "P"
    rows[2]["OBS_STATUS"] = "E"
    rows[3]["OBS_STATUS"] = "unknown"
    rows[4]["OBS_STATUS"], rows[4]["OBS_VALUE"] = "M", "NaN"
    doc = accepted_document(_body(rows), received_at=_RECEIVED)
    decoded = read_fixed_capital_document(doc)
    assert len(decoded) == 468
    assert doc.metadata["point_in_time_guaranteed"] is False
    assert doc.metadata["euro_area"] == "EA (21-member QNA edition)"
    assert decoded[0].value == 0
    assert decoded[1].value_status == "provisional"
    assert str(decoded[1].value) == "1.23456789"
    assert decoded[2].value_status == "estimated"
    assert decoded[2].value is None
    assert decoded[2].native_value == "1.23456789"
    assert decoded[3].value_status == "unknown_status"
    assert decoded[3].value is None
    assert decoded[4].value_status == "missing"
    assert decoded[4].value is None
    assert decoded[4].native_value == "NaN"
    assert decoded[0].period_start == date(2017, 1, 1)
    assert decoded[0].period_end == date(2017, 3, 31)
    assert max(row.period_end for row in decoded) == date(2026, 9, 30)
    with pytest.raises(ValueError, match="request scope"):
        read_fixed_capital_rows(doc.payload, url=SOURCE_URL.replace("P51G", "P5"))
    with pytest.raises(ValueError, match="metadata differs"):
        read_fixed_capital_document(replace(doc, metadata={**doc.metadata, "unit": "usd"}))
    with pytest.raises(ValueError, match="receipt must be aware"):
        accepted_document(doc.payload, received_at=datetime(2026, 9, 29, tzinfo=UTC))


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("ACTIVITY", "_Z"),
        ("TRANSACTION", "P5"),
        ("PRICE_BASE", "V"),
        ("CONF_STATUS", "C"),
        ("REF_AREA", "CHN"),
        ("TIME_PERIOD", "2026-Q4"),
        ("TRANSFORMATION", "G2"),
        ("OBS_VALUE", "Infinity"),
        ("OBS_VALUE", ""),
    ],
)
def test_fixed_capital_rejects_wrong_scope_or_unusable_actual_row(field: str, value: str) -> None:
    rows = _fixture()
    rows[0][field] = value
    with pytest.raises(ValueError, match="OECD P51G"):
        read_fixed_capital_rows(_body(rows), url=SOURCE_URL)


@pytest.mark.parametrize("duplicate", [True, False])
def test_fixed_capital_rejects_duplicate_or_incomplete_original(duplicate: bool) -> None:
    rows = _fixture()
    if duplicate:
        rows[-1] = rows[0]
    else:
        rows.pop()
    with pytest.raises(ValueError, match="OECD P51G"):
        read_fixed_capital_rows(_body(rows), url=SOURCE_URL)


def test_fixed_capital_named_on_demand_and_offline_native_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    source = require_source(SOURCE_ID)
    assert source.frequency == "quarterly"
    assert source.acquisition == "on_demand"
    assert SOURCE_ID not in selected_sources("world")
    assert SOURCE_ID not in acquisition_groups()
    with pytest.raises(ValueError, match="selected acquisition group"):
        selected_sources("world", SOURCE_ID)
    body = _body(_fixture())
    fetched = Mock(return_value=body)
    monkeypatch.setattr(world_oecd_fixed_capital_formation, "fetch_bytes", fetched)
    with pytest.raises(IndicatorsProviderError, match="later than requested end"):
        WorldOecdFixedCapitalFormationSource().fetch_document(
            source, end=date(2026, 6, 30), session=Mock()
        )
    fetched.assert_not_called()
    session = Mock()
    assert (
        WorldOecdFixedCapitalFormationSource()
        .fetch_document(source, end=date(2026, 9, 30), session=session)
        .payload
        == body
    )
    fetched.assert_called_once_with(
        session, SOURCE_URL, params=None, max_bytes=MAX_BYTES, context=None, allow_redirects=False
    )
    original = tmp_path / "original.csv"
    original.write_bytes(body)
    packet = tmp_path / "packet"
    args = [
        "accept-oecd-fixed-capital-formation",
        "--raw",
        str(original),
        "--raw-sha256",
        sha256(body).hexdigest(),
        "--source-url",
        SOURCE_URL,
        "--received-at",
        _RECEIVED.isoformat(),
        "--output-dir",
        str(packet),
    ]
    assert main(args) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["source_id"] == SOURCE_ID
    assert result["body_sha256"] == sha256(body).hexdigest()
    db = packet / "receipts.sqlite"
    read = ["read", SOURCE_ID, "--db", str(db), "--latest-retained", "--cutoff"]
    assert main([*read, (_RECEIVED - timedelta(seconds=1)).isoformat()]) == 1
    assert "no retained OECD P51G source receipt" in capsys.readouterr().err
    assert main([*read, _RECEIVED.isoformat()]) == 0
    native = json.loads(capsys.readouterr().out)
    assert native["scope"] == "retained_native_oecd_fixed_capital_formation"
    assert native["body_sha256"] == result["body_sha256"]
    assert len(native["rows"]) == 468
    assert native["rows"][0]["value"] == "1.23456789"
    assert native["rows"][0]["transformation"] == "G1"
    assert native["rows"][0]["confidentiality"] == "F"
    assert native["rows"][-1]["period_end"] == "2026-09-30"
    assert fetched.call_count == 1
