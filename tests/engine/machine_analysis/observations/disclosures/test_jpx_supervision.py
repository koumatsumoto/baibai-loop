"""Current-list reasons distinguish nonpublic events from the supervisory status."""

from __future__ import annotations

import hashlib
import json
import os
from datetime import date
from pathlib import Path

import pytest

from baibai_engine.data_collection.providers.jpx.models import JPXAcquisitionError
from baibai_engine.data_collection.providers.jpx.supervision import (
    CHECK,
    REVIEW,
    SupervisionRow,
    current_supervision_rows,
    reason_resources,
)
from baibai_engine.machine_analysis.observations.disclosures.jpx_supervision import (
    classify_reason,
    classify_reason_text,
)

URL = "https://www.jpx.co.jp/listing/market-alerts/supervision/"
DETAIL = URL + "actual123-att/notice456.pdf"
DAY = date(2026, 12, 25)
HEADER = "<tr><th>指定年月日</th><th>銘柄名</th><th>コード</th><th>市場区分</th><th>詳細</th><th>備考</th></tr>"
EMPTY = "<p>現在、該当する情報はありません。</p>"


def row_html(ticker, href=DETAIL, note=""):
    return f"<tr><td>2026/12/25</td><td>会社</td><td>{ticker}</td><td>プライム</td><td><a href='{href}'>PDF</a></td><td>{note}</td></tr>"


def section(label, *rows):
    table = "<table class='fixedhead'>" + HEADER + "".join(rows) + "</table>" if rows else EMPTY
    return f"<h3>{label}</h3>{table}"


def html(*sections):
    return ("<h2>現在の指定状況</h2>" + "".join(sections) + section("整理銘柄")).encode()


def test_current_list_distinguishes_empty_legacy_and_partial():
    assert current_supervision_rows(html(section(CHECK), section(REVIEW)), URL) == ()
    assert current_supervision_rows(html(), URL, legacy=True) is None
    with pytest.raises(JPXAcquisitionError):
        current_supervision_rows(html(section(CHECK)), URL, legacy=True)
    with pytest.raises(JPXAcquisitionError):
        current_supervision_rows(html(), URL)
    # Historical rows never become current.
    payload = (
        html(section(CHECK), section(REVIEW))
        + ("<h2>指定・解除履歴</h2>" + section(CHECK, row_html("9999"))).encode()
    )
    assert current_supervision_rows(payload, URL) == ()


def test_exact_shared_source_binding_and_reason_scope():
    payload = html(
        section(CHECK, row_html("7630"), row_html("2673")), section(REVIEW, row_html("9229"))
    )
    rows = current_supervision_rows(payload, URL)
    assert rows is not None
    assert {row.ticker: row.flag for row in rows} == {"7630": CHECK, "2673": CHECK, "9229": REVIEW}
    (resource,) = reason_resources(rows)
    assert resource.url == DETAIL
    assert [row.ticker for row in resource.rows] == ["2673", "7630"]
    changed = current_supervision_rows(
        html(section(CHECK, row_html("7630", note="更新"), row_html("2673")), section(REVIEW)), URL
    )
    assert changed is not None
    assert reason_resources(changed)[0].name != resource.name
    foreign = current_supervision_rows(
        html(section(CHECK, row_html("7630", "https://not-jpx.invalid/a.pdf")), section(REVIEW)),
        URL,
    )
    assert foreign is not None
    assert foreign[0].detail_url is None
    assert not reason_resources(foreign)


def test_explicit_reason_never_infers_an_offer_phase_or_classifies_wrong_identity():
    row = SupervisionRow("7630", CHECK, DAY, DETAIL, "")
    positive = "監理銘柄（確認中）の指定について コード：７６３０、市場区分：プライム市場 ２０２６年１２月２５日 公開買付者 公開買\n付け成立後の上場廃止に向けた手続きとして"
    assert classify_reason_text(positive, row) == "nonpublic_related"
    assert classify_reason_text(positive.replace("７６３０", "７６３１"), row) == "unknown"
    assert classify_reason_text(positive.replace("２５日", "２４日"), row) == "unknown"
    assert classify_reason_text(positive.replace("公開買付者", "会社"), row) == "unknown"
    assert (
        classify_reason_text(positive + "改善期間内に上場維持基準に適合しない場合", row)
        == "unknown"
    )
    other = "監理銘柄（確認中）の指定について 7630プライム市場 2026年12月25日 改善期間内に上場維持基準に適合しない場合 上場廃止になる可能性"
    assert classify_reason_text(other, row) == "other"
    assert (
        classify_reason_text(positive, SupervisionRow("7630", REVIEW, DAY, DETAIL, "")) == "unknown"
    )
    assert classify_reason(b"not PDF", row) == "unknown"


def test_actual_retained_jpx_corpus() -> None:
    root = os.environ.get("BAIBAI_JPX_SUPERVISION_CORPUS")
    expected_path = os.environ.get("BAIBAI_JPX_SUPERVISION_EXPECTATIONS")
    if not root or not expected_path:
        pytest.skip("set local fixed JPX original corpus for exact acquisition regression")
    path = Path(root)
    expected = json.loads(Path(expected_path).read_text(encoding="utf-8"))
    payload = (path / "jpx-supervision.html").read_bytes()
    assert hashlib.sha256(payload).hexdigest() == expected["html_sha256"]
    rows = current_supervision_rows(payload, URL)
    assert rows is not None
    observed = {row.ticker: row for row in rows if row.flag == CHECK}
    assert len(observed) == expected["reason_docs"] == 34
    assert sum(row.flag == REVIEW for row in rows) == 3
    assert len(reason_resources(rows)) == 34
    actual: dict[str, str] = {}
    dates = {}
    for want in expected["rows"]:
        row = observed[want["ticker"]]
        assert row.detail_url == want["detail_url"]
        dates[row.ticker] = row.designated_on.isoformat()
        pdf = (path / "supervision-detail" / (row.ticker + ".pdf")).read_bytes()
        assert hashlib.sha256(pdf).hexdigest() == want["detail_sha256"]
        actual[row.ticker] = classify_reason(pdf, row)
    assert {ticker for ticker, kind in actual.items() if kind == "nonpublic_related"} == {
        row["ticker"] for row in expected["rows"] if row["expected_reason"] == "nonpublic_related"
    }, actual
    assert {ticker for ticker, kind in actual.items() if kind == "other"} == {
        "2673",
        "5380",
        "7034",
        "7886",
    }, actual
    assert dates == {row["ticker"]: row["designated_on"] for row in expected["rows"]}
