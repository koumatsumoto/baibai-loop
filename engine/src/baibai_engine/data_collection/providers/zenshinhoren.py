"""National Credit Guarantee Federation's reported guarantee and subrogation amounts."""

from __future__ import annotations

import hashlib
import re
import sqlite3
from datetime import UTC, date, datetime
from io import BytesIO
from unicodedata import normalize
from zoneinfo import ZoneInfo

from pypdf import PdfReader
from pypdf.errors import PdfReadError

from baibai_engine.data_collection.catalog import SourceDefinition
from baibai_engine.data_collection.provider_contracts import ProviderSpec
from baibai_engine.data_collection.providers.html import parse_html
from baibai_engine.data_collection.receipts.native_sources.documents import (
    SourceDocument,
    read_documents,
)
from baibai_engine.data_collection.transport.context import (
    MAX_CSV_RESPONSE_BYTES,
    FetchContext,
    HttpSession,
    IndicatorsProviderError,
    fetch_bytes,
)

LANDING = "https://www.zenshinhoren.or.jp/"
PDF = LANDING + "document/hosho_jisseki.pdf"
_ERA = r"(平成|令和)\s*(\d+|元)"
_TITLE = r"信用保証実績の推移について【令和(\d+|元)年(\d{1,2})月分】"
_YEAR = re.compile(rf"^{_ERA}\s*年度\s+(.+)$")
_MONTH = re.compile(rf"^(?:{_ERA}\s*年\s*)?(\d{{1,2}})\s*月(?:\s+(.+))?$")
_COLS = (
    "approvals_count",
    "approvals_amount",
    "outstanding_count",
    "outstanding_amount",
    "subrogation_count",
    "subrogation_amount",
)
_NUMBER = re.compile(r"(?:\d{1,3}(?:,\d{3})+|\d+)")
_RATIO = re.compile(r"\d+(?:\.\d+)?%")


def _year(era: str, number: str) -> int:
    return {"平成": 1988, "令和": 2018}[era] + (1 if number == "元" else int(number))


def _title_month(text: str) -> date | None:
    match = re.fullmatch(_TITLE, normalize("NFKC", text.strip()))
    return date(_year("令和", match[1]), int(match[2]), 1) if match else None


def _latest(body: bytes) -> tuple[date, date, str]:
    editions: set[tuple[date, date, str]] = set()
    for link in parse_html(body.decode("utf-8-sig")).walk():
        if link.tag != "a":
            continue
        url = link.attrs.get("href", "")
        if not re.fullmatch(re.escape(LANDING) + r"news/\d+/", url):
            continue
        descendants = link.walk()
        for node in descendants:
            if node.tag != "p" or not (month := _title_month(node.text())):
                continue
            clocks = [item.text().strip() for item in descendants if item.tag == "time"]
            if len(clocks) != 1:
                raise IndicatorsProviderError("missing guarantee statistics publication date")
            published = date.fromisoformat(clocks[0].replace(".", "-"))
            editions.add((month, published, url))
    if not editions:
        raise IndicatorsProviderError("no guarantee statistics announcement")
    latest = max(editions)
    if sum(edition[0] == latest[0] for edition in editions) != 1:
        raise IndicatorsProviderError("ambiguous guarantee statistics edition")
    return latest


def _verify_announcement(body: bytes, month: date, published: date) -> None:
    nodes = parse_html(body.decode("utf-8-sig")).walk()
    if not (
        any(node.tag == "h1" and _title_month(node.text()) == month for node in nodes)
        and any(
            node.has_class("p-news-date")
            and node.text().strip().startswith(published.strftime("%Y.%m.%d"))
            for node in nodes
        )
        and any(node.tag == "a" and node.attrs.get("href") == PDF for node in nodes)
    ):
        raise IndicatorsProviderError("guarantee announcement and PDF edition disagree")


def _values(raw: str) -> dict[str, int]:
    fields = raw.split()
    if len(fields) != 12 or any(
        not (_NUMBER if i % 2 == 0 else _RATIO).fullmatch(field) for i, field in enumerate(fields)
    ):
        raise ValueError("guarantee table row has unexpected amount/count/ratio columns")
    return dict(zip(_COLS, (int(field.replace(",", "")) for field in fields[::2]), strict=True))


def _points(text: str, latest: date) -> dict[str, object]:
    text = normalize("NFKC", text)
    compact = re.sub(r"\s+", "", text)
    if not all(
        header in compact
        for header in (
            "信用保証実績の推移",
            "全国信用保証協会連合会",
            "保証承諾",
            "保証債務残高",
            "代位弁済(元利合計)",
            "(百万円)",
        )
    ) or not re.search(r"保証承諾.*保証債務残高.*代位弁済\(元利合計\)", compact):
        raise ValueError("wrong guarantee statistics table, units or measure")
    fiscal = latest.year - (latest.month < 4)
    years: list[dict[str, object]] = []
    months: list[dict[str, object]] = []
    year_to_date: dict[str, object] | None = None
    year: int | None = None
    previous: date | None = None
    last_fiscal_year: int | None = None
    for line in text.splitlines():
        line = line.strip()
        if match := _YEAR.fullmatch(line):
            fy = _year(match[1], match[2])
            amount: dict[str, object] = {"fiscal_year": fy, **_values(match[3])}
            if fy > fiscal or (last_fiscal_year is not None and fy != last_fiscal_year + 1):
                raise ValueError("unexpected guarantee fiscal-year row")
            if fy == fiscal and latest.month != 3:
                if year_to_date is not None:
                    raise ValueError("duplicate current fiscal-year total")
                year_to_date = {"through_month": latest.isoformat(), **amount}
            else:
                years.append(amount)
                last_fiscal_year = fy
            continue
        match = _MONTH.fullmatch(line)
        if not match:
            continue
        if match[1]:
            year = _year(match[1], match[2])
        if year is None:
            raise ValueError("guarantee monthly row lacks calendar year")
        observed = date(year, int(match[3]), 1)
        if previous and observed != date(
            previous.year + (previous.month == 12), previous.month % 12 + 1, 1
        ):
            raise ValueError("duplicate or missing guarantee month")
        previous = observed
        if observed > latest:
            if match[4]:
                raise ValueError("guarantee monthly row exceeds advertised edition")
            continue
        if match[4] is None:
            raise ValueError("missing amount in reported guarantee month")
        months.append({"observed_month": observed.isoformat(), **_values(match[4])})
    if (
        not months
        or months[-1]["observed_month"] != latest.isoformat()
        or not years
        or last_fiscal_year != fiscal - (latest.month != 3)
        or (latest.month != 3 and year_to_date is None)
    ):
        raise ValueError("guarantee table periods differ from publication")
    return {"monthly": months, "fiscal_years": years, "fiscal_year_to_date": year_to_date}


def _read(body: bytes, latest: date) -> dict[str, object]:
    try:
        pages = PdfReader(BytesIO(body)).pages
        if len(pages) != 1:
            raise ValueError("unexpected number of guarantee statistics pages")
        return _points(pages[0].extract_text(extraction_mode="layout"), latest)
    except (PdfReadError, ValueError) as exc:
        raise IndicatorsProviderError("invalid guarantee statistics PDF") from exc


class ZenshinhorenCreditGuaranteeSource:
    spec = ProviderSpec(name="zenshinhoren_credit_guarantee", retains_all_returned_periods=True)

    def fetch_document(
        self,
        source: SourceDefinition,
        *,
        end: date,
        session: HttpSession,
        context: FetchContext | None = None,
    ) -> SourceDocument:
        if source.source_url != LANDING:
            raise IndicatorsProviderError("wrong guarantee statistics source")

        def get(url: str) -> bytes:
            return fetch_bytes(
                session,
                url,
                params=None,
                max_bytes=MAX_CSV_RESPONSE_BYTES,
                context=context,
                allow_redirects=False,
            )

        month, published, announcement = _latest(get(LANDING))
        if (
            published > min(end, datetime.now(ZoneInfo("Asia/Tokyo")).date())
            or published.replace(day=1) <= month
        ):
            raise IndicatorsProviderError("latest guarantee edition outside requested date")
        _verify_announcement(get(announcement), month, published)
        body = get(PDF)
        received = datetime.now(UTC)
        _read(body, month)
        return SourceDocument(
            source_id=source.source_id,
            request_key=published.isoformat(),
            source_url=PDF,
            fetched_at=received,
            payload=body,
            content_type="application/pdf",
            metadata={"latest_month": month.isoformat(), "announcement_url": announcement},
        )


def read_saved_credit_guarantees(
    connection: sqlite3.Connection, *, source_id: str, published_on: date, cutoff: datetime
) -> dict[str, object]:
    doc = next(
        read_documents(connection, source_id, request_key=published_on.isoformat(), cutoff=cutoff),
        None,
    )
    if doc is None:
        raise ValueError("no retained guarantee statistics edition by the requested cutoff")
    month = date.fromisoformat(str(doc.metadata["latest_month"]))
    return {
        "source_id": source_id,
        "publisher": "全国信用保証協会連合会",
        "scope": "全国の信用保証協会による保証対象（全中小企業ではない）",
        "amount_unit": "百万円",
        "count_unit": "件",
        "measures": {
            "approvals": "保証承諾（期間フロー）",
            "outstanding": "保証債務残高（末時点）",
            "subrogation": "代位弁済（元利合計の期間フロー）",
        },
        "latest_month": month.isoformat(),
        "published_on": doc.request_key,
        "received_at": doc.fetched_at.isoformat(),
        "source_url": doc.source_url,
        "announcement_url": doc.metadata["announcement_url"],
        "body_sha256": hashlib.sha256(doc.payload).hexdigest(),
        **_read(doc.payload, month),
    }
