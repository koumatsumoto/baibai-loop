"""Quarterly OECD chain-linked goods/services export and import growth, not trade values."""

import csv
import io
from datetime import UTC, date, datetime

import pytest

from baibai_engine.data_collection.providers import world_macro
from baibai_engine.data_collection.providers.world_macro_document import (
    FIRST_DAY,
    GDP_G20,
    OECD_LONG_HISTORY_START,
    OECD_TRADE_VOLUME,
    SOURCES,
    request_url,
)
from baibai_engine.machine_analysis.observations.world_economy.macro import parse_macro_document

AS_OF = date(2024, 10, 1)
RECEIVED = datetime(2024, 10, 1, tzinfo=UTC)
FIXED = {
    "STRUCTURE": "DATAFLOW",
    "STRUCTURE_ID": SOURCES[OECD_TRADE_VOLUME].edition,
    "ACTION": "I",
    "FREQ": "Q",
    "ADJUSTMENT": "Y",
    "SECTOR": "S1",
    "COUNTERPART_SECTOR": "S1",
    "INSTR_ASSET": "_Z",
    "ACTIVITY": "_Z",
    "EXPENDITURE": "_Z",
    "UNIT_MEASURE": "PC",
    "PRICE_BASE": "L",
    "TABLE_IDENTIFIER": "T0102",
    "UNIT_MULT": "0",
    "CURRENCY": "_Z",
    "CONF_STATUS": "F",
}


def _rows():
    return [
        FIXED
        | {
            "REF_AREA": area,
            "TRANSACTION": transaction,
            "TRANSFORMATION": transform,
            "TIME_PERIOD": quarter,
            "OBS_VALUE": "-1.25" if transaction == "P6" else "2.5",
            "OBS_STATUS": "P" if area == "USA" else "A",
        }
        for quarter, areas in (
            ("2024-Q1", ("JPN", "USA", "IND", "IDN", "DEU", "MEX")),
            ("2024-Q2", ("JPN", "USA", "IND", "IDN", "CHN")),
        )
        for area in areas
        for transaction in ("P6", "P7")
        for transform in ("G1", "GY")
    ]


def _accept(rows, *, history_start=FIRST_DAY):
    output = io.StringIO()
    writer = csv.DictWriter(output, list(rows[0]))
    writer.writeheader()
    writer.writerows(rows)
    return world_macro.accepted_document(
        OECD_TRADE_VOLUME,
        output.getvalue().encode(),
        url=request_url(OECD_TRADE_VOLUME, AS_OF, history_start=history_start),
        received_at=RECEIVED,
        completed_through=AS_OF,
    )


def test_trade_volume_is_a_separate_bounded_edition_with_no_filled_latest_or_new_geography():
    received = _accept(_rows())
    assert ".S1.S1.P6+P7._Z._Z._Z.PC.L.G1+GY.T0102?" in received.source_url
    assert "+CHN+" in received.source_url
    assert "endPeriod=2024-Q3" in received.source_url
    assert ".S1.S1.B1GQ." in request_url(GDP_G20, AS_OF)
    assert received.metadata["completed_through"] == "2024-09-30"
    rows = parse_macro_document(received)
    assert len(rows) == 44
    assert {row.metric for row in rows} == {
        "real_exports_qoq",
        "real_exports_yoy",
        "real_imports_qoq",
        "real_imports_yoy",
    }
    assert all(row.frequency == "quarterly" and row.unit == "percent" for row in rows)
    assert all(row.receipt and row.receipt.source_id == OECD_TRADE_VOLUME for row in rows)
    assert all(row.receipt and row.receipt.released_at is None for row in rows)
    assert all(row.period_start < date(2024, 7, 1) for row in rows)
    assert not any(row.area_id == "CN" and row.period_start == date(2024, 1, 1) for row in rows)
    assert not any(row.area_id == "MX" and row.period_start == date(2024, 4, 1) for row in rows)
    by_key = {(row.area_id, row.metric, row.period_start): row for row in rows}
    exports = by_key["US", "real_exports_qoq", date(2024, 1, 1)]
    imports = by_key["US", "real_imports_yoy", date(2024, 1, 1)]
    assert exports.value == -1.25
    assert "not annualized" in exports.definition
    assert imports.value == 2.5
    assert "source observation status P" in imports.definition


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ("transaction", "identity"),
        ("unsupported_status", "status"),
        ("duplicate", "duplicate"),
        ("history", "incomplete earlier quarterly history"),
        ("pilot", "four comparable core"),
    ],
)
def test_trade_owner_rejects_wrong_dimension_status_duplicate_or_truncated_edition(change, message):
    rows = _rows()
    if change == "transaction":
        rows[0]["TRANSACTION"] = "B1GQ"
    elif change == "unsupported_status":
        rows[0]["OBS_STATUS"] = "B"
    elif change == "duplicate":
        rows.append(rows[0])
    elif change == "history":
        rows = [
            row
            for row in rows
            if not (
                row["REF_AREA"] == "MEX"
                and row["TRANSACTION"] == "P6"
                and row["TRANSFORMATION"] == "G1"
            )
        ]
    elif change == "pilot":
        rows = [
            row
            for row in rows
            if not (row["TIME_PERIOD"] == "2024-Q2" and row["REF_AREA"] in {"USA", "IND"})
        ]
    with pytest.raises(ValueError, match=message):
        _accept(rows)


def test_long_trade_edition_preserves_estimates_only_as_missing():
    short_rows = _rows()
    earlier_rows = [
        row | {"TIME_PERIOD": f"{year}-Q{quarter}"}
        for year in range(2017, 2024)
        for quarter in range(1, 5)
        for row in short_rows
        if row["TIME_PERIOD"] == "2024-Q1"
    ]
    earlier_rows[0]["OBS_STATUS"] = "E"
    old = _accept(short_rows)
    long = _accept(earlier_rows + short_rows, history_start=OECD_LONG_HISTORY_START)
    assert long.source_url == request_url(OECD_TRADE_VOLUME, AS_OF)
    assert long.metadata["first_period"] == "2017-01-01"
    assert old.metadata["first_period"] == "2024-01-01"
    rows = parse_macro_document(long)
    [estimated] = [row for row in rows if row.status == "missing"]
    assert estimated.period_start == OECD_LONG_HISTORY_START
    assert estimated.metric == "real_exports_qoq"
    assert estimated.value is None
    assert "source-estimated value" in estimated.definition
    assert estimated.definition.endswith("source observation status E")
    assert estimated.receipt is not None
    assert estimated.receipt.source_url == long.source_url
    with pytest.raises(ValueError, match="four comparable core"):
        _accept(short_rows, history_start=OECD_LONG_HISTORY_START)
    with pytest.raises(ValueError, match="outside the requested history"):
        _accept(earlier_rows + short_rows)
