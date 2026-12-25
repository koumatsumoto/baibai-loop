"""Interpret explicitly announced Nasdaq same-symbol noninheritance, not all corporate actions."""

from __future__ import annotations

import base64
import re
from datetime import date, datetime
from decimal import Decimal
from hashlib import sha256
from html.parser import HTMLParser
from typing import Annotated, Literal, Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

type Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]

_URL = re.compile(r"https://www\.nasdaqtrader\.com/TraderNews\.aspx\?id=(ECA|DTN)(\d{4}-\d+)")
_SYMBOL = r"[A-Z][A-Z0-9.\-]*"
_DATE = r"[A-Z][a-z]+ \d{1,2}, \d{4}"
_CUSIP = r"[A-Z0-9]{9}"


class _Text(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []

    def handle_data(self, data: str) -> None:
        self.parts.append(data)


def _receipt_text(body: bytes) -> str:
    parser = _Text()
    parser.feed(body.decode("utf-8"))
    parser.close()
    return " ".join(" ".join(parser.parts).split())


def _one(pattern: str, text: str) -> re.Match[str]:
    matches = tuple(re.finditer(pattern, text))
    if len(matches) != 1:
        raise ValueError("Nasdaq notice wording or field is unconfirmed")
    return matches[0]


def _session(text: str) -> date:
    return datetime.strptime(text + " +0000", "%B %d, %Y %z").date()


def security_name_key(text: str) -> str:
    # Exact company name modulo punctuation and an explicit ordinary-stock suffix.
    return re.sub(r"[^a-z0-9]", "", re.sub(r"\s+common stock$", "", text, flags=re.I).lower())


class NoticeReceipt(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    url: str
    received_at: AwareDatetime
    http_status: Literal[200]
    sha256: Digest
    body_base64: str

    @model_validator(mode="after")
    def verify(self) -> Self:
        if _URL.fullmatch(self.url) is None:
            raise ValueError("only explicit public Nasdaq ECA/DTN notices are supported")
        body = base64.b64decode(self.body_base64, validate=True)
        if not body or sha256(body).hexdigest() != self.sha256:
            raise ValueError("Nasdaq notice bytes differ from receipt")
        return self

    @property
    def text(self) -> str:
        return _receipt_text(base64.b64decode(self.body_base64, validate=True))


class SymbolReuse(BaseModel):
    """The old ticker history must not be used; the named other predecessor is not imported."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    symbol: str
    old_security: str
    old_cusip: str
    new_security: str
    new_cusip: str
    predecessor_symbol: str
    effective_session: date
    old_history_carries: Literal[False] = False
    predecessor_history_carries: Literal[True] = True
    merger_share_ratio: Decimal


def parse_symbol_reuse(dtn: NoticeReceipt, eca: NoticeReceipt) -> SymbolReuse:
    """Support the explicit notice form, not an inferred or exhaustive action directory."""
    dtn_url, eca_url = _URL.fullmatch(dtn.url), _URL.fullmatch(eca.url)
    if dtn_url is None or eca_url is None or dtn_url[1] != "DTN" or eca_url[1] != "ECA":
        raise ValueError("symbol reuse requires a Data Technical News and matching Equity Alert")
    text = dtn.text
    if not re.search(rf"ECA\s*#\s*{re.escape(eca_url[2])}\b", text):
        raise ValueError("DTN has no matching ECA reference")
    change = _one(
        rf"history should NOT carry over from the current ({_SYMBOL}) to the new "
        rf"({_SYMBOL}) effective (?:[A-Z][a-z]+, )?({_DATE})\. "
        rf"The history from ({_SYMBOL}) should carry over to ({_SYMBOL}) effective ({_DATE})",
        text,
    )
    symbol, new_symbol, effective, predecessor, renamed, predecessor_date = change.groups()
    session = _session(effective)
    if (
        symbol != new_symbol
        or symbol != renamed
        or predecessor == symbol
        or _session(predecessor_date) != session
    ):
        raise ValueError("ambiguous Nasdaq symbol reuse")
    alert = eca.text
    old = _one(
        rf"Company Name/Issue:\s*(.*?)\s+CUSIP#:\s*({_CUSIP})\s+Symbol:\s*({_SYMBOL})\s+"
        rf"Last Trading Date:\s*({_DATE})\s+"
        rf"Marketplace Effective Date for Suspension:\s*({_DATE})\s+"
        rf"Merger Consideration:\s*(\d+(?:\.\d+)?) shares? of .*?"
        rf"\(({_SYMBOL})\) for each share held",
        alert,
    )
    new = _one(
        rf"Current Company Name & Issue Type:\s*(.*?)\s+New Company Name & Issue Type:\s*(.*?)\s+"
        rf"CUSIP:\s*({_CUSIP})\s+Current Symbol:\s*({_SYMBOL})\s+New Symbol:\s*({_SYMBOL})\s+"
        rf"Marketplace Effective Date for Name/Symbol Change:\s*({_DATE})",
        alert,
    )
    old_name, old_cusip, old_symbol, end, suspended, ratio, exchanged_for = old.groups()
    _predecessor_name, new_name, new_cusip, renamed_from, renamed_to, renamed_on = new.groups()
    if (
        old_symbol != symbol
        or renamed_to != symbol
        or renamed_from != predecessor
        or exchanged_for != predecessor
        or old_cusip == new_cusip
        or _session(end) >= session
        or _session(suspended) != session
        or _session(renamed_on) != session
        or not security_name_key(old_name)
        or not security_name_key(new_name)
        or security_name_key(old_name) == security_name_key(new_name)
        or Decimal(ratio) <= 0
    ):
        raise ValueError("ECA does not establish the same security replacement as DTN")
    return SymbolReuse(
        symbol=symbol,
        old_security=old_name,
        old_cusip=old_cusip,
        new_security=new_name,
        new_cusip=new_cusip,
        predecessor_symbol=predecessor,
        effective_session=session,
        merger_share_ratio=Decimal(ratio),
    )
