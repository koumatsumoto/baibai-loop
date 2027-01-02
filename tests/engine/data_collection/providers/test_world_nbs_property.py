"""Native NBS cumulative property table identity and source receipt constraints."""

from dataclasses import replace
from datetime import UTC, date, datetime
from decimal import Decimal
from html import escape
from unittest.mock import Mock

import pytest

from baibai_engine.data_collection.catalog import SourceDefinition
from baibai_engine.data_collection.providers import world_nbs_property
from baibai_engine.data_collection.providers.world_nbs_property import (
    WorldNbsPropertySource,
    accepted_document,
)
from baibai_engine.data_collection.providers.world_nbs_property_document import (
    SERIES_ID,
    SOURCE_ID,
    SOURCE_URL,
    read_property_document,
    read_property_table,
)
from baibai_engine.data_collection.transport.context import IndicatorsProviderError

_TITLE = "2026年1—11月份全国房地产市场基本情况"
_CAPTION = "表1 2026年1—11月份全国房地产开发和销售情况"
_RECEIVED = datetime(2026, 12, 15, 3, tzinfo=UTC)
_ROWS = (
    ("指标", "绝对量", "同比增长（ % ）"),
    ("房地产开发投资（亿元）", "60761", "-22.1"),
    ("房屋新开工面积（万平方米）", "40125", "-24.8"),
    ("新建商品房销售面积（万平方米）", "66377", "-14.6"),
    ("二手房交易网签面积（万平方米）", "74689", "11.7"),
    ("房地产开发企业本年到位资金（亿元）", "65999", "-22.5"),
    ("其中：国内贷款", "8709", "-34.6"),
)
_NOTES = (
    "按月（1月份除外）进行全面调查。",
    "对上年同期房地产开发投资、新建商品房销售面积等数据进行修订，增速按可比口径计算。",
    "该指标是累计数据。具体细分为国内贷款。",
    "报告期内城镇二手房网签交易合同总面积，数据来源于住房城乡建设部。",
)
_SOURCE = SourceDefinition(
    source_id=SOURCE_ID,
    provider=SOURCE_ID,
    source_url=SOURCE_URL,
    provider_series_id=SERIES_ID,
    frequency="monthly",
    acquisition="on_demand",
)


def _table(rows: tuple[tuple[str, ...], ...], caption: str = _CAPTION) -> str:
    return (
        f"<p>{caption}</p><table>"
        + "".join(
            "<tr>" + "".join(f"<td>{escape(value)}</td>" for value in row) + "</tr>" for row in rows
        )
        + "</table>"
    )


def _body(*tables: str) -> bytes:
    return (
        f'<title>{_TITLE} - 国家统计局</title><meta name="ArticleTitle" content="{_TITLE}">'
        '<meta name="PubDate" content="2026/12/15 10:00">'
        + "".join(tables or (_table(_ROWS),))
        + "".join(f"<p>{note}</p>" for note in _NOTES)
    ).encode()


def test_ytd_scope_exact_values_and_identical_layout() -> None:
    one = read_property_table(_body(), url=SOURCE_URL)
    assert one == read_property_table(_body(_table(_ROWS), _table(_ROWS)), url=SOURCE_URL)
    assert one.period_start == date(2026, 1, 1)
    assert one.period_end == date(2026, 11, 30)
    assert one.released_at.astimezone(UTC) == datetime(2026, 12, 15, 2, tzinfo=UTC)
    assert {
        row.measure: (row.amount, row.unit, row.comparable_yoy_percent) for row in one.rows
    } == {
        "development_investment": (60761, "CNY_100m", Decimal("-22.1")),
        "new_starts_floor": (40125, "sqm_10k", Decimal("-24.8")),
        "new_sales_floor": (66377, "sqm_10k", Decimal("-14.6")),
        "developer_funding": (65999, "CNY_100m", Decimal("-22.5")),
        "developer_domestic_loan_funding": (8709, "CNY_100m", Decimal("-34.6")),
        "existing_sales_online_contract_floor": (74689, "sqm_10k", Decimal("11.7")),
    }


def test_conflicting_layout_or_unanchored_table_fails() -> None:
    changed = (*_ROWS[:-1], ("其中：国内贷款", "9999", "-34.6"))
    with pytest.raises(ValueError, match="layouts"):
        read_property_table(_body(_table(_ROWS), _table(changed)), url=SOURCE_URL)
    with pytest.raises(ValueError, match="layouts"):
        read_property_table(_body(_table(_ROWS, "表2 忽略")), url=SOURCE_URL)


def test_loan_immediate_child_and_known_values() -> None:
    with pytest.raises(ValueError, match="direct child"):
        read_property_table(_body(_table((*_ROWS[:-2], _ROWS[-1], _ROWS[-2]))), url=SOURCE_URL)
    with pytest.raises(ValueError, match="nonnumeric"):
        read_property_table(
            _body(_table((*_ROWS[:-1], ("其中：国内贷款", "—", "-34.6")))), url=SOURCE_URL
        )


def test_publication_and_receipt_identity() -> None:
    doc = accepted_document(_body(), url=SOURCE_URL, received_at=_RECEIVED)
    assert doc.request_key == "2026-11-30"
    assert doc.metadata["period_basis"] == "year_to_date"
    assert read_property_document(doc).released_at.astimezone(UTC) == datetime(
        2026, 12, 15, 2, tzinfo=UTC
    )
    for tampered in (
        replace(doc, request_key="2026-11-01"),
        replace(doc, fetched_at=datetime(2026, 12, 15, 1, tzinfo=UTC)),
        replace(doc, metadata={**doc.metadata, "period_start": "2026-11-01"}),
    ):
        with pytest.raises(ValueError, match="receipt identity"):
            read_property_document(tampered)
    with pytest.raises(ValueError, match="publication date"):
        read_property_table(_body(), url=SOURCE_URL.replace("20261215", "20261216"))
    with pytest.raises(ValueError, match="later than actual receipt"):
        accepted_document(
            _body(), url=SOURCE_URL, received_at=datetime(2026, 12, 15, 1, tzinfo=UTC)
        )


def test_explicit_on_demand_source_no_archive_or_future_fetch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mock = Mock(return_value=_body())
    monkeypatch.setattr(world_nbs_property, "fetch_bytes", mock)
    owner = WorldNbsPropertySource()
    with pytest.raises(IndicatorsProviderError, match="later than"):
        owner.fetch_document(_SOURCE, end=date(2026, 12, 14), session=Mock())
    with pytest.raises(IndicatorsProviderError, match="unknown"):
        owner.fetch_document(
            replace(_SOURCE, acquisition="daily"), end=date(2026, 12, 16), session=Mock()
        )
    mock.assert_not_called()
    doc = owner.fetch_document(_SOURCE, end=date(2026, 12, 16), session=Mock())
    assert doc.source_url == SOURCE_URL
    assert doc.payload == _body()
    assert mock.call_count == 1
    assert mock.call_args.args[1] == SOURCE_URL
