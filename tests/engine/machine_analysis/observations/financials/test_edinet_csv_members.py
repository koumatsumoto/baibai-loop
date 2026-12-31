"""Physical CSV members are evidence; damaged members fail the whole filing."""

import struct
import zipfile
import zlib
from contextlib import closing
from datetime import date, timedelta
from io import BytesIO, StringIO
from pathlib import Path

import pytest
from tests.helpers.edinet_metrics import FakeEDINETMetricReader, _edinet_csv_zip, _edinet_document

from baibai_engine.data_collection.providers.edinet.models import EDINETProviderError
from baibai_engine.machine_analysis.observations.financials.edinet_metrics.csv import (
    parse_csv_zip_metric_record,
    read_csv_zip_rows,
)
from baibai_engine.machine_analysis.observations.financials.edinet_metrics.service import (
    extract_edinet_metrics_command,
)
from baibai_engine.machine_analysis.observations.financials.edinet_metrics.store import (
    read_edinet_metric_baseline,
    read_edinet_metrics,
)
from baibai_engine.storage.sqlite.source_cache.schema import open_connection

FIXTURE = Path(__file__).parents[4] / "fixtures" / "edinet" / "S100YKPM.tsv"
MEMBER = "XBRL_TO_CSV/annual.CSV"
OCF = "jppfs_cor:NetCashProvidedByUsedInOperatingActivities"


def _archive(members, compression=zipfile.ZIP_DEFLATED):
    buffer = BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=compression) as archive:
        for name, content in members:
            archive.writestr(name, content)
    return buffer.getvalue()


def _csv(value):
    return value.encode("utf-16-le")


def _record(data):
    return parse_csv_zip_metric_record(
        ticker="8769",
        doc_id="S100YKPM",
        doc_type_code="120",
        period_start=date(2025, 4, 1),
        period_end=date(2026, 3, 31),
        content=data,
    )


def _ocf_values(data):
    return [
        int(row["値"])
        for row in read_csv_zip_rows(data)
        if row["要素ID"] == OCF and row["コンテキストID"] == "CurrentYearDuration"
    ]


@pytest.mark.parametrize("reverse", [False, True])
def test_same_name_members_retain_conflicting_actual_facts(reverse):
    original = FIXTURE.read_text()
    assert original.count('"1926622000"') == 1
    conflicting = original.replace('"1926622000"', '"0"')
    variants = [original, conflicting]
    expected = [1_926_622_000, 0]
    if reverse:
        variants.reverse()
        expected.reverse()
    for text, amount in zip(variants, expected, strict=True):
        single = _record(_archive([(MEMBER, _csv(text))]))
        assert (single.ocf_ttm, single.capex_ttm, single.fcf_ttm) == (
            amount,
            723_287_000,
            amount - 723_287_000,
        )

    with pytest.warns(UserWarning, match="Duplicate name"):
        archive = _archive([(MEMBER, _csv(text)) for text in variants])
    distinct = _archive([(MEMBER, _csv(variants[0])), ("XBRL_TO_CSV/other.csv", _csv(variants[1]))])
    assert _ocf_values(archive) == expected
    record = _record(archive)
    assert record == _record(distinct)
    assert (record.ocf_ttm, record.capex_ttm, record.fcf_ttm) == (None, 723_287_000, None)


def test_identical_physical_members_keep_rows_without_inventing_conflict():
    body = _csv(FIXTURE.read_text())
    single = _archive([(MEMBER, body)])
    with pytest.warns(UserWarning, match="Duplicate name"):
        repeated = _archive([(MEMBER, body), (MEMBER, body), ("README.txt", b"ignored")])
    assert read_csv_zip_rows(repeated) == read_csv_zip_rows(single) * 2
    assert _record(repeated) == _record(single)


def _damage_member(data, *, member_index=0, invalid_deflate=False):
    with zipfile.ZipFile(BytesIO(data)) as archive:
        info = archive.infolist()[member_index]
    filename_length, extra_length = struct.unpack_from("<HH", data, info.header_offset + 26)
    start = info.header_offset + 30 + filename_length + extra_length
    damaged = bytearray(data)
    if invalid_deflate:
        # Reserved raw-DEFLATE block type 3, with the local and central ZIP headers unchanged.
        damaged[start] = (damaged[start] & ~0x06) | 0x06
    else:
        # ZIP_STORED payload changed without replacing its CRC.
        damaged[start] ^= 1
    return bytes(damaged)


def _damaged_archive(invalid_deflate):
    compression = zipfile.ZIP_DEFLATED if invalid_deflate else zipfile.ZIP_STORED
    body = _csv(FIXTURE.read_text())
    raw = _archive([(MEMBER, body), ("XBRL_TO_CSV/second.csv", body)], compression)
    return _damage_member(raw, member_index=1, invalid_deflate=invalid_deflate)


@pytest.mark.parametrize("invalid_deflate", [False, True])
def test_member_read_error_is_a_filing_parse_failure(invalid_deflate):
    damaged = _damaged_archive(invalid_deflate)
    expected = zlib.error if invalid_deflate else zipfile.BadZipFile
    with zipfile.ZipFile(BytesIO(damaged)) as archive:
        first, second = archive.infolist()
        assert archive.read(first) == _csv(FIXTURE.read_text())
        with pytest.raises(expected):
            archive.read(second)
    with pytest.raises(EDINETProviderError, match=r"^zip_invalid$") as error:
        read_csv_zip_rows(damaged)
    assert isinstance(error.value.__cause__, expected)


def test_non_csv_damage_is_not_inspected_and_csv_validation_still_applies():
    content = _csv(FIXTURE.read_text())
    valid = _archive([(MEMBER, content)])
    mixed = _archive([(MEMBER, content), ("README.txt", b"ignored")], zipfile.ZIP_STORED)
    assert read_csv_zip_rows(_damage_member(mixed, member_index=1)) == read_csv_zip_rows(valid)
    with pytest.raises(EDINETProviderError, match="missing or duplicate native headers"):
        read_csv_zip_rows(_archive([(MEMBER, _csv("not a native EDINET header"))]))
    with pytest.raises(EDINETProviderError, match=r"^csv_parse_failed$"):
        read_csv_zip_rows(_archive([(MEMBER, b"\xff")]))


@pytest.mark.parametrize("invalid_deflate", [False, True])
def test_corrupt_member_uses_existing_failed_attempt_boundary(tmp_path, invalid_deflate):
    path = tmp_path / "market.sqlite"
    day = date(2026, 4, 24)
    prior_day = day - timedelta(days=1)
    prior_doc = _edinet_document(ticker="96820", doc_id="S100GOOD")
    prior_reader = FakeEDINETMetricReader(
        documents=[prior_doc],
        zip_by_doc_id={"S100GOOD": _edinet_csv_zip()},
    )
    assert (
        extract_edinet_metrics_command(
            asof_date=prior_day,
            lookback_days=0,
            reader=prior_reader,
            sqlite_path=path,
            stdout=StringIO(),
        )
        == 0
    )
    prior = read_edinet_metric_baseline(path, prior_day)
    assert prior is not None
    reader = FakeEDINETMetricReader(
        documents=[
            _edinet_document(ticker="72030", doc_id="S100BAD"),
            _edinet_document(ticker="96820", doc_id="S100NEW"),
        ],
        zip_by_doc_id={"S100BAD": _damaged_archive(invalid_deflate), "S100NEW": _edinet_csv_zip()},
    )
    log = StringIO()
    assert (
        extract_edinet_metrics_command(
            asof_date=day,
            lookback_days=0,
            reader=reader,
            sqlite_path=path,
            stdout=log,
        )
        == 1
    )
    assert reader.read_calls == ["S100BAD", "S100NEW"]
    assert "hard_failures=1" in log.getvalue()
    assert "output=not-written" in log.getvalue()
    with closing(open_connection(path)) as conn:
        assert conn.execute(
            "SELECT status, record_count FROM source_coverage "
            "WHERE source = 'edinet_metrics' AND coverage_key = ?",
            (day.isoformat(),),
        ).fetchone() == ("failed", 0)
    assert read_edinet_metrics(path, day) is None
    assert read_edinet_metric_baseline(path, day) == prior
