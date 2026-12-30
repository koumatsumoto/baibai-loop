from datetime import date

import pytest

from baibai_engine.data_collection.acquisition.policy import acquisition_groups
from baibai_engine.data_collection.catalog import require_source
from baibai_engine.data_collection.providers.mlit_prime_orders import _latest, _points
from baibai_engine.data_collection.transport.context import IndicatorsProviderError


def _article(month, download_id, detail_id=None, title="受注高時系列"):
    return f"""<article><li>調査年月&nbsp;2026年{month}月</li>
        <li>公開（更新）日&nbsp;2026-12-10</li>
        <a href="/stat-search/file-download?statInfId={download_id}&amp;fileKind=0">EXCEL</a>
        <a data-value="{detail_id or download_id}">{title}</a></article>"""


def test_select_matching_monthly_edition_not_release_order_or_nearby_worksheet():
    html = _article(9, 111) + _article(10, 222) + _article(11, 333, title="施工場所別受注高")
    assert _latest(html.encode()) == (
        date(2026, 10, 1),
        date(2026, 12, 10),
        "https://www.e-stat.go.jp/stat-search/file-download?statInfId=222&fileKind=0",
    )
    with pytest.raises(IndicatorsProviderError, match="matching"):
        _latest(_article(10, 222, 111).encode())
    source = require_source("mlit-prime-construction-orders")
    assert source.acquisition == "on_demand"
    assert source.provider not in acquisition_groups()


def _rows():
    rows = [[""] * 20 for _ in range(14)]
    for r, c, value in [
        (1, 0, "Ⅰ．受注高"),
        (2, 1, "Ⅰ－１．工事種類別受注高時系列表"),
        (2, 19, "（単位：百万円）"),
        (4, 5, "元請受注高"),
        (5, 9, "公共機関からの受注工事"),
        (5, 13, "民間等からの受注工事"),
    ]:
        rows[r][c] = value
    for i, (label, pub, priv) in enumerate(
        [
            ("R7年", 60, 80),
            ("令和7年12月", 2.3, 5.5),
            ("令和8年 1月", 0, ""),
            ("2月", "", ""),
            ("注）Ⅰ-1", "", ""),
            ("令和8年1月", -10, 20),
        ],
        7,
    ):
        rows[i][0], rows[i][9], rows[i][13] = label, pub, priv
    return rows


def test_nominal_pairs_skip_totals_future_and_yoy_preserve_missing_and_zero():
    assert _points(_rows(), date(2026, 1, 1)) == [
        {"observed_month": "2025-12-01", "sheet_row": 9, "public": 2.3, "private": 5.5},
        {"observed_month": "2026-01-01", "sheet_row": 10, "public": 0, "private": None},
    ]


@pytest.mark.parametrize(
    ("i", "j", "bad"),
    [
        (5, 9, "公共機関１件５００万円以上"),
        (2, 19, "（単位：％）"),
        (9, 9, "#N/A"),
        (9, 0, "3月"),
        (10, 9, 12),
    ],
)
def test_wrong_series_units_clock_or_measurement_are_not_accepted(i, j, bad):
    rows = _rows()
    rows[i][j] = bad
    with pytest.raises(ValueError, match=r"not MLIT|prime-order|monthly row|beyond advertised"):
        _points(rows, date(2026, 1, 1))
