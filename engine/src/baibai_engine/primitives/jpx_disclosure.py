"""Pure JPX disclosure URL identity, shared with receipt and observation readers."""

from __future__ import annotations

import re
from urllib.parse import ParseResult, urlparse


def parse_disclosure_identity(parsed: ParseResult) -> tuple[str, str] | None:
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
    identity = parse_disclosure_identity(urlparse(url))
    if identity is None:
        raise ValueError("unsupported JPX financial PDF URL")
    return identity
