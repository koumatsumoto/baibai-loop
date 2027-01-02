"""Identity of the small, explicitly curated official policy documents."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from typing import Literal
from zoneinfo import ZoneInfo

from baibai_engine.data_collection.providers.html import Node, parse_html

USTR = "world-us-ustr-2026-15181"
PIB_AUTO = "world-in-pli-auto-20261125"
NIST_CHIPS = "world-us-nist-chips-gf-20261209"


@dataclass(frozen=True, slots=True)
class PolicyDocumentSpec:
    url: str
    published_on: date
    edition: str
    kind: Literal["ustr", "pib", "nist"]


POLICY_DOCUMENTS = {
    USTR: PolicyDocumentSpec(
        "https://www.govinfo.gov/content/pkg/FR-2026-07-28/html/2026-15181.htm",
        date(2026, 7, 28),
        "91 FR 47318 / 2026-15181",
        "ustr",
    ),
    PIB_AUTO: PolicyDocumentSpec(
        "https://www.pib.gov.in/Pressreleaseshare.aspx?PRID=2341207&lang=2&reg=48",
        date(2026, 11, 25),
        "PIB PRID 2341207",
        "pib",
    ),
    NIST_CHIPS: PolicyDocumentSpec(
        "https://www.nist.gov/news-events/news/2026/12/"
        "department-commerce-announces-finalization-chips-rd-award-globalfoundries",
        date(2026, 12, 9),
        "NIST CHIPS R&D / 2026-12-09",
        "nist",
    ),
}


@dataclass(frozen=True, slots=True)
class PolicyDocumentText:
    text: str
    released_at: datetime | None = None


def _text(node: Node) -> str:
    return " ".join(node.text().split())


def read_policy_document(spec: PolicyDocumentSpec, body: bytes) -> PolicyDocumentText:
    """Check the official publication identity and isolate its native text region.

    The caller retains the unmodified entity body. This is not a generic news
    extractor: a different publication or unavailable native region must fail.
    """
    nodes = parse_html(body.decode("utf-8-sig")).walk()
    if spec.kind == "ustr":
        regions = [node for node in nodes if node.tag == "pre"]
        if len(regions) != 1:
            raise ValueError("USTR Federal Register text region missing or ambiguous")
        text = _text(regions[0])
        if not all(
            token in text
            for token in (
                "July 28, 2026",
                "[FR Doc No: 2026-15181]",
                "OFFICE OF THE UNITED STATES TRADE REPRESENTATIVE",
            )
        ):
            raise ValueError("USTR publication identity differs")
        return PolicyDocumentText(text)
    if spec.kind == "pib":
        headers = [node for node in nodes if node.attrs.get("id") == "thd1"]
        regions = [node for node in nodes if node.attrs.get("id") == "condiv"]
        if len(headers) != 1 or len(regions) != 1:
            raise ValueError("PIB publication regions missing or ambiguous")
        header = _text(headers[0])
        text = _text(regions[0])
        if (
            "25 NOV 2026 3:56PM" not in header
            or "Ministry of Heavy Industries" not in header
            or "PLI Scheme for Automobile and Auto Component Industry" not in text
        ):
            raise ValueError("PIB publication identity differs")
        return PolicyDocumentText(
            text,
            datetime(2026, 11, 25, 15, 56, tzinfo=ZoneInfo("Asia/Kolkata")),
        )
    titles = [
        _text(node) for node in nodes if node.tag == "h1" and node.has_class("nist-page__title")
    ]
    dates = [_text(node) for node in nodes if node.tag == "time"]
    paragraphs = [
        _text(node) for node in nodes if node.tag == "p" and "GlobalFoundries" in _text(node)
    ]
    if (
        titles
        != ["Department of Commerce Announces Finalization of CHIPS R&D Award with GlobalFoundries"]
        or "December 9, 2026" not in dates
        or len(paragraphs) != 1
    ):
        raise ValueError("NIST publication identity differs")
    # The page labels the release by date only, not the publication hour.
    return PolicyDocumentText(paragraphs[0])
