"""Bounded OECD employment original: observed vs estimate, no World or daily acquisition."""

import csv
import io
import json
from dataclasses import replace
from datetime import UTC, date, datetime
from hashlib import sha256
from unittest.mock import Mock

import pytest

from baibai_engine.data_collection.acquisition.policy import acquisition_groups, selected_sources
from baibai_engine.data_collection.catalog import require_source
from baibai_engine.data_collection.providers import world_oecd_employment_rate
from baibai_engine.data_collection.providers.world_oecd_employment_rate import (
    MAX_BYTES,
    SOURCE_ID,
    SOURCE_URL,
    WorldOecdEmploymentRateSource,
    accepted_document,
    read_employment_document,
    read_employment_edition,
)
from baibai_engine.data_collection.transport.context import IndicatorsProviderError
from baibai_jobs.acquisition import economic_cli
from baibai_jobs.acquisition.economic_cli import main

_RECEIVED = datetime(2027, 1, 2, 15, 55, tzinfo=UTC)
_HEADER = [
    "STRUCTURE",
    "STRUCTURE_ID",
    "STRUCTURE_NAME",
    "ACTION",
    "REF_AREA",
    "Reference area",
    "MEASURE",
    "Measure",
    "UNIT_MEASURE",
    "Unit of measure",
    "TRANSFORMATION",
    "Transformation",
    "ADJUSTMENT",
    "Adjustment",
    "SEX",
    "Sex",
    "AGE",
    "Age",
    "ACTIVITY",
    "Economic activity",
    "FREQ",
    "Frequency of observation",
    "TIME_PERIOD",
    "Time period",
    "OBS_VALUE",
    "Observation value",
    "BASE_PER",
    "Base period",
    "OBS_STATUS",
    "Observation status",
    "UNIT_MULT",
    "Unit multiplier",
    "DECIMALS",
    "Decimals",
]


def _fixture():
    # Synthetic rows, not historical source values.
    return [
        [
            "DATAFLOW",
            "OECD.SDD.TPS:DSD_LFS@DF_IALFS_EMP_WAP_Q(1.0)",
            "Employment rate",
            "I",
            country,
            name,
            "EMP_WAP",
            "Employment rate",
            "PT_WAP_SUB",
            "Percentage of working age population in the same subgroup",
            "_Z",
            "Not applicable",
            "Y",
            "Calendar and seasonally adjusted",
            "_T",
            "Total",
            "Y15T64",
            "From 15 to 64 years",
            "_Z",
            "Not applicable",
            "Q",
            "Quarterly",
            f"{year}-Q{quarter}",
            "",
            "71.12345",
            "",
            "",
            "",
            "E" if country == "DEU" else "A",
            "Estimated value" if country == "DEU" else "Normal value",
            "0",
            "Units",
            "1",
            "One",
        ]
        for country, name in (("DEU", "Germany"), ("KOR", "Korea"), ("CAN", "Canada"))
        for year in range(2021, 2027)
        for quarter in range(1, 5)
        if (2021, 3) <= (year, quarter) <= (2026, 3)
    ]


def _body(rows=None, header=None):
    stream = io.StringIO(newline="")
    writer = csv.writer(stream)
    writer.writerow(_HEADER if header is None else header)
    writer.writerows(_fixture() if rows is None else rows)
    return stream.getvalue().encode()


def test_employment_complete_scope_and_estimated_values():
    body = _body()
    document = accepted_document(body, received_at=_RECEIVED)
    result = read_employment_document(document)
    assert len(result) == 63
    assert document.payload == body
    assert document.metadata["source_published_at"] is None
    assert document.metadata["native_conf_status_returned"] is False
    assert document.metadata["native_break_attribute_returned"] is False
    assert document.metadata["point_in_time_guaranteed"] is False
    assert sum(row.native_status == "A" for row in result) == 42
    assert sum(row.native_status == "E" for row in result) == 21
    assert all(row.usable_value is None for row in result if row.countryiso3code == "DEU")
    assert all(
        str(row.usable_value) == "71.12345" for row in result if row.countryiso3code != "DEU"
    )
    assert all(str(row.native_value) == "71.12345" for row in result)
    with pytest.raises(ValueError, match="request scope"):
        read_employment_edition(body, url=SOURCE_URL.replace("2021-Q3", "2021-Q4"))
    with pytest.raises(ValueError, match="receipt metadata"):
        read_employment_document(
            replace(document, metadata={**document.metadata, "native_conf_status_returned": True})
        )
    with pytest.raises(ValueError, match="receipt clock"):
        accepted_document(body, received_at=datetime(2026, 9, 29, tzinfo=UTC))


@pytest.mark.parametrize(
    "case", ["duplicate", "missing", "area", "unit", "status", "value", "field"]
)
def test_employment_fails_closed_on_changed_coordinate_or_definition(case):
    rows = _fixture()
    header = _HEADER.copy()
    if case == "duplicate":
        rows[-1] = rows[0]
    elif case == "missing":
        rows.pop()
    elif case == "field":
        header[header.index("Decimals")] = "CONF_STATUS"
    else:
        field, value = {
            "area": ("REF_AREA", "USA"),
            "unit": ("UNIT_MEASURE", "PT_LF_SUB"),
            "status": ("OBS_STATUS", "P"),
            "value": ("OBS_VALUE", "101"),
        }[case]
        rows[0][header.index(field)] = value
    with pytest.raises(ValueError, match="OECD employment"):
        read_employment_edition(_body(rows, header), url=SOURCE_URL)


def test_explicit_research_source_is_not_in_world_or_daily(monkeypatch):
    source = require_source(SOURCE_ID)
    assert source.frequency == "quarterly"
    assert source.acquisition == "on_demand"
    assert SOURCE_ID not in selected_sources("world")
    assert SOURCE_ID not in acquisition_groups()
    with pytest.raises(ValueError, match="selected acquisition group"):
        selected_sources("world", SOURCE_ID)
    fetched = Mock(return_value=_body())
    monkeypatch.setattr(world_oecd_employment_rate, "fetch_bytes", fetched)
    session = Mock()
    provider = WorldOecdEmploymentRateSource()
    with pytest.raises(IndicatorsProviderError, match="later than requested end"):
        provider.fetch_document(source, end=date(2026, 6, 30), session=session)
    fetched.assert_not_called()
    actual = provider.fetch_document(source, end=date(2026, 9, 30), session=session)
    fetched.assert_called_once_with(
        session,
        SOURCE_URL,
        params=None,
        max_bytes=MAX_BYTES,
        context=None,
        allow_redirects=False,
    )
    assert actual.payload == fetched.return_value


def test_offline_employment_intake_and_read_do_not_acquire_or_mutate(tmp_path, monkeypatch, capsys):
    def unexpected(*args, **kwargs):
        raise AssertionError("offline intake or read attempted acquisition")

    monkeypatch.setattr(economic_cli, "load_project_env", unexpected)
    monkeypatch.setattr(world_oecd_employment_rate, "fetch_bytes", unexpected)
    raw = tmp_path / "original.csv"
    original = _body()
    raw.write_bytes(original)
    digest = sha256(original).hexdigest()
    clock = "2027-01-02T15:55:22.123456789Z"
    packet = tmp_path / "new-packet"

    args = [
        "accept-oecd-employment-rate",
        "--raw",
        str(raw),
        "--raw-sha256",
        digest,
        "--source-url",
        SOURCE_URL,
        "--received-at",
        clock,
        "--output-dir",
        str(packet),
    ]
    assert main(args) == 0
    outcome = json.loads(capsys.readouterr().out)
    db = packet / "receipts.sqlite"
    previous = db.read_bytes()
    assert outcome == json.loads((packet / "result.json").read_text())
    assert outcome["scope"] == "source_only_oecd_employment_rate_receipt"
    assert outcome["body_sha256"] == digest
    assert outcome["original_received_at"] == clock
    assert outcome["native_fetched_at"] == "2027-01-02T15:55:22.123456+00:00"
    assert outcome["receipt_db_sha256"] == sha256(previous).hexdigest()
    assert [
        outcome[name]
        for name in (
            "documents",
            "records",
            "runs",
            "record_confirmations",
            "collection_confirmations",
        )
    ] == [1, 0, 0, 0, 0]
    assert {item.name for item in packet.iterdir()} == {"receipts.sqlite", "result.json"}
    assert raw.read_bytes() == original
    read = ["read", SOURCE_ID, "--db", str(db), "--latest-retained", "--cutoff"]
    assert main([*read, "2027-01-02T15:55:21Z"]) == 1
    assert "no retained OECD employment source receipt" in capsys.readouterr().err
    assert main([*read, clock]) == 0
    retained = json.loads(capsys.readouterr().out)
    assert retained["scope"] == "retained_native_oecd_employment_rate"
    assert retained["body_sha256"] == digest
    assert retained["source_url"] == SOURCE_URL
    assert len(retained["rows"]) == 63
    assert sum(row["value"] is not None for row in retained["rows"]) == 42
    assert all(
        row["native_value"] == "71.12345" and row["value_status"] == "estimated"
        for row in retained["rows"]
        if row["native_status"] == "E"
    )
    assert db.read_bytes() == previous
