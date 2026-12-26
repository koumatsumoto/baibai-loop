"""Observe explicitly signed joint share-transfer plans, never their completion."""

from __future__ import annotations

import hashlib
import io
import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Literal

from pypdf import PdfReader
from pypdf.errors import PdfReadError

from baibai_engine.machine_analysis.observations.financials.pdf_statements import (
    disclosure_identity,
)
from baibai_engine.primitives.time import JST

_DATE = r"(20\d{2})年(\d{1,2})月(\d{1,2})日"
_TITLE = (
    "共同持株会社設立(株式移転)による経営統合に関する"
    "経営統合契約書の締結及び株式移転計画の作成に関するお知らせ"
)
_CONDITION = Literal["shareholder_approval", "regulatory_approval"]


@dataclass(frozen=True, slots=True)
class ListedSuccessorParticipant:
    ticker: str
    legal_name: str
    # Exact number of new ordinary shares offered per one old ordinary share.
    # An announced ratio is not a completed position conversion.
    successor_shares_per_old_ordinary_share: str


@dataclass(frozen=True, slots=True)
class ListedSuccessorPlanEvidence:
    source_ticker: str
    participants: tuple[ListedSuccessorParticipant, ...]
    source_url: str
    source_sha256: str
    disclosure_number: str
    received_at: datetime
    published_on: date
    initial_agreement_on: date
    successor_legal_name: str
    planned_effective_date: date
    planned_last_trading_date: date
    planned_delisting_date: date
    planned_listing_date: date
    listing_market: str
    conditions: tuple[_CONDITION, ...]


def _unique_groups(pattern: str, text: str) -> tuple[str, ...] | None:
    matches = list(re.finditer(pattern, text))
    return matches[0].groups() if len(matches) == 1 else None


def _day(pattern: str, text: str) -> date | None:
    parts = _unique_groups(pattern, text)
    if parts is None:
        return None
    try:
        return date(*(int(part) for part in parts))
    except ValueError:
        return None


def _one_page(pages: Sequence[str], marker: str) -> str | None:
    matches = [page for page in pages if marker in page]
    return matches[0] if len(matches) == 1 else None


def old_issuer_aliases(legal_names: Sequence[str]) -> list[str] | None:
    """Distinguish the old issuers whose ordinary shares enter the same plan."""
    aliases = [name.removeprefix("株式会社").removesuffix("株式会社") for name in legal_names]
    if any(not alias or alias == name for alias, name in zip(aliases, legal_names, strict=True)):
        return None
    return aliases if len(set(aliases)) == len(legal_names) else None


def _canonical_ratio(raw: str) -> str | None:
    ratio = Decimal(raw)
    if ratio <= 0:
        return None
    return format(ratio, "f").rstrip("0").rstrip(".") if "." in raw else str(ratio)


def _ordinary_terms(text: str, aliases: Sequence[str]) -> dict[str, str] | None:
    pattern = (
        "(" + "|".join(map(re.escape, aliases)) + ")の普通株式1株に対して"
        r"本共同持株会社の普通株式([0-9]+(?:\.[0-9]+)?)株"
    )
    matches = re.findall(pattern, text)
    if len(matches) != len(aliases) or {alias for alias, _ in matches} != set(aliases):
        return None
    result: dict[str, str] = {}
    for alias, raw in matches:
        ratio = _canonical_ratio(raw)
        if ratio is None:
            return None
        result[alias] = ratio
    return result


def _table_terms(raw_page: str, marker: str, aliases: Sequence[str]) -> dict[str, str] | None:
    # Preserve cell order and spaces; stripping whitespace would merge numeric
    # columns, so the table is an independent cross-check, never the sole basis.
    parties = "(" + "|".join(map(re.escape, aliases)) + ")"
    ratio = r"([0-9]+(?:\.[0-9]+)?)"
    cells = _unique_groups(
        re.escape(marker)
        + r"\s*"
        + parties
        + r"\s+"
        + parties
        + r"\s+株式移転比率\s+"
        + ratio
        + r"\s+"
        + ratio
        + r"(?=\s|$)",
        raw_page,
    )
    if cells is None or set(cells[:2]) != set(aliases):
        return None
    first, second = (_canonical_ratio(value) for value in cells[2:])
    if first is None or second is None:
        return None
    return {cells[0]: first, cells[1]: second}


def _parse_pages(
    raw_pages: Sequence[str], *, source_ticker: str
) -> (
    tuple[tuple[ListedSuccessorParticipant, ...], date, date, str, date, date, date, date, str]
    | None
):
    # This first, deliberately bounded shape is a signed amended joint plan.
    # It does not claim support for other combinations, amendments, or withdrawals.
    pages = [re.sub(r"\s+", "", page) for page in raw_pages]
    if len(pages) < 2 or _TITLE not in pages[0]:
        return None
    first = pages[0]
    header = first.split(_TITLE, 1)[0]
    published = _day(_DATE, header)
    names = re.findall(
        r"会社名(.+?)代表者名.*?\(コード番号([0-9A-Z]{4})東証"
        r"(?:プライム|スタンダード|グロース)\)",
        header,
    )
    if published is None or len(names) != 2 or len({ticker for _, ticker in names}) != 2:
        return None
    if source_ticker not in {ticker for _, ticker in names}:
        return None
    aliases = old_issuer_aliases([name for name, _ in names])
    if aliases is None:
        return None
    anchor = _day(_DATE + "に両社間で締結した経営統合に関する基本合意書", first)
    effective = _day(_DATE + r"\(以下「効力発生日」といいます。\)をもって", first)
    successor = _unique_groups(
        r"本株式移転により両社の完全親会社となる([^。、]+?株式会社)を設立すること", first
    )
    if (
        anchor is None
        or effective is None
        or successor is None
        or not anchor < published < effective
        or "経営統合契約書」といいます。)を締結するとともに、本株式移転に関する株式移転計画"
        not in first
        or "本株式移転計画」といいます。)を共同で作成" not in first
    ):
        return None
    successor_name = successor[0]
    if successor_name in {name for name, _ in names}:
        return None

    # The explanatory amendment and the binding allocation note must agree.
    # The prior and revised terms are separate, and the table must corroborate.
    second = pages[1]
    amendment = _unique_groups(
        r"公表した株式移転比率\(([^()]+)\)から変更し、([^。]+?)とすることといたしました。",
        second,
    )
    if amendment is None:
        return None
    prior_terms = _ordinary_terms(amendment[0], aliases)
    revised_terms = _ordinary_terms(amendment[1], aliases)
    if prior_terms is None or revised_terms is None or prior_terms == revised_terms:
        return None
    allocation = _one_page(pages, "(注1)本株式移転に係る株式の割当ての詳細")
    if allocation is None:
        return None
    raw_allocation = raw_pages[pages.index(allocation)]
    if (
        _table_terms(raw_allocation, "(変更前)", aliases) != prior_terms
        or _table_terms(raw_allocation, "(変更後)", aliases) != revised_terms
    ):
        return None
    note = _unique_groups(r"\(注1\)本株式移転に係る株式の割当ての詳細(.+?)\(注2\)", allocation)
    if note is None or "割当て交付する予定です" not in note[0]:
        return None
    if "優先株式" in note[0] or _ordinary_terms(note[0], aliases) != revised_terms:
        return None
    if not ("両社の株主総会の承認" in second and "関係当局の許認可の取得等を前提" in second):
        return None

    timeline = _one_page(pages, "東京証券取引所最終売買日(両社)")
    if timeline is None:
        return None
    planned_suffix = r"\([月火水木金土日]\)\(予定\)"
    last = _day("東京証券取引所最終売買日" + r"\(両社\)" + _DATE + planned_suffix, timeline)
    delist = _day("東京証券取引所上場廃止日" + r"\(両社\)" + _DATE + planned_suffix, timeline)
    scheduled = _day(
        "効力発生日" + r"\(本共同持株会社設立登記日\)" + _DATE + planned_suffix, timeline
    )
    listing = _day("本共同持株会社株式上場日" + _DATE + planned_suffix, timeline)
    market = _unique_groups(
        r"テクニカル上場が申請され、東京証券取引所(プライム|スタンダード|グロース)市場に上場する予定",
        "".join(pages),
    )
    if (
        last is None
        or delist is None
        or scheduled != effective
        or listing is None
        or market is None
        or not published < last < delist <= effective <= listing
    ):
        return None
    participants = tuple(
        sorted(
            (
                ListedSuccessorParticipant(ticker, name, revised_terms[alias])
                for alias, (name, ticker) in zip(aliases, names, strict=True)
            ),
            key=lambda item: item.ticker,
        )
    )
    return (
        participants,
        published,
        anchor,
        successor_name,
        effective,
        last,
        delist,
        listing,
        market[0],
    )


def extract_listed_successor_plan(
    content: bytes,
    *,
    source_url: str,
    received_at: datetime,
    as_of: date,
    known_at: datetime,
) -> ListedSuccessorPlanEvidence | None:
    """Recognize a signed, amended joint ordinary-share transfer with listing intended.

    A later receipt cannot backfill a historical decision. An observation is not
    listing approval, legal effectiveness, a share balance, or an execution.
    """
    source_ticker, disclosure_number = disclosure_identity(source_url)
    if received_at.utcoffset() is None or known_at.utcoffset() is None:
        raise ValueError("listed successor receipt and cutoff require a timezone")
    if received_at > known_at:
        return None
    try:
        pages = [
            unicodedata.normalize("NFKC", page.extract_text() or "")
            for page in PdfReader(io.BytesIO(content)).pages
        ]
    except (PdfReadError, ValueError, UnicodeError):
        return None
    terms = _parse_pages(pages, source_ticker=source_ticker)
    if terms is None:
        return None
    participants, published, anchor, name, effective, last, delist, listing, market = terms
    if published > min(as_of, received_at.astimezone(JST).date()):
        return None
    return ListedSuccessorPlanEvidence(
        source_ticker=source_ticker,
        participants=participants,
        source_url=source_url,
        source_sha256=hashlib.sha256(content).hexdigest(),
        disclosure_number=disclosure_number,
        received_at=received_at,
        published_on=published,
        initial_agreement_on=anchor,
        successor_legal_name=name,
        planned_effective_date=effective,
        planned_last_trading_date=last,
        planned_delisting_date=delist,
        planned_listing_date=listing,
        listing_market=market,
        conditions=("shareholder_approval", "regulatory_approval"),
    )
