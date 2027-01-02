"""Bound the monthly TIC press-release source and preserve its distinct signed measures."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime
from hashlib import sha256
from html import escape
from unittest.mock import Mock

import pytest

from baibai_engine.data_collection.catalog import SourceDefinition
from baibai_engine.data_collection.providers import world_us_tic
from baibai_engine.data_collection.providers.world_us_tic import (
    WorldUsTicMonthlySource,
    accepted_document,
)
from baibai_engine.data_collection.providers.world_us_tic_document import (
    INDEX_URL,
    SERIES_ID,
    SOURCE_ID,
    MonthlyRelease,
    read_tic_table,
    select_monthly_release,
)
from baibai_engine.data_collection.transport.context import IndicatorsProviderError
from baibai_engine.machine_analysis.observations.world_economy.tic import parse_tic_document

_RELEASE = MonthlyRelease(
    date(2026, 10, 1), date(2026, 12, 15), "https://home.treasury.gov/news/press-releases/sb0712"
)
_RECEIVED = datetime(2026, 12, 16, tzinfo=UTC)
_SOURCE = SourceDefinition(
    source_id=SOURCE_ID,
    provider=SOURCE_ID,
    source_url=INDEX_URL,
    provider_series_id=SERIES_ID,
    frequency="monthly",
    acquisition="on_demand",
)
_INDEX = b"""<p><strong>Previous releases:</strong><br>
<a href=/news/press-releases/sb0712>12/15/2026</a> TIC Data for October 2026<br>
<a href=/news/press-releases/sb0693>11/18/2026</a> TIC Data for September 2026<br>
<a href=/news/press-releases/sb0200>11/18/2025</a> TIC Data for August and September 2025<br></p>"""
# The labels and multiline continuations belong to the source. Values are synthetic,
# deliberately distinct between annual, rolling-year and actual monthly columns.
_LABELS = {
    3: "Domestic Securities, net U.S. sales (line 1 less line 2) /1",
    4: "Private, net /2",
    5: "Treasury Bonds & Notes, net",
    6: "Gov't Agency Bonds, net",
    7: "Corporate Bonds, net",
    8: "Equities, net",
    9: "Official, net /3",
    10: "Treasury Bonds & Notes, net",
    11: "Gov't Agency Bonds, net",
    12: "Corporate Bonds, net",
    13: "Equities, net",
    16: "Foreign Securities, net U.S. sales (line 14 less line 15) /4",
    17: "Foreign Bonds, net",
    18: "Foreign Equities, net",
    19: "Net Long-Term Securities Transactions (lines 3 and 16):",
    20: "Other Acquisitions of Long-Term Securities, net /5",
    21: "Net Foreign Acquisition of Long-Term Securities| (lines 19 and 20):",
    22: "Increase in Foreign Holdings of Dollar-Denominated Short-Term| "
    "U.S. Securities and Other Custody Liabilities: /6",
    23: "U.S. Treasury Bills",
    24: "Private, net",
    25: "Official, net",
    26: "Other Negotiable Instruments| and Selected Other Liabilities: /7",
    27: "Private, net",
    28: "Official, net",
    29: "Change in Banks' Own Net Dollar-Denominated Liabilities",
    30: "Monthly Net Dollar-Denominated Portfolio Inflows (lines 21, 22, and 29) /8 /9",
    31: "Private, net",
    32: "Official, net",
}
_NOTES = (
    "Net U.S. sales = Net foreign purchases of U.S. securities (+).",
    "Includes international and regional organizations.",
    'The allocation is subject to a "transaction bias".',
    "Thus negative entries indicate net U.S. purchases of foreign securities, or an outflow.",
    "estimated foreign acquisitions of U.S. equity through stock swaps",
    "These are primarily data on monthly changes in banks' and broker/dealers' custody liabilities.",
    "TIC data do not include data on direct investment flows.",
    "Series break at February 2023 for lines 1-21 and the dependent lines 30-32.",
)


def _row(*values: str) -> str:
    return "<tr>" + "".join(f"<td>{escape(value)}</td>" for value in values) + "</tr>"


def _release_body() -> bytes:
    table = [
        _row("TIC Monthly Reports on Cross-Border Financial Flows"),
        _row("(Billions of dollars, not seasonally adjusted)"),
        _row("12 Months Through"),
        _row("2024", "2025", "Oct-25", "Oct-26", "Jul", "Aug", "Sep", "Oct"),
    ]
    for line, label in _LABELS.items():
        # Different monthly values and signs; non-additivity is intentional.
        amounts = ("900.0", "910.0", "920.0", "930.0", f"{line}.1", "-0.2", "0.0", f"-{line}.4")
        first, sep, continuation = label.partition("|")
        if sep:
            table.append(_row(str(line), first, *("",) * 8))
            table.append(_row("", continuation, *amounts))
        else:
            table.append(_row(str(line), first, *amounts))
    table.extend(_row(note) for note in _NOTES)
    return (
        f'<link rel="canonical" href="{_RELEASE.url}">'
        '<article about="/news/press-releases/sb0712/" data-news-date="2026-12-15">'
        '<time datetime="2026-12-15T21:00:00Z">December 15, 2026</time>'
        "<p>Treasury released Treasury International Capital (TIC) data for October 2026.</p>"
        "<table>" + "".join(table) + "</table></article>"
    ).encode()


def test_latest_eligible_publication_not_previous_combined_issue() -> None:
    assert select_monthly_release(_INDEX, end=date(2027, 1, 2)) == _RELEASE
    assert select_monthly_release(_INDEX, end=date(2026, 12, 14)).period_start == date(2026, 9, 1)
    with pytest.raises(ValueError, match="unsupported Treasury TIC reference month"):
        select_monthly_release(_INDEX, end=date(2025, 12, 1))
    with pytest.raises(ValueError, match="no eligible"):
        select_monthly_release(_INDEX, end=date(2025, 10, 1))


def test_monthly_suffix_no_annual_or_ttm_and_separate_measures() -> None:
    table = read_tic_table(_release_body(), release=_RELEASE)
    assert table.released_at == datetime(2026, 12, 15, 21, tzinfo=UTC)
    assert len(table.rows) == 112
    assert len({(r.period_start, r.line.series_id) for r in table.rows}) == 112
    line3 = [r for r in table.rows if r.source_line == 3]
    assert [(r.period_end, r.value_usd_billion) for r in line3] == [
        (date(2026, 7, 31), 3.1),
        (date(2026, 8, 31), -0.2),
        (date(2026, 9, 30), 0.0),
        (date(2026, 10, 31), -3.4),
    ]
    latest = {r.source_line: r for r in table.rows if r.period_end == _RELEASE.period_end}
    assert latest[5].line.sector == "private"
    assert latest[10].line.sector == "official"
    assert latest[3].line.basis == "foreign_net_us_acquisition"
    assert latest[18].line.basis == "us_net_foreign_sales"
    assert latest[19].line.measure == "securities_transaction"
    assert latest[20].line.measure == "other_acquisition_adjustment"
    assert latest[21].line.measure == "adjusted_acquisition"
    assert latest[22].line.measure == "custody_liability_change"
    assert latest[29].line.measure == "bank_liability_change"
    assert latest[30].line.measure == "mixed_portfolio_inflow"


@pytest.mark.parametrize(
    ("before", "after", "error"),
    [
        (b"not seasonally adjusted", b"seasonally adjusted", "unit"),
        (b"Oct-25", b"Sep-25", "rolling-twelve"),
        (b"<td>Jul</td>", b"<td>Jun</td>", "four monthly"),
        (b"<td>-3.4</td>", b"<td>n.a.</td>", "one-decimal"),
        (b"<td>4</td>", b"<td>3</td>", "duplicate"),
        (b"<td>4</td>", b"<td>14</td>", "incomplete"),
        (b"Domestic Securities, net U.S. sales", b"Domestic Securities, gross U.S. sales", "label"),
        (b"TIC) data for October 2026", b"TIC) data for September 2026", "reference month"),
        (
            b"Net U.S. sales = Net foreign purchases",
            b"Net U.S. sales = Net foreign sales",
            "scope notes",
        ),
        (b"2026-12-15T21:00:00Z", b"2026-12-16T21:00:00Z", "release date"),
    ],
)
def test_changed_source_fails_closed(before: bytes, after: bytes, error: str) -> None:
    with pytest.raises(ValueError, match=error):
        read_tic_table(_release_body().replace(before, after, 1), release=_RELEASE)


def test_retained_vintage_receipt_not_reconstructed_history() -> None:
    body = _release_body()
    document = accepted_document(body, release=_RELEASE, received_at=_RECEIVED)
    rows = parse_tic_document(document)
    assert len(rows) == 112
    assert document.request_key == "2026-10-31"
    assert document.metadata["point_in_time_guaranteed"] is False
    assert all(r.receipt.received_at == _RECEIVED for r in rows)
    assert all(r.receipt.body_sha256 == sha256(body).hexdigest() for r in rows)
    assert all(
        "private includes international/regional organizations" in r.definition for r in rows
    )
    assert all(r.receipt.released_at == datetime(2026, 12, 15, 21, tzinfo=UTC) for r in rows)
    with pytest.raises(ValueError, match="later than"):
        accepted_document(body, release=_RELEASE, received_at=datetime(2026, 12, 15, tzinfo=UTC))
    with pytest.raises(ValueError, match="retained receipt differs"):
        parse_tic_document(replace(document, request_key="2026-09-30"))
    with pytest.raises(ValueError, match="retained receipt differs"):
        parse_tic_document(
            replace(document, metadata={**document.metadata, "point_in_time_guaranteed": True})
        )


def test_reader_uses_only_official_index_and_one_issue(monkeypatch: pytest.MonkeyPatch) -> None:
    fetch = Mock(side_effect=[_INDEX, _release_body()])
    monkeypatch.setattr(world_us_tic, "fetch_bytes", fetch)
    source = WorldUsTicMonthlySource()
    result = source.fetch_document(_SOURCE, end=date(2026, 12, 16), session=Mock())
    assert result.payload == _release_body()
    assert [call.args[1] for call in fetch.call_args_list] == [INDEX_URL, _RELEASE.url]
    assert all(call.kwargs["allow_redirects"] is False for call in fetch.call_args_list)
    with pytest.raises(IndicatorsProviderError, match="unknown or changed"):
        source.fetch_document(
            replace(_SOURCE, source_url="https://example.org"),
            end=date(2026, 12, 16),
            session=Mock(),
        )
    assert fetch.call_count == 2
