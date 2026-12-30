from contextlib import closing
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta

import pytest

from baibai_engine.data_collection.acquisition.policy import acquisition_groups
from baibai_engine.data_collection.catalog import require_source
from baibai_engine.data_collection.providers import zenshinhoren as provider
from baibai_engine.data_collection.receipts.native_sources.documents import (
    SourceDocument,
    store_document,
)
from baibai_engine.data_collection.receipts.native_sources.store import initialize_database
from baibai_engine.data_collection.transport.context import IndicatorsProviderError

_SOURCE = "zenshinhoren-credit-guarantee-performance"
_HEADER = """信用保証実績の推移
一般社団法人 全国信用保証協会連合会
保証承諾           保証債務残高         代位弁済（元利合計）
件数 前年同期比 金額 前年同期比 件数 前年同期比 金額 前年同期比 件数 前年同期比 金額 前年同期比
（件） 前年同月比 （百万円） 前年同月比
"""
_VALUES = "6 100.1% 7,000 15.5% 50 100.1% 20,000 80.0% 2 50.0% 100 92.1%"
_NOV = "8 105.1% 8,000 10.5% 60 90.0% 30,000 75.0% 3 50.0% 200 92.1%"
_LATEST = date(2026, 11, 1)
_PUBLISHED = date(2026, 12, 25)
_URL = provider.LANDING + "news/123/"


def _notice(month, date_text, url):
    return f"""
        <a href="{url}"><time>{date_text}</time>
          <span>サイト更新</span><p>信用保証実績の推移について【令和８年{month}月分】</p>
        </a>"""


def _table():
    return (
        _HEADER
        + f"令和 7 年度 {_VALUES}\n令和 8 年度 {_NOV}\n"
        + f"令和 8 年 10 月 {_VALUES}\n 11 月 {_NOV}\n 12 月\n令和 9 年 1 月\n"
    )


def test_month_matches_dated_notice_and_is_not_scheduled():
    old = _notice(10, "2026.11.27", provider.LANDING + "news/122/")
    current = _notice(11, "2026.12.25", _URL)
    assert provider._latest((old + current + current).encode()) == (_LATEST, _PUBLISHED, _URL)
    source = require_source(_SOURCE)
    assert source.acquisition == "on_demand"
    assert source.provider not in acquisition_groups()


def test_announcement_requires_correct_month_date_and_official_pdf():
    good = f"""<h1>信用保証実績の推移について【令和8年11月分】</h1>
        <p class="p-news-date">2026.12.25<span>サイト更新</span></p>
        <a href="{provider.PDF}">信用保証実績の推移</a>"""
    provider._verify_announcement(good.encode(), _LATEST, _PUBLISHED)
    for wrong in (
        good.replace("11月分", "10月分"),
        good.replace("2026.12.25", "2026.11.27"),
        good.replace(provider.PDF, "https://example.com/guarantee.pdf"),
    ):
        with pytest.raises(IndicatorsProviderError, match="disagree"):
            provider._verify_announcement(wrong.encode(), _LATEST, _PUBLISHED)


def test_months_full_fiscal_years_and_ytd_are_separate():
    points = provider._points(_table(), _LATEST)
    assert len(points["monthly"]) == 2
    assert points["monthly"][-1] == {
        "observed_month": "2026-11-01",
        "approvals_count": 8,
        "approvals_amount": 8000,
        "outstanding_count": 60,
        "outstanding_amount": 30000,
        "subrogation_count": 3,
        "subrogation_amount": 200,
    }
    assert points["fiscal_years"][0]["fiscal_year"] == 2025
    assert points["fiscal_year_to_date"]["fiscal_year"] == 2026
    assert points["fiscal_year_to_date"]["through_month"] == "2026-11-01"


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("代位弁済（元利合計）", "代位弁済（元金）"),
        ("（百万円）", "（億円）"),
        ("保証承諾           保証債務残高", "保証債務残高           保証承諾"),
        (" 11 月 ", " 10 月 "),
        (" 12 月\n", " 12 月 " + _VALUES + "\n"),
        (" 11 月 " + _NOV, " 11 月"),
        (_NOV, "200 20.1%"),
    ],
)
def test_mismatched_measures_rows_or_future_values_are_rejected(old, new):
    with pytest.raises(ValueError, match=r"guarantee|amount"):
        provider._points(_table().replace(old, new), _LATEST)


def test_read_retained_edition_by_receipt_clock(tmp_path, monkeypatch):
    received = datetime(2026, 12, 25, 4, 0, tzinfo=UTC)
    source = require_source(_SOURCE)
    doc = SourceDocument(
        source_id=source.source_id,
        request_key=_PUBLISHED.isoformat(),
        source_url=provider.PDF,
        fetched_at=received,
        payload=b"first",
        content_type="application/pdf",
        metadata={"latest_month": _LATEST.isoformat(), "announcement_url": _URL},
    )
    monkeypatch.setattr(
        provider, "_read", lambda payload, _month: {"test_edition": payload.decode()}
    )
    with closing(initialize_database(tmp_path / "receipt.sqlite")) as con:
        store_document(con, doc)
        corrected_at = received + timedelta(hours=1)
        store_document(con, replace(doc, payload=b"corrected", fetched_at=corrected_at))

        def read(t):
            return provider.read_saved_credit_guarantees(
                con, source_id=source.source_id, published_on=_PUBLISHED, cutoff=t
            )

        with pytest.raises(ValueError, match="no retained"):
            read(received - timedelta(microseconds=1))
        assert read(received)["test_edition"] == "first"
        assert read(corrected_at)["test_edition"] == "corrected"
        assert read(corrected_at)["announcement_url"] == _URL
