import hashlib
import json
from contextlib import closing
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from io import BytesIO

import pytest
from openpyxl import Workbook

from baibai_engine.data_collection.acquisition.policy import (
    acquisition_groups,
    retains_all_returned_periods,
)
from baibai_engine.data_collection.catalog import require_source
from baibai_engine.data_collection.providers import cao_consumer_confidence as provider
from baibai_engine.data_collection.providers import cao_consumer_confidence_document as document
from baibai_engine.data_collection.receipts.native_sources.documents import (
    read_documents,
    store_document,
)
from baibai_engine.data_collection.receipts.native_sources.store import (
    initialize_database,
    open_read_only_connection,
)
from baibai_engine.data_collection.transport.context import IndicatorsProviderError
from baibai_engine.machine_analysis.observations.economic_indicators.definitions import (
    load_definitions,
)
from baibai_jobs.acquisition import economic_cli

SOURCE = "estat-consumer-confidence-survey"
MONTH = date(2026, 11, 1)
PUBLICATION = date(2026, 12, 2)
INFID = "000040541039"
OLD_INFID = "000040522411"
RECEIPT = datetime(2026, 12, 30, 17, 20, 1, tzinfo=UTC)


def article(
    month, published_on, infid, *, scope="二人以上の世帯（消費者態度指数）", reported_year=2026
):
    return f"""
      <article class="stat-resource_list-item stat-resource_list-item-dataset">
        <li class="stat-resource_list-detail-item"><em>消費</em>動向調査</li>
        <li class="stat-resource_list-detail-item">消費動向調査 /
        令和8年（※消費者態度指数等の長期時系列表は最新月を参照、耐久消費財普及率等は3月調査を参照）
        / {month}月調査</li>
        <li class="stat-resource_list-detail-item"><span>調査年月</span>{reported_year}年</li>
        <li class="stat-resource_list-detail-item"><span>公開（更新）日</span>{published_on}</li>
        <a href="/stat-search/file-download?statInfId={infid}&amp;fileKind=0"
           data-file_type="EXCEL">EXCEL</a>
        <a data-value="{infid}">
          <span class="stat-separator">長期時系列表</span>
          <span class="stat-separator">1-1</span>
          <span class="stat-separator">{scope}</span>
          <span class="stat-separator">消費者態度指数、消費者意識指標の推移
          （<em>季節</em>調整値）</span>
        </a>
      </article>
    """


LISTING = (
    article(11, "2026-12-02", INFID)
    + article(10, "2026-10-29", OLD_INFID)
    + article(11, "2026-12-02", "000040541040", scope="単身世帯（消費者態度指数）")
).encode()


def workbook(latest=MONTH, *, wrong=None, revised=False):
    book = Workbook()
    sheet = book.active
    assert sheet is not None
    sheet.title = document.SHEET + " "
    sheet["A2"] = (
        "長期時系列表　２表　消費者態度指数、消費者意識指標の推移（二人以上の世帯、季節調整値）"
    )
    sheet["A3"] = document.TITLE
    sheet["E5"] = "消費者態度指数"
    sheet["E6"] = "Consumer Confidence Index"
    # Reduced fixture: old quarterly rows and selected recent originals are
    # as published; intermediate monthly values are synthetic.
    sheet.append([1982000606, "昭和57年", "6月", "Jun.", 43.6])
    # A deliberately unparsed older quarterly label must not affect monthly values.
    sheet.append([2004000303, "平成16年", "四半期", "Mar.", 40])
    month = document.FIRST_MONTH
    anchors = {
        date(2013, 3, 1): 44.8,
        date(2025, 11, 1): 37.2,
        date(2026, 5, 1): 0,
        date(2026, 6, 1): None,
        date(2026, 7, 1): "***",
        date(2026, 8, 1): 35.5,
        date(2026, 9, 1): 35.4,
        date(2026, 10, 1): 35,
        MONTH: 34.6 if revised else 34.5,
    }
    while month <= latest:
        code = f"{month.year:04d}00{month.month:02d}{month.month:02d}"
        sheet.append([int(code), "", f"{month.month}月", "", anchors.get(month, 40)])
        month = date(month.year + int(month.month == 12), month.month % 12 + 1, 1)
    last = sheet.max_row
    if wrong == "scope":
        sheet["A3"] = document.TITLE.replace("two or more persons", "one person")
    elif wrong == "headline":
        sheet["E6"] = "Consumer Confidence Index_Month over month change"
    elif wrong == "month":
        sheet.cell(last, 3).value = "12月"
    elif wrong == "duplicate":
        sheet.append([sheet.cell(last, 1).value, "", f"{latest.month}月", "", 34.5])
    elif wrong == "missing":
        sheet.delete_rows(last - 1)
    elif wrong == "value":
        sheet.cell(last, 5).value = 101
    elif wrong == "future":
        sheet.append([2026001212, "", "12月", "", 0])
    sheet.append(["(注) 2013年4月以降調査変更"])
    output = BytesIO()
    book.save(output)
    book.close()
    return output.getvalue()


def test_listing_current_month_and_same_month_publication():
    assert provider._latest(LISTING) == (MONTH, PUBLICATION, INFID)
    assert provider._latest(article(10, "2026-10-29", OLD_INFID).encode()) == (
        date(2026, 10, 1),
        date(2026, 10, 29),
        OLD_INFID,
    )
    # A correction to an old month must not supplant the latest observed month.
    amended = article(10, "2026-12-20", OLD_INFID).encode()
    assert provider._latest(amended + LISTING) == (MONTH, PUBLICATION, INFID)
    with pytest.raises(IndicatorsProviderError, match="ambiguous"):
        provider._latest(LISTING + article(11, "2026-12-02", "000040541099").encode())
    with pytest.raises(IndicatorsProviderError, match="no dated original"):
        provider._latest(LISTING.replace(f'data-value="{INFID}"'.encode(), b'data-value="wrong"'))


def test_unselected_archived_year_mislabel_does_not_block_current_edition():
    # Actual archive listing for the March 2026 survey (000040443726)
    # has the correct hierarchy but a 2025 year label.
    archived = article(3, "2026-04-09", "000040443726", reported_year=2025).encode()
    assert provider._latest(LISTING + archived) == (MONTH, PUBLICATION, INFID)
    with pytest.raises(IndicatorsProviderError, match="listing period differs"):
        provider._latest(archived)


@pytest.mark.parametrize(
    ("reported_year", "published_on"), [(2025, "2026-12-02"), (2026, "2026-11-14")]
)
def test_chosen_edition_must_have_matching_year_and_valid_publication(reported_year, published_on):
    chosen = article(11, published_on, INFID, reported_year=reported_year)
    older = article(10, "2026-10-29", OLD_INFID)
    with pytest.raises(IndicatorsProviderError, match="listing period differs"):
        provider._latest((chosen + older).encode())


def test_exact_monthly_row_scope():
    rows = document.read_monthly_confidence(workbook(), MONTH)
    assert len(rows) == 272
    assert rows[0]["observed_month"] == "2004-04-01"
    assert [row["index"] for row in rows[-7:]] == [0, None, "***", 35.5, 35.4, 35, 34.5]
    assert rows[-1]["observed_month"] == "2026-11-01"
    assert rows[-1]["source_cell"] == "E280"


@pytest.mark.parametrize(
    "wrong", ["scope", "headline", "month", "duplicate", "missing", "value", "future"]
)
def test_wrong_workbook_is_not_admitted(wrong):
    with pytest.raises(ValueError, match="invalid consumer confidence"):
        document.read_monthly_confidence(workbook(wrong=wrong), MONTH)


def test_complete_one_native_document_and_exact_retained_selection(tmp_path, monkeypatch, capsys):
    source = require_source(SOURCE)
    assert source.acquisition == "daily"
    assert source.provider in acquisition_groups()
    assert retains_all_returned_periods(source)
    assert load_definitions().by_id()["jp.consumer_confidence"].source_id == SOURCE
    body = workbook()
    calls = []

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return RECEIPT.astimezone(tz or UTC)

    def fetch(_session, url, **kwargs):
        assert kwargs["allow_redirects"] is False
        calls.append(url)
        return {provider.LANDING: LISTING, document.download_url(INFID): body}[url]

    monkeypatch.setattr(provider, "datetime", Clock)
    monkeypatch.setattr(provider, "fetch_bytes", fetch)
    monkeypatch.setattr(economic_cli, "load_project_env", lambda: None)
    path = tmp_path / "source.sqlite"
    args = ["refresh", SOURCE, "--recent", "--db", str(path)]
    assert economic_cli.main([*args, "--end", "2026-12-01"]) == 1
    assert calls == [provider.LANDING]
    assert economic_cli.main([*args, "--end", "2026-12-30"]) == 0
    assert calls == [provider.LANDING, provider.LANDING, document.download_url(INFID)]
    capsys.readouterr()
    revision_time = RECEIPT + timedelta(hours=1)
    late_time = RECEIPT + timedelta(hours=2)
    with closing(initialize_database(path)) as con, con:
        (doc,) = tuple(read_documents(con, SOURCE))
        assert doc.request_key == "history"
        assert doc.payload == body
        assert doc.fetched_at == RECEIPT
        assert doc.metadata["published_on"] == "2026-12-02"
        assert doc.metadata["stat_infid"] == INFID
        store_document(con, replace(doc, fetched_at=revision_time, payload=workbook(revised=True)))
        old_month = date(2026, 10, 1)
        store_document(
            con,
            replace(
                doc,
                fetched_at=late_time,
                source_url=document.download_url(OLD_INFID),
                payload=workbook(old_month),
                metadata={
                    **doc.metadata,
                    "stat_infid": OLD_INFID,
                    "published_on": "2026-10-29",
                    "latest_observed_month": old_month.isoformat(),
                    "estat_metadata_url": document.metadata_url(OLD_INFID),
                },
            ),
        )
    original = path.read_bytes()
    command = ["read", SOURCE, "--db", str(path)]
    assert economic_cli.main([*command, "--latest-retained", "--cutoff", RECEIPT.isoformat()]) == 0
    first = json.loads(capsys.readouterr().out)
    assert first["body_sha256"] == hashlib.sha256(body).hexdigest()
    assert first["received_at"] == RECEIPT.isoformat()
    assert first["monthly"][-1]["index"] == 34.5
    assert (
        economic_cli.main([*command, "--latest-retained", "--cutoff", late_time.isoformat()]) == 0
    )
    latest = json.loads(capsys.readouterr().out)
    assert latest["received_at"] == revision_time.isoformat()
    assert latest["published_on"] == "2026-12-02"
    assert latest["monthly"][-1]["index"] == 34.6
    assert (
        economic_cli.main(
            [*command, "--published-on", "2026-10-29", "--cutoff", late_time.isoformat()]
        )
        == 0
    )
    prior = json.loads(capsys.readouterr().out)
    assert prior["received_at"] == late_time.isoformat()
    assert prior["monthly"][-1]["index"] == 35
    assert (
        economic_cli.main([*command, "--latest-retained", "--cutoff", "2026-12-30T00:00:00Z"]) == 1
    )
    assert path.read_bytes() == original
    with closing(open_read_only_connection(path)) as con:
        assert con.execute("SELECT COUNT(*) FROM economic_source_records").fetchone()[0] == 0
        assert con.execute("SELECT COUNT(*) FROM economic_source_documents").fetchone()[0] == 3
