"""World macro acquisition retains one native original; observations keep definitions."""

from __future__ import annotations

import csv
import io
import zipfile
from contextlib import closing
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256

import pytest

from baibai_engine.data_collection.catalog import SourceDefinition
from baibai_engine.data_collection.providers import world_macro
from baibai_engine.data_collection.providers.world_macro_document import (
    BIS_CPI,
    BIS_RATE,
    FIRST_DAY,
    GDP_EXTRA,
    GDP_G20,
    OECD_LONG_HISTORY_START,
    SOURCES,
    read_bis_monthly_history,
    read_macro_rows,
    request_url,
)
from baibai_engine.data_collection.receipts.native_sources.documents import (
    read_documents,
    store_document,
)
from baibai_engine.data_collection.receipts.native_sources.store import initialize_database
from baibai_engine.data_collection.transport.context import IndicatorsProviderError
from baibai_engine.machine_analysis.observations.world_economy.macro import parse_macro_document

_RECEIVED = datetime(2027, 1, 2, 6, 52, tzinfo=UTC)


def _csv(header, rows):
    stream = io.StringIO(newline="")
    writer = csv.writer(stream)
    writer.writerow(header)
    writer.writerows(rows)
    return stream.getvalue().encode()


def _zip(member, content):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(member, content)
    return stream.getvalue()


_GDP_FIXED = {
    "STRUCTURE": "DATAFLOW",
    "STRUCTURE_ID": SOURCES[GDP_EXTRA].edition,
    "ACTION": "I",
    "FREQ": "Q",
    "ADJUSTMENT": "Y",
    "SECTOR": "S1",
    "COUNTERPART_SECTOR": "S1",
    "TRANSACTION": "B1GQ",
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
_GDP_FIELDS = [*_GDP_FIXED, "REF_AREA", "TRANSFORMATION", "TIME_PERIOD", "OBS_VALUE", "OBS_STATUS"]


def _gdp(
    *,
    change=None,
    remove=None,
    duplicate=False,
    source_id=GDP_EXTRA,
    periods=("2024-Q1", "2024-Q2"),
    areas=("CHE", "IRL", "NLD"),
):
    rows = [
        {
            **_GDP_FIXED,
            "STRUCTURE_ID": SOURCES[source_id].edition,
            "REF_AREA": area,
            "TRANSFORMATION": metric,
            "TIME_PERIOD": period,
            "OBS_VALUE": value,
            "OBS_STATUS": "P" if metric == "GY" else "A",
        }
        for period in periods
        for area in areas
        for metric, value in (("G1", "-0.4"), ("GY", "1.7"))
    ]
    if change:
        rows[0].update(change)
    if remove is not None:
        rows.pop(remove)
    if duplicate:
        rows.append(rows[0])
    return _csv(_GDP_FIELDS, [[row[field] for field in _GDP_FIELDS] for row in rows])


def _accept(source_id, body, end, *, history_start=None):
    return world_macro.accepted_document(
        source_id,
        body,
        url=request_url(source_id, end, history_start=history_start),
        received_at=_RECEIVED,
        completed_through=end,
    )


def test_g20_long_history_receipt_and_prior_range_are_both_native():
    areas = (
        "AUS",
        "BRA",
        "CAN",
        "CHN",
        "DEU",
        "FRA",
        "GBR",
        "IDN",
        "IND",
        "ITA",
        "JPN",
        "KOR",
        "MEX",
        "SAU",
        "USA",
        "ZAF",
        "EA",
    )
    end = date(2024, 7, 1)
    prior_body = _gdp(source_id=GDP_G20, areas=areas)
    long_periods = (
        *(f"{year}-Q{quarter}" for year in range(2017, 2024) for quarter in range(1, 5)),
        "2024-Q1",
        "2024-Q2",
    )
    long_body = _gdp(source_id=GDP_G20, areas=areas, periods=long_periods)
    prior = _accept(GDP_G20, prior_body, end, history_start=FIRST_DAY)
    latest = _accept(GDP_G20, long_body, end)
    assert "startPeriod=2024-Q1" in prior.source_url
    assert "startPeriod=2017-Q1" in latest.source_url
    assert latest.metadata["first_period"] == OECD_LONG_HISTORY_START.isoformat()
    old_rows = parse_macro_document(prior)
    long_rows = parse_macro_document(latest)
    assert len(old_rows) == 17 * 5
    assert len(long_rows) == 17 * (30 * 3 - 1)
    assert min(row.period_start for row in long_rows) == OECD_LONG_HISTORY_START
    assert all(row.receipt.source_url == latest.source_url for row in long_rows)
    with pytest.raises(ValueError, match="incomplete earlier quarterly history"):
        _accept(GDP_G20, prior_body, end)
    with pytest.raises(ValueError, match="outside the requested history"):
        _accept(GDP_G20, long_body, end, history_start=FIRST_DAY)
    with pytest.raises(ValueError, match="receipt identity"):
        parse_macro_document(
            replace(latest, source_url=latest.source_url.replace("2017-Q1", "2018-Q1"))
        )


def test_gdp_one_document_and_exact_receipt_dedup(tmp_path, monkeypatch):
    body = _gdp()
    calls = []

    def fetch(session, url, **kwargs):
        calls.append((url, kwargs))
        return body

    monkeypatch.setattr(world_macro, "fetch_bytes", fetch)
    definition = SourceDefinition(
        GDP_EXTRA, "world_macro", SOURCES[GDP_EXTRA].url, "quarterly", acquisition="on_demand"
    )
    end = date(2024, 7, 1)
    doc = world_macro.WorldMacroSource().fetch_document(definition, end=end, session=object())
    assert len(calls) == 1
    assert calls[0][0] == request_url(GDP_EXTRA, end)
    assert calls[0][1]["allow_redirects"] is False
    assert doc.payload == body
    next_day = _accept(GDP_EXTRA, body, end + timedelta(days=1))
    with closing(initialize_database(tmp_path / "indicators.sqlite")) as conn:
        with conn:
            assert store_document(conn, doc)
            assert not store_document(conn, next_day)
        [held] = list(read_documents(conn, GDP_EXTRA))
    observations = parse_macro_document(held)
    assert len(observations) == 15
    quarter = [
        row for row in observations if row.area_id == "IE" and row.period_end == date(2024, 6, 30)
    ]
    assert {row.metric: row.value for row in quarter} == {
        "real_gdp_qoq": -0.4,
        "real_gdp_yoy": 1.7,
        "real_gdp_acceleration_pp": 0.0,
    }
    assert all(row.receipt.body_sha256 == sha256(body).hexdigest() for row in quarter)
    assert "not annualized" in next(
        row.definition for row in quarter if row.metric == "real_gdp_qoq"
    )
    assert "source observation status P" in next(
        row.definition for row in quarter if row.metric == "real_gdp_yoy"
    )
    assert held.metadata["point_in_time_guaranteed"] is False
    with pytest.raises(ValueError, match="receipt identity"):
        parse_macro_document(replace(held, source_url="https://example.invalid/other"))
    with pytest.raises(IndicatorsProviderError, match="mismatched"):
        world_macro.WorldMacroSource().fetch_document(
            replace(definition, source_url="https://example.invalid"), end=end, session=object()
        )
    assert len(calls) == 1


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"change": {"ADJUSTMENT": "N"}}, "adjustment"),
        ({"change": {"TRANSFORMATION": "G1A"}}, "requested dimensions"),
        ({"change": {"CONF_STATUS": "C"}}, "reuse status"),
        ({"change": {"TIME_PERIOD": "2024-Q3"}}, "future quarter"),
        ({"remove": 0}, "incomplete earlier"),
        ({"duplicate": True}, "duplicate"),
    ],
)
def test_gdp_wrong_definition_or_truncated_history_rejected(kwargs, message):
    with pytest.raises(ValueError, match=message):
        _accept(GDP_EXTRA, _gdp(**kwargs), date(2024, 7, 1))


_CPI_FIELDS = [
    "STRUCTURE",
    "STRUCTURE_ID",
    "ACTION",
    "FREQ:Frequency",
    "REF_AREA:Reference area",
    "UNIT_MEASURE:Unit of measure",
    "TIME_PERIOD:Time period or range",
    "OBS_VALUE:Observation Value",
    "UNIT_MULT:Unit Multiplier",
    "OBS_CONF:Observation confidentiality",
    "OBS_STATUS:Observation Status",
]


def test_cpi_monthly_year_on_year_and_explicit_missing():
    fixed = [
        "dataflow",
        SOURCES[BIS_CPI].edition + ": Consumer prices statistics",
        "I",
        "M: Monthly",
    ]
    body = _zip(
        "WS_LONG_CPI_csv_flat.csv",
        _csv(
            _CPI_FIELDS,
            [
                [
                    *fixed,
                    "US: United States",
                    "771: Year-on-year changes, in per cent",
                    "2026-10",
                    "NaN",
                    "0: Units",
                    "F: Free",
                    "M: Missing value; data cannot exist",
                ],
                [
                    *fixed,
                    "JP: Japan",
                    "771: Year-on-year changes, in per cent",
                    "2021-12",
                    "0.5",
                    "0: Units",
                    "F: Free",
                    "A: Normal value",
                ],
                [
                    *fixed,
                    "JP: Japan",
                    "771: Year-on-year changes, in per cent",
                    "2026-11",
                    "0",
                    "0: Units",
                    "F: Free",
                    "A: Normal value",
                ],
                [
                    *fixed,
                    "JP: Japan",
                    "628: Index, 2010 = 100",
                    "2026-11",
                    "120",
                    "0: Units",
                    "F: Free",
                    "A: Normal value",
                ],
            ],
        ),
    )
    doc = _accept(BIS_CPI, body, date(2027, 1, 2))
    observations = parse_macro_document(doc)
    assert [(row.area_id, row.value, row.status) for row in observations] == [
        ("JP", 0, "observed"),
        ("US", None, "missing"),
    ]
    assert all(
        row.metric == "headline_cpi_yoy" and row.frequency == "monthly" for row in observations
    )
    assert doc.metadata["completed_through"] == "2026-11-30"
    assert _accept(BIS_CPI, body, date(2027, 1, 1)).metadata == doc.metadata
    history, unreturned = read_bis_monthly_history(
        BIS_CPI, body, area_id="JP", start=date(2021, 12, 1), end=date(2026, 11, 30)
    )
    assert [(row.period_start, row.value, row.native_status) for row in history] == [
        (date(2021, 12, 1), 0.5, "A"),
        (date(2026, 11, 1), 0, "A"),
    ]
    assert len(unreturned) == 58
    assert unreturned[0] == date(2022, 1, 1)
    assert unreturned[-1] == date(2026, 10, 1)
    missing, unreturned = read_bis_monthly_history(
        BIS_CPI, body, area_id="US", start=date(2026, 10, 1), end=date(2026, 11, 30)
    )
    assert len(missing) == 1
    assert missing[0].value is None
    assert missing[0].native_status == "M"
    assert unreturned == (date(2026, 11, 1),)
    with pytest.raises(ValueError, match="sixty complete calendar months"):
        read_bis_monthly_history(
            BIS_CPI, body, area_id="JP", start=date(2021, 11, 1), end=date(2026, 11, 30)
        )


_RATE_FIELDS = [
    "FREQ",
    "Frequency",
    "REF_AREA",
    "Reference area",
    "TIME_FORMAT",
    "Time Format",
    "COMPILATION",
    "DECIMALS",
    "Decimals",
    "SOURCE_REF",
    "SUPP_INFO_BREAKS",
    "TITLE",
    "Series",
    "2026-11",
    "2026-12-18",
    "2026-12-21",
]


def _rate_row(area, *, freq="D", values=("", "1.25", "1.5"), series=None):
    period = "Daily" if freq == "D" else "Monthly"
    return [
        freq,
        period,
        area,
        area,
        "",
        "",
        "Overnight target guidance",
        "4",
        "Four",
        "Central bank authority",
        "Instrument changed",
        f"Central bank policy rates - {area} - {period} - End of period",
        series or f"{freq}:{area}",
        *values,
    ]


def test_policy_rate_daily_as_reported_never_monthly_or_proxy():
    body = _zip(
        "WS_CBPOL_csv_col.csv",
        _csv(
            _RATE_FIELDS,
            [
                _rate_row("JP"),
                _rate_row("US", values=("", "0", "NaN")),
                _rate_row("JP", freq="M", values=("1.25", "", "")),
                _rate_row("SG", values=("", "2", "3")),
            ],
        ),
    )
    observations = parse_macro_document(_accept(BIS_RATE, body, date(2027, 1, 2)))
    rate_values = [row for row in observations if row.metric == "policy_rate"]
    assert [(row.area_id, row.period_start, row.value) for row in rate_values] == [
        ("JP", date(2026, 12, 18), 1.25),
        ("JP", date(2026, 12, 21), 1.5),
        ("US", date(2026, 12, 18), 0),
        ("US", date(2026, 12, 21), None),
    ]
    assert all(
        row.metric == "policy_rate"
        and row.frequency == "daily"
        and row.period_start == row.period_end
        for row in rate_values
    )
    assert "Overnight target guidance" in rate_values[0].definition
    assert rate_values[-1].status == "missing"
    [change] = [row for row in observations if row.metric == "policy_rate_change_bp"]
    assert change.value == 25
    assert change.period_start == date(2026, 12, 21)
    assert "2026-12-18" in change.definition
    wrong = _zip("WS_CBPOL_csv_col.csv", _csv(_RATE_FIELDS, [_rate_row("JP", series="D:US")]))
    with pytest.raises(ValueError, match="series identity"):
        read_macro_rows(BIS_RATE, wrong, completed_through=date(2027, 1, 2))


def test_policy_rate_monthly_history_reads_native_months_not_daily_fallback():
    fields = [*_RATE_FIELDS[:13], "2021-12", "2022-01", "2026-10", "2026-11", "2026-10-30"]
    body = _zip(
        "WS_CBPOL_csv_col.csv",
        _csv(
            fields,
            [
                _rate_row("JP", freq="M", values=("0", "NaN", "", "1.25", "")),
                _rate_row("JP", values=("", "", "", "", "1.5")),
                _rate_row("US", freq="M", values=("0.125", "", "", "4", "")),
            ],
        ),
    )
    history, unreturned = read_bis_monthly_history(
        BIS_RATE, body, area_id="JP", start=date(2021, 12, 1), end=date(2026, 11, 30)
    )
    assert [(row.period_start, row.period_end, row.value) for row in history] == [
        (date(2021, 12, 1), date(2021, 12, 31), 0),
        (date(2022, 1, 1), date(2022, 1, 31), None),
        (date(2026, 11, 1), date(2026, 11, 30), 1.25),
    ]
    assert history[1].native_status == "missing (native NaN)"
    assert all("actual monthly end-of-period value" in row.native_definition for row in history)
    assert len(unreturned) == 57
    assert date(2026, 10, 1) in unreturned
    daily = read_macro_rows(BIS_RATE, body, completed_through=date(2026, 12, 31))
    assert [(row.area_id, row.period_start, row.value) for row in daily] == [
        ("JP", date(2026, 10, 30), 1.5)
    ]
    assert "actual daily end-of-period value" in daily[0].native_definition
