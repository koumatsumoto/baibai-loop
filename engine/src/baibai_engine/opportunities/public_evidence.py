"""Public disclosure/statistics routes for reviewed stock assessments.

Authored evidence may cite other public HTTPS sources. Only this projection's
explicit routes become links; the original citation and signed record stay intact.
The browser independently applies the same exported route policy before linking.
"""

from __future__ import annotations

import re
from typing import TypedDict
from urllib.parse import unquote, urlsplit


class PublicSourceRoute(TypedDict, total=False):
    prefixes: tuple[str, ...]
    patterns: tuple[str, ...]
    canonical: bool


# Patterns describe an entire path, using syntax shared by Python and JavaScript.
PUBLIC_SOURCE_ROUTES: dict[str, PublicSourceRoute] = {
    "www.sec.gov": {"prefixes": ("/Archives/edgar/data/",)},
    "www.jpx.co.jp": {
        "prefixes": (
            "/markets/",
            "/listing/",
            "/equities/",
            "/corporate/",
            "/sicc/",
            "/news/",
            "/english/",
        ),
        "patterns": (
            r"/automation/markets/statistics-equities/daily/files/([0-9]{6})/stq_\1[0-9]{2}\.pdf",
        ),
    },
    "www2.jpx.co.jp": {"prefixes": ("/disc/", "/tseHpFront/")},
    "www.fsa.go.jp": {"prefixes": ("/policy/", "/news/", "/common/", "/en/")},
    "disclosure2.edinet-fsa.go.jp": {"prefixes": ("/guide/", "/weee", "/WEEE", "/WZEK")},
    "disclosure2dl.edinet-fsa.go.jp": {
        "patterns": (r"/searchdocument/pdf/S[0-9A-Z]{7}\.pdf",),
    },
    "www.federalreserve.gov": {
        "prefixes": (
            "/releases/",
            "/monetarypolicy/",
            "/newsevents/",
            "/publications/",
            "/econres/",
            "/feeds/",
        ),
    },
    "fred.stlouisfed.org": {"prefixes": ("/series/",)},
    "www.boj.or.jp": {
        "prefixes": ("/statistics/", "/research/", "/mopo/", "/announcements/", "/rss/", "/en/"),
    },
    "www.mof.go.jp": {
        "prefixes": (
            "/jgbs/",
            "/statistics/",
            "/policy/",
            "/tax_policy/",
            "/public_relations/",
            "/english/",
        ),
    },
    "www.ecb.europa.eu": {"prefixes": ("/stats/", "/press/", "/pub/", "/mopo/", "/rss/")},
    "www.pmi.spglobal.com": {
        "patterns": (r"/Public/Home/PressRelease/[0-9a-f]{32}",),
        "canonical": True,
    },
    "www.mhlw.go.jp": {
        "patterns": (
            r"/stf/newpage_[0-9]+\.html",
            r"/content/[0-9]{8}/[0-9]{9}\.pdf",
            r"/stf/seisakunitsuite/bunya/[a-zA-Z0-9_/-]+\.html",
        ),
        "canonical": True,
    },
    "www2.census.gov": {
        "patterns": (r"/retail/releases/historical/marts/adv[0-9]{2}(?:0[1-9]|1[0-2])\.pdf",),
        "canonical": True,
    },
    # Selected ETF public product and dated disclosure references only; no API or query links.
    "www.blackrock.com": {
        "patterns": (r"/jp/individual/ja/products/337792/ishares-nifty-50-etf",),
        "canonical": True,
    },
    "www.daiwa-am.co.jp": {
        "patterns": (
            r"/etf/funds/3536/",
            r"/etf/fund_details/233a/",
            r"/etf/faq/buying-and-selling/",
        ),
        "canonical": True,
    },
    "www.nomura-am.co.jp": {
        "patterns": (
            r"/fund/pros_gen/Y2141678\.pdf",
            r"/fund/monthly2/141678/M1141678_202609\.pdf",
        ),
        "canonical": True,
    },
    "www.ishares.com": {
        "patterns": (r"/us/products/239661/ishares-msci-indonesia-etf",),
        "canonical": True,
    },
    "www.rakuten-sec.co.jp": {
        "patterns": (r"/smartphone/us/special/india_stocks/", r"/web/special/blackrock_etf/"),
        "canonical": True,
    },
    "niftyindices.com": {
        "patterns": (r"/Index_Dashboard/Index_Dashboard_DEC2026\.pdf",),
        "canonical": True,
    },
    "ojk.go.id": {
        "patterns": (
            (
                r"/en/berita-dan-kegiatan/siaran-pers/Pages/OJK-Reaffirms-Commitment-to-Capital-"
                r"Market-Reform-and-Strengthening-Global-Investor-Confidence\.aspx"
            ),
        ),
        "canonical": True,
    },
    "www.federalregister.gov": {
        "patterns": (
            (
                r"/documents/[0-9]{4}/(?:0[1-9]|1[0-2])/(?:0[1-9]|[12][0-9]|3[01])/"
                r"[0-9]{4}-[0-9]{5}/[a-z0-9]+(?:-[a-z0-9]+)*"
            ),
        ),
        "canonical": True,
    },
}


def projected_public_permalink(value: str | None) -> str | None:
    """Project an already validated authored HTTPS citation, without rewriting it."""
    if value is None:
        return None
    url = urlsplit(value)
    route = PUBLIC_SOURCE_ROUTES.get(url.hostname or "")
    if (
        route is None
        or "?" in value
        or "#" in value
        or url.netloc.lower() not in (url.hostname, f"{url.hostname}:443")
        or re.search(r"%(?![0-9a-fA-F]{2})", url.path)
    ):
        return None
    try:
        decoded_path = unquote(url.path, errors="strict")
    except UnicodeDecodeError:
        return None
    if ".." in decoded_path.split("/") or "\\" in decoded_path:
        return None
    if route.get("canonical") and value != f"https://{url.hostname}{url.path}":
        return None
    if url.path.startswith(route.get("prefixes", ())) or any(
        re.fullmatch(pattern, url.path) for pattern in route.get("patterns", ())
    ):
        return value
    return None
