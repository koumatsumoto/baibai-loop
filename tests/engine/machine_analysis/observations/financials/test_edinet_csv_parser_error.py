"""Native CSV parser failures use the existing per-filing owner, not a global limit."""

import csv
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from io import StringIO

import pytest
from tests.helpers.edinet_csv_zip import csv_archive
from tests.helpers.edinet_metrics import FakeEDINETMetricReader, _edinet_csv_zip, _edinet_document
from tests.helpers.edinet_native import native_edinet_store

from baibai_engine.data_collection.providers.edinet.archive_native import NativeArchive
from baibai_engine.data_collection.providers.edinet.models import (
    EDINETProviderError,
    EdinetResponse,
)
from baibai_engine.machine_analysis.observations.financials.edinet_cash_bridge import (
    SelectedEdinetResearchReader,
)
from baibai_engine.machine_analysis.observations.financials.edinet_metrics.csv import (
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

_HEADER = ("要素ID", "コンテキストID", "ユニットID", "値")
_TEXT = "jpcrp_cor:BusinessRisksTextBlock"


def _long_csv(size, *, header=False):
    text = StringIO()
    writer = csv.writer(text, delimiter="\t")
    if header:
        writer.writerow((*_HEADER, "A" * size))
        writer.writerow(("jppfs_cor:NetSales", "CurrentYearDuration", "JPY", "1000", ""))
    else:
        writer.writerow(_HEADER)
        writer.writerow(("jppfs_cor:NetSales", "CurrentYearDuration", "JPY", "1000"))
        writer.writerow((_TEXT, "CurrentYearDuration", "－", "あ" * size))
    return csv_archive(text.getvalue(), encoding="utf-16-le")


@pytest.mark.parametrize("header", [False, True])
def test_native_csv_error_is_filing_parse_failure_without_changing_limit(header):
    limit = csv.field_size_limit()
    # The exactly legal native boundary remains valid; no row/filter or global
    # csv limit change, including when a long value follows a useful amount.
    valid = read_csv_zip_rows(_long_csv(limit, header=header))
    assert valid[0]["値"] == "1000"
    if not header:
        assert valid[1]["値"] == "あ" * limit
    with pytest.raises(EDINETProviderError, match=r"^csv_parse_failed$") as caught:
        read_csv_zip_rows(_long_csv(limit + 1, header=header))
    assert isinstance(caught.value.__cause__, csv.Error)
    assert csv.field_size_limit() == limit


def test_parser_error_records_hard_failure_and_reads_later_issuer(tmp_path):
    path = tmp_path / "market.sqlite"
    day = date(2026, 4, 24)
    prior_day = day - timedelta(days=1)
    prior_reader = FakeEDINETMetricReader(
        documents=[_edinet_document(ticker="96820", doc_id="S100GOOD")],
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
        zip_by_doc_id={
            "S100BAD": _long_csv(csv.field_size_limit() + 1),
            "S100NEW": _edinet_csv_zip(),
        },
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
            "WHERE source='edinet_metrics' AND coverage_key=?",
            (day.isoformat(),),
        ).fetchone() == ("failed", 0)
    assert read_edinet_metrics(path, day) is None
    assert read_edinet_metric_baseline(path, day) == prior


def test_selected_fixed_research_caches_only_its_failed_parser_read(tmp_path, monkeypatch):
    store, _, owner = native_edinet_store(tmp_path, monkeypatch)
    at = datetime(2026, 12, 31, tzinfo=UTC)
    bad = NativeArchive.from_response(
        "S100BAD", 5, EdinetResponse(at, _long_csv(csv.field_size_limit() + 1))
    )
    good = NativeArchive.from_response("S100GOOD", 5, EdinetResponse(at, _edinet_csv_zip()))
    fixed = owner.publish((bad, good))
    reader = SelectedEdinetResearchReader(fixed, "S100BAD")
    original = {key: item.body for key, item in store.values.items()}
    store.get_keys.clear()
    store.put_keys.clear()
    with pytest.raises(EDINETProviderError, match=r"^csv_parse_failed$") as first:
        reader.read("S100BAD")
    with pytest.raises(EDINETProviderError, match=r"^csv_parse_failed$") as second:
        reader.read("S100BAD")
    assert first.value is second.value
    assert len(store.get_keys) == 1
    assert bad.metadata.sha256 in store.get_keys[0]
    assert reader.read("S100GOOD") == read_csv_zip_rows(good.content)
    assert len(store.get_keys) == 2
    assert good.metadata.sha256 in store.get_keys[1]
    assert not store.put_keys
    assert {key: item.body for key, item in store.values.items()} == original
