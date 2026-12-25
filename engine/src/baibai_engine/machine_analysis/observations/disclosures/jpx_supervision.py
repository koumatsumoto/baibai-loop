"""Classify explicit JPX designation reason notices, not the outcome of an offer."""

from __future__ import annotations

import io
import re
import unicodedata

from pypdf import PdfReader
from pypdf.errors import PdfReadError

from baibai_engine.data_collection.providers.jpx.supervision import CHECK, SupervisionRow
from baibai_engine.machine_analysis.observations.disclosures.jpx_models import ReasonKind


def classify_reason(content: bytes, row: SupervisionRow) -> ReasonKind:
    if row.flag != CHECK:
        return "unknown"
    try:
        pages = PdfReader(io.BytesIO(content)).pages
        text = "".join(
            re.sub(r"\s+", "", unicodedata.normalize("NFKC", page.extract_text() or ""))
            for page in pages
        )
    except (PdfReadError, ValueError, UnicodeError):
        return "unknown"
    return classify_reason_text(text, row)


def classify_reason_text(text: str, row: SupervisionRow) -> ReasonKind:
    if row.flag != CHECK:
        return "unknown"
    text = re.sub(r"\s+", "", unicodedata.normalize("NFKC", text))
    day = row.designated_on
    designation = rf"{day.year}年0?{day.month}月0?{day.day}日"
    # Single-stock notices say コード:XXXX. The maintenance notice lists
    # several codes beside their market names; never add unlisted PDF rows.
    code = re.escape(row.ticker)
    identity = (
        rf"(?:コード:?{code}(?:[,、]|市場区分|\))|{code}(?:プライム|スタンダード|グロース)市場)"
    )
    if "監理銘柄(確認中)の指定について" not in text or not re.search(designation, text):
        return "unknown"
    public_offer = "公開買付者" in text and "公開買付け成立後の上場廃止に向けた手続き" in text
    maintenance = "改善期間内に上場維持基準に適合しない場合" in text
    if public_offer and not maintenance and re.search(identity, text):
        return "nonpublic_related"
    # Multi-company maintenance tables can have a PDF text extraction order
    # that separates the market cell from its code (e.g. JPX 5380). This is
    # only other-status evidence; it must never establish a nonpublic event.
    if (
        maintenance
        and not public_offer
        and (
            re.search(identity, text)
            or (
                "銘柄(株式)コード市場区分" in text
                and re.search(rf"(?<![0-9A-Z]){code}(?![0-9A-Z])", text)
            )
        )
    ):
        return "other"
    return "unknown"
