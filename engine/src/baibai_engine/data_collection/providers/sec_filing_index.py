"""Recognize the complete layout of one public SEC filing detail index."""

import re
from datetime import date
from html.parser import HTMLParser
from typing import Literal
from urllib.parse import urljoin

_SEC_INDEX_SECTIONS = ("START DOCUMENT DIV", "END DOCUMENT DIV", "START FILER DIV", "END FILER DIV")
_SEC_INDEX_CONTAINERS = {"a", "div", "table"}
_SEC_INDEX_END = re.compile(r"</div>\s*(?:</body>\s*)?(?:</html>)?", re.IGNORECASE)


class SecIndexDocument(HTMLParser):
    """Recognize the SEC index title and the complete submission link in its body."""

    def __init__(self, index_url: str, *, collect_certification_documents: bool = False) -> None:
        super().__init__()
        self._index_url = index_url
        self._submission_url = index_url.removesuffix("-index.htm") + ".txt"
        self.titles: list[str] = []
        self.complete = False
        self.is_native = False
        self._in_head = False
        self._in_body = False
        self._body_closed = False
        self._text: list[str] | None = None
        self._link: bool | None = None
        self._closed_link = False
        self._nested_link = False
        self._containers: list[str] = []
        self._sections: list[tuple[str, tuple[int, int]]] = []
        self._native_link = False
        self._in_filer = False
        self._native_filer = False
        self._native_closed = False
        self._native_invalid = False
        self._form_group_depth = 0
        self._form_field: tuple[Literal["heading", "value"], list[str]] | None = None
        self._expect_report_end = False
        self._report_ends: list[str | None] = []
        self._collect_certification_documents = collect_certification_documents
        self._document_tables = 0
        self._in_document_table = False
        self._document_invalid = False
        self._document_rows: list[tuple[list[str], list[str]]] = []
        self._document_row: tuple[list[str], list[str]] | None = None
        self._document_cell: list[str] | None = None

    def certification_only_documents(self, primary_document: str) -> bool:
        if self._document_tables != 1 or self._document_invalid:
            return False
        primary = []
        certifications = []
        for cells, links in self._document_rows:
            if len(cells) != 5 or len(links) != 1:
                return False
            seq, label, _, kind, _ = cells
            link = links[0].removeprefix("/ix?doc=")
            url = urljoin(self._index_url, link)
            name = url.rsplit("/", 1)[-1]
            if url != self._index_url.rsplit("/", 1)[0] + "/" + name:
                return False
            if kind == "10-K/A" and seq == "1":
                primary.append(name)
            elif kind in {"EX-31.1", "EX-31.2", "EX-31.A", "EX-31.B"}:
                certifications.append(kind)
            elif (
                kind == "GRAPHIC" and name.lower().endswith((".jpg", ".jpeg", ".png", ".gif"))
            ) or (
                not seq
                and not kind
                and label in {"Complete submission text file", "Complete submission files archive"}
                and url
                in {self._submission_url, self._submission_url.removesuffix(".txt") + ".zip"}
            ):
                continue
            else:
                return False
        return primary == [primary_document] and sorted(certifications) in (
            ["EX-31.1", "EX-31.2"],
            ["EX-31.A", "EX-31.B"],
        )

    def report_end(self) -> date:
        if len(self._report_ends) != 1 or (value := self._report_ends[0]) is None:
            raise ValueError("SEC filing index needs one Period of Report")
        day = date.fromisoformat(value)
        if day.isoformat() != value:
            raise ValueError("SEC Period of Report requires an ISO date")
        return day

    def _open_form_field(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        expect_end = self._expect_report_end
        self._expect_report_end = False
        self._form_field = None
        # The filing details precede document and filer sections.
        if tag != "div" or not self._in_body or self._sections:
            return
        if not self._form_group_depth:
            self._form_group_depth = int(("class", "formGrouping") in attrs)
            return
        if self._form_group_depth == 1:
            if expect_end and ("class", "info") in attrs:
                self._form_field = ("value", [])
            elif ("class", "infoHead") in attrs:
                self._form_field = ("heading", [])
        self._form_group_depth += 1

    def _close_form_field(self, tag: str) -> None:
        field = self._form_field
        self._form_field = None
        self._expect_report_end = False
        if tag != "div" or not self._form_group_depth:
            return
        self._form_group_depth -= 1
        if self._form_group_depth == 1 and field is not None:
            role, fragments = field
            value = "".join(fragments).strip()
            if role == "value":
                self._report_ends[-1] = value
            elif value == "Period of Report":
                self._report_ends.append(None)
                self._expect_report_end = True

    @property
    def has_submission(self) -> bool:
        return self._closed_link and self._link is None and not self._nested_link

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "head":
            self._in_head = True
        elif tag == "title" and self._in_head:
            self._text = []
        elif tag == "body":
            self._native_invalid |= self._in_body or self._body_closed
            self._in_body = True
        elif tag == "a" and self._in_body:
            self._nested_link |= self._link is not None
            hrefs = [value for key, value in attrs if key == "href"]
            self._link = (
                len(hrefs) == 1
                and (href := hrefs[0]) is not None
                and urljoin(self._index_url, href) == self._submission_url
            )
        if tag == "div" and ("id", "contentDiv") in attrs:
            self.is_native = True
            self._native_invalid |= (
                not self._in_body or bool(self._containers) or self._native_closed
            )
            self._containers.append(tag)
        elif self._containers and tag in _SEC_INDEX_CONTAINERS:
            if len(self._sections) == 3 and self._containers == ["div"] and tag == "div":
                self._in_filer = ("class", "filerDiv") in attrs
            self._containers.append(tag)
        self._open_form_field(tag, attrs)
        if (
            self._collect_certification_documents
            and tag == "table"
            and ("summary", "Document Format Files") in attrs
        ):
            self._document_tables += 1
            self._in_document_table = len(self._sections) == 1
        elif self._in_document_table:
            if tag == "table":
                self._document_invalid = True
            elif tag == "tr":
                self._document_invalid |= self._document_row is not None
                self._document_row = ([], [])
            elif tag == "td" and self._document_row is not None:
                self._document_invalid |= self._document_cell is not None
                self._document_cell = []
            elif tag == "a" and self._document_row is not None:
                self._document_row[1].extend(
                    value for key, value in attrs if key == "href" and value is not None
                )

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag not in _SEC_INDEX_CONTAINERS:
            super().handle_startendtag(tag, attrs)
        elif tag == "div" and ("id", "contentDiv") in attrs:
            self.is_native = self._native_invalid = True
        elif self._containers:
            self._native_invalid = True
        self._form_field = None
        self._expect_report_end = False

    def handle_endtag(self, tag: str) -> None:
        self._close_form_field(tag)
        if self._in_document_table:
            if tag == "td" and self._document_cell is not None and self._document_row is not None:
                self._document_row[0].append(" ".join("".join(self._document_cell).split()))
                self._document_cell = None
            elif tag == "tr" and self._document_row is not None:
                if self._document_row[0] or self._document_row[1]:
                    self._document_rows.append(self._document_row)
                self._document_invalid |= self._document_cell is not None
                self._document_row = None
            elif tag == "table":
                self._document_invalid |= self._document_row is not None
                self._in_document_table = False
        if tag == "head":
            self._in_head = False
            self._text = None
        elif tag == "title" and self._text is not None:
            self.titles.append(" ".join("".join(self._text).split()))
            self._text = None
        elif tag == "a" and self._link is not None:
            if self._link:
                self._closed_link = True
                self._native_link |= len(self._sections) == 1 and "table" in self._containers
            self._link = None
        elif tag == "body":
            self._native_invalid |= not self._in_body or bool(self._containers)
            if self._in_body:
                self._in_body = False
                self._body_closed = True
        elif tag == "html":
            self._native_invalid |= not self._native_closed
            if self._body_closed:
                self.complete = True
        if self._containers and tag in _SEC_INDEX_CONTAINERS:
            if tag != self._containers[-1]:
                self._native_invalid = True
            else:
                self._containers.pop()
                self._native_closed |= not self._containers
                if self._containers == ["div"]:
                    self._in_filer = False

    def handle_comment(self, data: str) -> None:
        name = data.strip()
        if name not in _SEC_INDEX_SECTIONS:
            return
        self.is_native = True
        if not self._containers or (name != _SEC_INDEX_SECTIONS[0] and self._containers != ["div"]):
            self._native_invalid = True
        self._sections.append((name, self.getpos()))

    def handle_data(self, data: str) -> None:
        if self._document_cell is not None:
            self._document_cell.append(data)
        if self._form_field is not None:
            self._form_field[1].append(data)
        if data.strip():
            self._expect_report_end = False
        if self._text is not None:
            self._text.append(data)
        elif self._in_filer and self.cdata_elem is None and any(c.isalnum() for c in data):
            self._native_filer = True

    def native_end(self, text: str) -> bool:
        if (
            self._native_invalid
            or not self._native_closed
            or not self._native_link
            or not self._native_filer
            or tuple(name for name, _ in self._sections) != _SEC_INDEX_SECTIONS
        ):
            return False
        lines = text.split("\n")
        # HTMLParser can also emit a comment event for a bogus declaration. Require
        # the template's literal comments at the parser's actual source positions.
        for name, (line, column) in self._sections:
            if not lines[line - 1][column:].startswith(f"<!-- {name} -->"):
                return False
        name, (line, column) = self._sections[-1]
        tail = "\n".join(lines[line - 1 :])[column:]
        return _SEC_INDEX_END.fullmatch(tail.removeprefix(f"<!-- {name} -->").strip()) is not None
