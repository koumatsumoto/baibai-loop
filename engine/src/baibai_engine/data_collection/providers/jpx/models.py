"""Transport values shared without importing HTTP machinery."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from urllib.parse import ParseResult, urlparse


class JPXAcquisitionError(RuntimeError):
    """A JPX source could not be acquired."""


@dataclass(frozen=True, slots=True)
class JPXResponse:
    requested_url: str
    received_at: datetime
    content_type: str
    body: bytes


def _disclosure_identity(parsed: ParseResult) -> tuple[str, str] | None:
    match = re.fullmatch(r"/disc/([0-9A-Z]{4})0/1401(\d{14})\.pdf", parsed.path)
    if (
        parsed.scheme != "https"
        or parsed.netloc != "www2.jpx.co.jp"
        or parsed.query
        or parsed.fragment
        or match is None
    ):
        return None
    return match[1], match[2]


def disclosure_identity(url: str) -> tuple[str, str]:
    """Identity in a retained JPX disclosure URL, not its publication date."""
    identity = _disclosure_identity(urlparse(url))
    if identity is None:
        raise ValueError("unsupported JPX financial PDF URL")
    return identity


def validate_jpx_url(url: str) -> None:
    parsed = urlparse(url)
    if parsed.scheme != "https" or (
        parsed.netloc != "www.jpx.co.jp" and _disclosure_identity(parsed) is None
    ):
        raise JPXAcquisitionError("JPX source must use https://www.jpx.co.jp/")
