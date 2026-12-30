"""Acquire one complete official Cabinet Office confidence edition."""

from __future__ import annotations

import re
from datetime import UTC, date, datetime

from baibai_engine.data_collection.catalog import SourceDefinition
from baibai_engine.data_collection.provider_contracts import ProviderSpec
from baibai_engine.data_collection.providers.cao_consumer_confidence_document import (
    CONTENT_TYPE,
    LANDING,
    LANDING_TITLE,
    REQUEST_KEY,
    compact_label,
    download_url,
    metadata_url,
    read_monthly_confidence,
)
from baibai_engine.data_collection.providers.html import parse_html
from baibai_engine.data_collection.receipts.native_sources.documents import SourceDocument
from baibai_engine.data_collection.transport.context import (
    MAX_CSV_RESPONSE_BYTES,
    MAX_ZIP_RESPONSE_BYTES,
    FetchContext,
    HttpSession,
    IndicatorsProviderError,
    fetch_bytes,
)
from baibai_engine.primitives.time import JST


def _latest(body: bytes) -> tuple[date, date, str]:
    editions: list[tuple[date, date, str, int]] = []
    detail_labels = (
        "長期時系列表",
        "1-1",
        "二人以上の世帯(消費者態度指数)",
        compact_label(LANDING_TITLE),
    )
    for article in parse_html(body.decode("utf-8-sig")).walk():
        if article.tag != "article":
            continue
        links = [node for node in article.walk() if node.tag == "a"]
        details = [
            link
            for link in links
            if tuple(
                compact_label(node.text())
                for node in link.walk()
                if node.has_class("stat-separator")
            )
            == detail_labels
        ]
        if not details:
            continue
        labels = [
            compact_label(node.text())
            for node in article.walk()
            if node.tag == "li" and node.has_class("stat-resource_list-detail-item")
        ]
        period = re.search(
            r"/令和(元|\d+)年(?:\([^/]*\))?/(\d{1,2})月調査$",
            labels[1] if len(labels) >= 2 else "",
        )
        year = re.fullmatch(r"調査年月(\d{4})年", labels[2] if len(labels) >= 3 else "")
        publication = re.fullmatch(
            r"公開\(更新\)日(\d{4}-\d{2}-\d{2})", labels[3] if len(labels) >= 4 else ""
        )
        files = [
            match
            for link in links
            if link.attrs.get("data-file_type") == "EXCEL"
            and compact_label(link.text()) == "EXCEL"
            and (
                match := re.fullmatch(
                    r"/stat-search/file-download\?statInfId=(\d{12})&fileKind=0",
                    link.attrs.get("href", ""),
                )
            )
        ]
        if not (
            len(labels) >= 4
            and labels[0] == "消費動向調査"
            and labels[1].startswith("消費動向調査/")
            and period
            and year
            and publication
            and len(details) == len(files) == 1
            and details[0].attrs.get("data-value") == files[0][1]
        ):
            raise IndicatorsProviderError("consumer confidence has no dated original workbook")
        calendar_year = 2018 + (1 if period[1] == "元" else int(period[1]))
        month = date(calendar_year, int(period[2]), 1)
        published_on = date.fromisoformat(publication[1])
        editions.append((month, published_on, files[0][1], int(year[1])))
    if not editions:
        raise IndicatorsProviderError("consumer confidence monthly SA workbook missing")
    latest = max(editions, key=lambda item: item[:2])
    if sum(item[:2] == latest[:2] for item in editions) != 1:
        raise IndicatorsProviderError("ambiguous consumer confidence monthly edition")
    # Archived entries can have erroneous survey year labels. Only the chosen
    # current edition is acquired; never fall back to an older one on mismatch.
    month, published_on, infid, reported_year = latest
    if month.year != reported_year or published_on < month.replace(day=15):
        raise IndicatorsProviderError("consumer confidence listing period differs")
    return month, published_on, infid


class CaoConsumerConfidenceSource:
    spec = ProviderSpec(name="cao_consumer_confidence", retains_all_returned_periods=True)

    def fetch_document(
        self,
        source: SourceDefinition,
        *,
        end: date,
        session: HttpSession,
        context: FetchContext | None = None,
    ) -> SourceDocument:
        if source.source_url != LANDING:
            raise IndicatorsProviderError("wrong consumer confidence source")
        listing = fetch_bytes(
            session,
            LANDING,
            params=None,
            max_bytes=MAX_CSV_RESPONSE_BYTES,
            context=context,
            allow_redirects=False,
        )
        month, publication, infid = _latest(listing)
        if publication > min(end, datetime.now(JST).date()):
            raise IndicatorsProviderError(
                "latest consumer confidence edition outside requested publication date"
            )
        url = download_url(infid)
        body = fetch_bytes(
            session,
            url,
            params=None,
            max_bytes=MAX_ZIP_RESPONSE_BYTES,
            context=context,
            allow_redirects=False,
        )
        received = datetime.now(UTC)
        try:
            read_monthly_confidence(body, month)
        except ValueError as exc:
            raise IndicatorsProviderError(str(exc)) from exc
        return SourceDocument(
            source_id=source.source_id,
            request_key=REQUEST_KEY,
            source_url=url,
            fetched_at=received,
            payload=body,
            content_type=CONTENT_TYPE,
            metadata={
                "published_on": publication.isoformat(),
                "latest_observed_month": month.isoformat(),
                "stat_infid": infid,
                "listing_url": LANDING,
                "estat_metadata_url": metadata_url(infid),
            },
        )
