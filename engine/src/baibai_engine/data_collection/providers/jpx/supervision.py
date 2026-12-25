"""Discover current JPX supervisory rows and their official reason resources."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import date
from html.parser import HTMLParser
from urllib.parse import urljoin, urlparse

from baibai_engine.data_collection.providers.jpx.models import JPXAcquisitionError, validate_jpx_url
from baibai_engine.primitives.stocks import normalize_ticker

CHECK = "監理銘柄（確認中）"
REVIEW = "監理銘柄（審査中）"
_CURRENT = "現在の指定状況"
_EMPTY = "現在、該当する情報はありません。"
_REASON_PATH = re.compile(
    r"/listing/market-alerts/supervision/[a-zA-Z0-9_-]+-att/[a-zA-Z0-9_-]+\.pdf"
)


@dataclass(frozen=True, slots=True)
class SupervisionRow:
    ticker: str
    flag: str
    designated_on: date
    detail_url: str | None
    note: str


@dataclass(frozen=True, slots=True)
class ReasonResource:
    name: str
    url: str
    rows: tuple[SupervisionRow, ...]


def reason_resources(rows: tuple[SupervisionRow, ...]) -> tuple[ReasonResource, ...]:
    """Group exact same linked PDF once; a changed row identity requires re-receipt."""
    groups: dict[str, list[SupervisionRow]] = {}
    for row in rows:
        if row.flag == CHECK and row.detail_url is not None:
            groups.setdefault(row.detail_url, []).append(row)
    result = []
    for url, group in sorted(groups.items()):
        ordered = tuple(sorted(group, key=lambda row: (row.ticker, row.designated_on)))
        data = [
            (row.ticker, row.flag, row.designated_on.isoformat(), row.note, url) for row in ordered
        ]
        fingerprint = hashlib.sha256(
            json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode()
        ).hexdigest()
        result.append(ReasonResource("reason:" + fingerprint, url, ordered))
    return tuple(result)


@dataclass(slots=True)
class _Cell:
    tag: str
    text: str
    hrefs: list[str]


class _Index(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.h2 = ""
        self.h3 = ""
        self.heading: str | None = None
        self.heading_text = ""
        self.sections: dict[str, str] = {}
        self.tables: dict[str, list[list[list[_Cell]]]] = {}
        self.depth = 0
        self.table: list[list[_Cell]] | None = None
        self.row: list[_Cell] | None = None
        self.cell: _Cell | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = dict(attrs)
        if tag in {"h2", "h3"} and not self.depth:
            self.heading, self.heading_text = tag, ""
        elif tag == "table":
            self.depth += 1
            if (
                self.depth == 1
                and self.h2 == _CURRENT
                and self.h3 in {CHECK, REVIEW}
                and "fixedhead" in (attributes.get("class") or "").split()
            ):
                self.table = []
        elif self.depth == 1 and self.table is not None:
            if tag == "tr":
                self.row = []
            elif tag in {"th", "td"} and self.row is not None:
                self.cell = _Cell(tag, "", [])
                if any((attributes.get(span) or "1") != "1" for span in ("rowspan", "colspan")):
                    raise JPXAcquisitionError("unexpected JPX current supervisory row span")
            elif tag == "a" and self.cell is not None and attributes.get("href"):
                href = attributes["href"]
                assert href is not None
                self.cell.hrefs.append(href)

    def handle_data(self, data: str) -> None:
        if self.heading is not None:
            self.heading_text += data
        elif self.depth == 1 and self.cell is not None:
            self.cell.text += data
        elif not self.depth and self.h2 == _CURRENT and self.h3 in self.sections:
            self.sections[self.h3] += data

    def handle_endtag(self, tag: str) -> None:
        if tag == self.heading:
            value = self.heading_text.strip()
            if tag == "h2":
                self.h2, self.h3 = value, ""
            else:
                self.h3 = value
                if self.h2 == _CURRENT and value in {CHECK, REVIEW}:
                    if value in self.sections:
                        raise JPXAcquisitionError("duplicate JPX current supervisory section")
                    self.sections[value] = ""
            self.heading = None
        elif tag == "table":
            if self.depth == 1 and self.table is not None:
                self.tables.setdefault(self.h3, []).append(self.table)
                self.table = None
            self.depth -= 1
        elif self.depth == 1 and self.table is not None:
            if tag in {"td", "th"} and self.row is not None and self.cell is not None:
                self.row.append(self.cell)
                self.cell = None
            elif tag == "tr" and self.row is not None:
                self.table.append(self.row)
                self.row = None


def _detail_url(hrefs: list[str], base: str) -> str | None:
    if not hrefs:
        return None
    urls = set()
    for href in hrefs:
        resolved = urljoin(base, href)
        parsed = urlparse(resolved)
        if (
            parsed.scheme == "https"
            and parsed.netloc == "www.jpx.co.jp"
            and not parsed.query
            and not parsed.fragment
            and _REASON_PATH.fullmatch(parsed.path)
        ):
            urls.add(resolved)
        else:
            return None
    return next(iter(urls)) if len(urls) == 1 else None


def current_supervision_rows(
    content: bytes, url: str, content_type: str = "", *, legacy: bool = False
) -> tuple[SupervisionRow, ...] | None:
    """None is legacy/unobserved, never an empty current supervision list."""
    validate_jpx_url(url)
    from baibai_engine.data_collection.providers.jpx.discovery import decode_html

    index = _Index()
    index.feed(decode_html(content, content_type))
    index.close()
    if not index.sections and legacy:
        return None
    if set(index.sections) != {CHECK, REVIEW} or index.depth:
        raise JPXAcquisitionError("JPX current supervisory sections are unavailable")
    result = []
    seen: set[tuple[str, str]] = set()
    for flag in (CHECK, REVIEW):
        tables = index.tables.get(flag, [])
        if not tables and index.sections[flag].strip() == _EMPTY:
            continue
        if len(tables) != 1 or len(tables[0]) < 2:
            raise JPXAcquisitionError("JPX current supervisory table is unavailable")
        header, *data_rows = tables[0]
        names = [cell.text.strip() for cell in header]
        required = ("指定年月日", "コード", "詳細", "備考")
        if any(names.count(name) != 1 for name in required) or any(
            cell.tag != "th" for cell in header
        ):
            raise JPXAcquisitionError("JPX current supervisory header differs")
        date_idx, code_idx, detail_idx, note_idx = (names.index(name) for name in required)
        for cells in data_rows:
            if len(cells) != len(header) or any(cell.tag != "td" for cell in cells):
                raise JPXAcquisitionError("JPX current supervisory row differs")
            try:
                ticker = normalize_ticker(cells[code_idx].text.strip())
                designated = date.fromisoformat(cells[date_idx].text.strip().replace("/", "-"))
            except ValueError as exc:
                raise JPXAcquisitionError("JPX current supervisory identity differs") from exc
            if (ticker, flag) in seen:
                raise JPXAcquisitionError("duplicate JPX current supervisory ticker")
            seen.add((ticker, flag))
            result.append(
                SupervisionRow(
                    ticker,
                    flag,
                    designated,
                    _detail_url(cells[detail_idx].hrefs, url),
                    " ".join(cells[note_idx].text.split()),
                )
            )
    return tuple(result)
