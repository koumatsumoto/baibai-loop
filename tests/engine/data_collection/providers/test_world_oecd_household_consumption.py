"""Native real final consumption by households and NPISH, not retail quantities."""

import csv
import io
from datetime import UTC, date, datetime
from hashlib import sha256

import pytest

from baibai_engine.data_collection.providers import world_macro
from baibai_engine.data_collection.providers.world_macro_document import (
    GDP_G20,
    OECD_HOUSEHOLD_CONSUMPTION,
    OECD_TRADE_VOLUME,
    SOURCES,
    request_url,
)
from baibai_engine.machine_analysis.observations.world_economy.macro import parse_macro_document

_SOURCE = OECD_HOUSEHOLD_CONSUMPTION
_AS_OF = date(2024, 10, 1)
_RECEIVED = datetime(2024, 10, 1, tzinfo=UTC)
_FIXED = {
    "STRUCTURE": "DATAFLOW",
    "STRUCTURE_ID": SOURCES[_SOURCE].edition,
    "ACTION": "I",
    "FREQ": "Q",
    "ADJUSTMENT": "Y",
    "SECTOR": "S1M",
    "COUNTERPART_SECTOR": "S1",
    "TRANSACTION": "P3",
    "INSTR_ASSET": "_Z",
    "ACTIVITY": "_Z",
    "EXPENDITURE": "_T",
    "UNIT_MEASURE": "PC",
    "PRICE_BASE": "L",
    "TABLE_IDENTIFIER": "T0102",
    "UNIT_MULT": "0",
    "CURRENCY": "_Z",
    "CONF_STATUS": "F",
}


def _rows():
    quarters = [f"{year}-Q{q}" for year in range(2017, 2025) for q in range(1, 5)]
    return [
        _FIXED
        | {
            "REF_AREA": area,
            "TRANSFORMATION": metric,
            "TIME_PERIOD": quarter,
            "OBS_VALUE": "-0.2" if metric == "G1" else "1.7",
            "OBS_STATUS": "P" if area == "DEU" else "A",
        }
        for quarter in quarters[:-1]
        for area in ("JPN", "USA", "IND", "IDN", "DEU", "EA", "MEX")
        if (area, quarter) != ("MEX", "2024-Q3")
        for metric in ("G1", "GY")
    ]


def _accept(rows):
    output = io.StringIO()
    writer = csv.DictWriter(output, list(rows[0]))
    writer.writeheader()
    writer.writerows(rows)
    return world_macro.accepted_document(
        _SOURCE,
        output.getvalue().encode(),
        url=request_url(_SOURCE, _AS_OF),
        received_at=_RECEIVED,
        completed_through=_AS_OF,
    )


def test_household_consumption_receipt_scope_and_estimated_status():
    raw = _rows()
    raw[8]["OBS_STATUS"] = "E"  # DEU estimated; remaining pilot observations remain actual.
    document = _accept(raw)
    assert ".S1M.S1.P3._Z._Z._T.PC.L.G1+GY.T0102?startPeriod=2017-Q1" in document.source_url
    assert ".S1.S1.B1GQ._Z._Z._Z." in request_url(GDP_G20, _AS_OF)
    assert ".S1.S1.P6+P7._Z._Z._Z." in request_url(OECD_TRADE_VOLUME, _AS_OF)
    assert document.metadata["point_in_time_guaranteed"] is False
    rows = parse_macro_document(document)
    assert len(rows) == len(raw) == 432
    assert {row.metric for row in rows} == {
        "real_household_consumption_qoq",
        "real_household_consumption_yoy",
    }
    assert all(row.frequency == "quarterly" and row.unit == "percent" for row in rows)
    assert all(
        row.receipt and row.receipt.body_sha256 == sha256(document.payload).hexdigest()
        for row in rows
    )
    assert all(row.receipt and row.receipt.received_at == _RECEIVED for row in rows)
    assert not any(row.area_id == "CN" for row in rows)
    assert not any(row.area_id == "MX" and row.period_start == date(2024, 7, 1) for row in rows)
    [estimated] = [row for row in rows if row.status == "missing"]
    assert estimated.value is None
    assert estimated.area_id == "DE"
    assert "source-estimated value excluded" in estimated.definition
    assert "households and NPISH" in estimated.definition
    assert "not annualized" in estimated.definition
    assert all("21-country edition" in row.definition for row in rows if row.area_id == "EA")


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ("sector", "identity"),
        ("expenditure", "identity"),
        ("status", "status"),
        ("annualized", "requested dimensions"),
        ("duplicate", "duplicate"),
        ("history", "incomplete earlier quarterly history"),
    ],
)
def test_household_native_owner_rejects_wrong_coordinate_or_incomplete_history(change, message):
    rows = _rows()
    if change == "sector":
        rows[0]["SECTOR"] = "S1"
    elif change == "expenditure":
        rows[0]["EXPENDITURE"] = "_Z"
    elif change == "status":
        rows[0]["OBS_STATUS"] = "B"
    elif change == "annualized":
        rows[0]["TRANSFORMATION"] = "G1A"
    elif change == "duplicate":
        rows.append(rows[0])
    elif change == "history":
        rows.pop(0)
    with pytest.raises(ValueError, match=message):
        _accept(rows)
