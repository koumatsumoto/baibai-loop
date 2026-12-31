"""JPX deadline extensions are observed facts, not a new financial filter."""

import json
import os
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from gzip import decompress
from hashlib import sha256
from pathlib import Path

import pytest
from tests.helpers.jpx_earnings import FILING_DEADLINES_EMPTY
from tests.helpers.lake_release import market_store

from baibai_engine.data_collection.providers.jpx.discovery import (
    FILING_DEADLINES_COLLECTION,
    FILING_DEADLINES_RESOURCE,
    FILING_DEADLINES_URL,
)
from baibai_engine.data_collection.providers.jpx.models import JPXResponse
from baibai_engine.data_collection.providers.jpx.receipts import (
    complete_bundle,
    create_bundle,
    retain_bundle_response,
)
from baibai_engine.machine_analysis.generation.listing_events import read_filing_deadline_extensions
from baibai_engine.machine_analysis.observations.disclosures.jpx_decode import (
    parse_filing_deadline_extensions,
)
from baibai_engine.machine_analysis.observations.disclosures.jpx_models import JPXProviderError
from baibai_engine.storage.sqlite.source_cache.schema import open_connection

HEADER = "<tr><td>銘柄名</td><td>コード</td><td>対象</td><td>本来の<br>提出期限</td><td>延長後の<br>提出期限</td><td>延長の理由</td><td>承認を<br>受けた日</td></tr>"
SECTION = "<h2>提出期限延長会社情報</h2>"
FOREIGN = "<h2>提出期限の延長が継続的に認められている会社（上場外国会社）</h2><table><tr><td>外国会社</td><td>1773</td></tr></table>"
STAMP = datetime(2026, 12, 31, 13, 15, 46, 252169, tzinfo=UTC)


def deadline_body(
    ticker="1975",
    *,
    report="2027年3月期 半期報告書",
    original="2026/11/16",
    extended="2027/2/12",
    approval="2026/11/16",
):
    row = f"<tr><td>合成会社</td><td>{ticker}</td><td>{report}</td><td>{original}</td><td>{extended}</td><td><a><img></a></td><td>{approval}</td></tr>"
    return (SECTION + "<table>" + HEADER + row + "</table>" + FOREIGN).encode()


def save_extension(conn, stamp, body, *, completed=True, url=FILING_DEADLINES_URL, started=None):
    bundle = create_bundle(
        conn,
        FILING_DEADLINES_COLLECTION,
        stamp.date(),
        stamp if started is None else started,
        ((FILING_DEADLINES_RESOURCE, url),),
    )
    retain_bundle_response(
        conn, bundle, FILING_DEADLINES_RESOURCE, JPXResponse(url, stamp, "text/html", body)
    )
    if completed:
        complete_bundle(conn, bundle)
    return bundle


def test_exact_receipt_approval_empty_and_unavailable_lists(tmp_path):
    path = market_store(tmp_path / "market.sqlite")
    with closing(open_connection(path)) as conn:
        body = deadline_body("341A")
        source = save_extension(conn, STAMP, body)
        assert (
            read_filing_deadline_extensions(
                conn, as_of=STAMP.date(), cutoff=STAMP - timedelta(microseconds=1)
            )
            == {}
        )
        observed = read_filing_deadline_extensions(conn, as_of=STAMP.date(), cutoff=STAMP)
        assert observed == {
            "341A": [
                {
                    "report": "2027年3月期 半期報告書",
                    "original_deadline": "2026-11-16",
                    "extended_deadline": "2027-02-12",
                    "approved_on": "2026-11-16",
                    "observed_on": "2026-12-31",
                    "observed_at": STAMP.isoformat(),
                    "source_url": FILING_DEADLINES_URL,
                    "source_bundle_id": source,
                    "source_sha256": sha256(body).hexdigest(),
                }
            ]
        }
        # No selected-date list change on incomplete, malformed, future approval or wrong manifest.
        future = STAMP + timedelta(days=1)
        save_extension(conn, future, FILING_DEADLINES_EMPTY, completed=False)
        save_extension(conn, future + timedelta(hours=1), b"html error")
        save_extension(conn, future + timedelta(hours=2), deadline_body(approval="2027/1/3"))
        save_extension(
            conn,
            future + timedelta(hours=3),
            FILING_DEADLINES_EMPTY,
            url="https://www.jpx.co.jp/other/",
        )
        assert (
            read_filing_deadline_extensions(
                conn, as_of=future.date(), cutoff=future + timedelta(hours=3)
            )
            == observed
        )
        empty = future + timedelta(hours=4)
        save_extension(conn, empty, FILING_DEADLINES_EMPTY)
        assert read_filing_deadline_extensions(conn, as_of=empty.date(), cutoff=empty) == {}
        assert read_filing_deadline_extensions(conn, as_of=STAMP.date(), cutoff=empty) == observed


@pytest.mark.parametrize(
    "body",
    [
        FOREIGN.encode(),
        (SECTION + "<table>" + HEADER + "</table>").encode(),
        deadline_body(extended="2026/11/15"),
        deadline_body(report="会社説明資料"),
        deadline_body(extended="2027/2/30"),
        deadline_body().replace(b"</table>", b"<tr><td>conflict</td></tr></table>", 1),
        deadline_body().replace("半期報告書".encode(), "決算短信".encode()),
    ],
)
def test_unknown_source_layout_is_not_explicit_empty(body):
    with pytest.raises(JPXProviderError):
        parse_filing_deadline_extensions(body, FILING_DEADLINES_URL, "text/html")


def test_actual_retained_10_domestic_not_continuing_foreign(tmp_path):
    raw = os.environ.get("BAIBAI_JPX_DEADLINE_ORIGINAL")
    if raw is None:
        pytest.skip("optional fixed actual source proof")
    body = Path(raw).read_bytes()
    assert (
        sha256(body).hexdigest()
        == "52de0ebbe376efeabb13f6c4552f7b67077d5967e82919ced8b0fc20967a2cbb"
    )
    expected = {
        "1766": "2027-01-29",
        "2901": "2027-01-29",
        "3189": "2027-01-29",
        "1975": "2027-02-12",
        "3417": "2027-01-29",
        "341A": "2027-02-10",
        "6137": "2027-02-02",
        "6706": "2027-02-15",
        "6771": "2027-02-16",
        "7313": "2027-02-15",
    }
    with closing(open_connection(market_store(tmp_path / "actual.sqlite"))) as conn:
        save_extension(
            conn, STAMP, body, started=datetime(2026, 12, 31, 13, 15, 33, 948639, tzinfo=UTC)
        )
        before = datetime(2026, 12, 31, 12, 11, 14, tzinfo=UTC)
        assert read_filing_deadline_extensions(conn, as_of=STAMP.date(), cutoff=before) == {}
        rows = read_filing_deadline_extensions(conn, as_of=STAMP.date(), cutoff=STAMP)
        assert {ticker: items[0]["extended_deadline"] for ticker, items in rows.items()} == expected
        assert all(len(items) == 1 for items in rows.values())
        assert rows["2901"][0]["report"] == "2026年8月期 有価証券報告書"
        assert rows["1975"][0]["report"] == "2027年3月期 半期報告書"

    fixed = os.environ.get("BAIBAI_JP_FIXED_DEADLINE_CONTROLS")
    if fixed is not None:
        # Native fixed v53 retained before actual 13:15 UTC receipt. Compare the
        # actual candidates, not a retrospective adoption in that generation.
        source = Path(fixed)
        source_sha = "71131363c36ade97afb881474d3f2855bf4d62a8bc609d48a613cd97653a6ebb"
        assert sha256(source.read_bytes()).hexdigest() == source_sha
        with closing(sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
            (selection,) = conn.execute("SELECT payload_gzip FROM screening_selection").fetchone()
            saved = json.loads(decompress(selection))["result"]["rows"]
        selected = {row["ticker"]: row for row in saved if row["ticker"] in rows}
        assert set(selected) == set(expected)
        active = {
            ticker for ticker, row in selected.items() if row["screening_lane"] == "growth_research"
        }
        assert active == {"1975", "6706", "6771", "7313"}
        assert all(
            selected[ticker]["technical_state"] == "matched"
            and selected[ticker]["missing"] == []
            and selected[ticker]["price_ready"]
            for ticker in active
        )
        assert not set(rows).intersection({"1301", "3185", "1773", "4875", "7699"})
        assert sha256(source.read_bytes()).hexdigest() == source_sha
