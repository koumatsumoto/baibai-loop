"""固定したEDGARの公開索引と会計期間を、取得から独立して固定する。"""

import json
import re
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from hashlib import sha256
from html.parser import HTMLParser
from typing import Literal
from urllib.parse import urljoin

from httpx2 import Headers

from baibai_engine.data_collection.providers.sec_edgar import SecPeriodicSubmissionMetadata
from baibai_engine.machine_analysis.observations.financials.sec_companyfacts import (
    SecCompanyFactsCapture,
    SecFilingWitness,
    SecPublicFilingObservation,
    SecReportedDuration,
    sec_filing_index_url,
)
from baibai_engine.machine_analysis.observations.financials.sec_fiscal_observations import (
    SecFiscalQuarterInput,
    SecFiscalYearInput,
)

_SEC_INDEX_SECTIONS = ("START DOCUMENT DIV", "END DOCUMENT DIV", "START FILER DIV", "END FILER DIV")
_SEC_INDEX_CONTAINERS = {"a", "div", "table"}
_SEC_INDEX_END = re.compile(r"</div>\s*(?:</body>\s*)?(?:</html>)?", re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class SecFilingIndexCapture:
    """Original bytes and the capture operator's complete, single-hop HTTP metadata."""

    request_url: str
    response_url: str
    received_at: datetime
    status: int
    complete: bool
    redirected: bool
    body_sha256: str
    body: bytes = field(repr=False)
    headers: tuple[tuple[str, str], ...] = ()


class _IndexDocument(HTMLParser):
    """Recognize the SEC index title and the complete submission link in its body."""

    def __init__(self, index_url: str) -> None:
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


def read_sec_public_filing_index(
    capture: SecFilingIndexCapture,
    *,
    filing: SecFilingWitness | SecPeriodicSubmissionMetadata,
    cutoff: datetime,
) -> SecPublicFilingObservation | None:
    """Confirm the accession and its report end, not the initial dissemination time."""
    if any(stamp.utcoffset() is None for stamp in (capture.received_at, cutoff)):
        raise ValueError("SEC index receipt and cutoff require timezone offsets")
    observed_at = capture.received_at.astimezone(UTC)
    if observed_at > cutoff.astimezone(UTC):
        return None  # A future receipt provides neither positive nor negative evidence.
    url = sec_filing_index_url(filing.issuer_cik, filing.accession)
    if (
        capture.request_url != url
        or capture.response_url != url
        or capture.complete is not True
        or capture.redirected is not False
    ):
        raise ValueError("SEC filing index requires a complete, single-hop response")
    if type(capture.status) is not int or capture.status != 200:
        raise ValueError("SEC filing index was not received with HTTP 200")
    if type(capture.body) is not bytes or sha256(capture.body).hexdigest() != capture.body_sha256:
        raise ValueError("SEC filing index bytes do not match the receipt's SHA-256")
    if filing.accepted_at.utcoffset() is None or observed_at < filing.accepted_at.astimezone(UTC):
        raise ValueError("SEC public observation is before filing acceptance")
    published_at = filing.published_at if isinstance(filing, SecFilingWitness) else None
    if published_at is not None and (
        published_at.utcoffset() is None or observed_at < published_at.astimezone(UTC)
    ):
        raise ValueError("SEC public observation is before witnessed filing publication")
    headers = Headers(capture.headers)
    length = headers.get("Content-Length")
    transfer = headers.get("Transfer-Encoding")
    if (
        "Content-Range" in headers
        or headers.get("Content-Encoding", "identity").strip().lower() != "identity"
        or (transfer is not None and (transfer.strip().lower() != "chunked" or length is not None))
        or (length is not None and (length.strip().lstrip("0") or "0") != str(len(capture.body)))
    ):
        raise ValueError("incomplete, encoded or inconsistent original response")
    media = headers.get("Content-Type", "text/html").split(";", 1)[0].strip().lower()
    if media not in {"text/html", "application/xhtml+xml"}:
        raise ValueError("unsupported SEC filing index content type")
    text = capture.body.decode("utf-8", errors="replace")
    parser = _IndexDocument(url)
    parser.feed(text)
    parser.close()
    complete = parser.complete
    if parser.is_native:
        # Explicit outer tags cannot substitute for any part of recognized EDGAR content.
        optional_end = media == "text/html" and "Content-Type" in headers and length is not None
        complete = (complete or optional_end) and parser.native_end(text)
    if not (
        complete
        and parser.has_submission
        and parser.titles == [f"EDGAR Filing Documents for {filing.accession}"]
    ):
        raise ValueError("SEC filing index body is incomplete or identifies another accession")
    identity = json.dumps([url, observed_at.isoformat(), capture.body_sha256]).encode()
    return SecPublicFilingObservation(
        issuer_cik=filing.issuer_cik,
        accession=filing.accession,
        observed_at=observed_at,
        receipt_id=f"sec-index:{sha256(identity).hexdigest()}",
        index_url=url,
        report_end=parser.report_end(),
    )


type SecComparisonPeriods = tuple[str, SecReportedDuration, date, date] | SecReportedDuration


def pin_sec_fiscal_input(
    capture: SecCompanyFactsCapture,
    filing: SecFilingWitness,
    *,
    current: SecReportedDuration,
    comparison: SecComparisonPeriods,
    public_index: SecPublicFilingObservation | None,
) -> SecFiscalQuarterInput | SecFiscalYearInput:
    """Choose explicit comparable columns of the same filing, without inferring a period."""
    if isinstance(comparison, SecReportedDuration):
        if filing.form != "10-K":
            raise ValueError("annual comparison requires an original 10-K")
        return SecFiscalYearInput(capture, filing, current, comparison, public_index)
    if filing.form not in ("10-Q", "10-Q/A"):
        raise ValueError("quarterly comparison requires 10-Q or 10-Q/A")
    quarter, prior, current_fiscal_start, prior_fiscal_start = comparison
    return SecFiscalQuarterInput(
        capture,
        filing,
        quarter,
        current,
        prior,
        current_fiscal_start,
        prior_fiscal_start,
        public_index,
    )
