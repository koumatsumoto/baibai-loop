"""Read security-class and explicit scope evidence from one fixed SEC primary filing."""

import io
import re
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from functools import cached_property
from hashlib import sha256
from typing import TYPE_CHECKING, Literal
from xml.etree import ElementTree as ET  # nosec B405

from baibai_engine.data_collection.provider_contracts import SEC_ORIGINAL_MAX_BYTES
from baibai_engine.data_collection.providers.nasdaq_symbols import US_PRIMARY_VENUES
from baibai_engine.data_collection.providers.sec_edgar import (
    SecEdgarQuery,
    SecPeriodicSubmissionMetadata,
)
from baibai_engine.data_collection.providers.sec_filing_archive import SecFilingDocumentQuery
from baibai_engine.machine_analysis.observations.financials.sec_companyfacts import (
    SEC_PARENT_EQUITY_COMPONENTS,
    SecFilingWitness,
    SecParentEquityScope,
    SecReportedDuration,
)
from baibai_engine.machine_analysis.observations.stocks.listing_master import ListingKey
from baibai_engine.primitives.stocks import PrimaryUSVenue

if TYPE_CHECKING:
    from baibai_engine.machine_analysis.observations.financials.us_sec_inputs import (
        SecListingIssuer,
    )

_IX = "{http://www.xbrl.org/2013/inlineXBRL}"
_XBRL = "{http://www.xbrl.org/2003/instance}"
_XHTML = "{http://www.w3.org/1999/xhtml}"
_NIL = "{http://www.w3.org/2001/XMLSchema-instance}nil"
_CIK_SCHEME = "http://www.sec.gov/CIK"
_DEI = re.compile(r"https?://xbrl\.sec\.gov/dei/[0-9]{4}(?:-[0-9]{2}-[0-9]{2})?")
_GAAP = re.compile(r"https?://fasb\.org/us-gaap/[0-9]{4}(?:-[0-9]{2}-[0-9]{2})?")
_OPERATING_SUBTOTAL_HEADING = (
    "operating profit (loss) (before general and administrative expenses):"
)
_OPERATING_SUBTOTAL_PROBE = re.compile(
    r"\s+".join(re.escape(word) for word in _OPERATING_SUBTOTAL_HEADING.split())
)
_PARENT_EQUITY_PROBE = re.compile(r"shareholders['’]\s+equity:")
_INERT_HTML_DOCTYPE = re.compile(r"<!DOCTYPE\s+html\s*>", re.IGNORECASE)
_DECLARATION = re.compile(r"<!\s*(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)
_NON_VISIBLE = re.compile(
    r"(?:^|;)\s*(?:display\s*:\s*none|visibility\s*:\s*(?:hidden|collapse))"
    r"\s*(?:!important\s*)?(?=;|$)",
    re.IGNORECASE,
)
_FIELD_NAMES = frozenset(
    {"Security12bTitle", "TradingSymbol", "SecurityExchangeName", "EntityRegistrantName"}
)
_PRIMARY_MIC: dict[str, PrimaryUSVenue] = {
    "nasdaq": "XNAS",
    "the nasdaq stock market": "XNAS",
    "nasdaq stock market": "XNAS",
    "nasdaq global market": "XNAS",
    "nasdaq global select market": "XNAS",
    "the nasdaq global select market": "XNAS",
    "the nasdaq stock market llc": "XNAS",
    "nasdaq stock market llc": "XNAS",
    "nyse": "XNYS",
    "new york stock exchange": "XNYS",
    "the new york stock exchange": "XNYS",
    "new york stock exchange llc": "XNYS",
    "nyse american": "XASE",
    "nyse american llc": "XASE",
    "nyseamer": "XASE",
    "nyse arca": "ARCX",
    "nyse arca inc": "ARCX",
    "nysearca": "ARCX",
    "cboe bzx": "BATS",
    "cboe bzx exchange": "BATS",
    "cboe bzx exchange inc": "BATS",
    "cboebzx": "BATS",
    "txse": "TXSE",
    "the texas stock exchange": "TXSE",
    "texas stock exchange": "TXSE",
    "texas stock exchange llc": "TXSE",
}
_COMMON = re.compile(
    r"^(?:(?:series [a-z0-9]+(?:-[a-z0-9]+)?\s+)?"
    r"(?:(?:class [a-z0-9]+(?:-[a-z0-9]+)?|voting|non[- ]?voting)\s+)*"
    r"(?:common (?:stock|shares?)|ordinary shares?)"
    r"|class [a-z0-9]+(?:-[a-z0-9]+)? - common stock)\b"
)
_CLASSES_IN_TITLE = re.compile(r"\bclass\s+([a-z0-9]+(?:-[a-z0-9]+)?)\b", re.IGNORECASE)
_WARRANT_CLASS = re.compile(
    r"(?:redeemable )?warrants?(?:,|$| to purchase\b)"
    r"|units?, each consisting of\b.*\b(?:ordinary shares?|common (?:shares?|stock))\b"
    r".*\bwarrants?\b"
)
_NON_COMMON = re.compile(
    r"\b(?:adrs?|adss?|deposit(?:ary|ory) (?:shares?|receipts?)|"
    r"preferred (?:shares?|stock)|preference shares?)\b"
)
_JUNIOR_SUBORDINATED_NOTES = re.compile(
    r"[0-9]+(?:\.[0-9]+)?% junior subordinated notes due [1-9][0-9]{3}"
)
_FRACTION = r"[1-9][0-9]*/[1-9][0-9]*"
_AMOUNT = (
    r"(?:[a-z]{2,3}\s*)?[$€£¥]?\s*(?:[0-9][0-9,]*(?:\.[0-9]+)?|\.[0-9]+)"
    rf"(?:\s+{_FRACTION})?"
)
_PAR_FIRST_COMMON = re.compile(rf"{_AMOUNT} par value common stock\.?")
_FRACTIONAL_CENTS = rf"(?:[0-9]+-)?{_FRACTION}\s+cents?"
# BCPC 2026 Q3 uses a decimal dollar par value followed by a hyphen and fraction.
_FRACTIONAL_DOLLAR_PAR = rf"\$0?\.[0-9]{{2}}-{_FRACTION}"
_PAR_CLAUSE = (
    rf"(?:(?:no|with no|without) par value(?: per share)?|"
    rf"(?:par|nominal) value(?: of)?\s+(?:{_AMOUNT}|{_FRACTIONAL_CENTS}|{_FRACTIONAL_DOLLAR_PAR})"
    r"(?: per share| \(per share\)| each)?|"
    rf"(?:of\s+)?{_AMOUNT}(?:\s+(?:par|nominal) value)(?: per share| each)?|"
    rf"of\s+{_AMOUNT}(?: per share| each))"
)
_PAR_VALUE = re.compile(
    r"(?:class [a-z0-9]+(?:-[a-z0-9]+)?(?:\s*[,;:–—-]?\s+|$))?"
    rf"(?:{_PAR_CLAUSE}(?:\s*\(voting\))?|\({_PAR_CLAUSE}\))?\.?"
)

_CLASS_VOTING_COMMON = re.compile(
    rf"class (?P<share_class>[a-z]) common stock \((?:voting|nonvoting)\), {_PAR_CLAUSE}\.?"
)

type SecCoverUnavailable = Literal[
    "not_yet_received", "unusable_filing_original", "no_matching_context", "ambiguous_context"
]


@dataclass(frozen=True, slots=True)
class SecFilingCoverCapture:
    """The complete, unencoded primary-document response, not an exhibit or rendered copy."""

    request_url: str
    response_url: str
    received_at: datetime
    status_code: int
    complete: bool
    redirected: bool
    body_sha256: str
    body: bytes = field(repr=False)


@dataclass(frozen=True, slots=True)
class SecCoverSecurity:
    issuer_cik: str
    accession: str
    context_ref: str
    symbol: str
    primary_mic: PrimaryUSVenue
    security_title: str
    exchange_label: str
    common_stock: bool | None
    received_at: datetime
    source_url: str
    body_sha256: str


def _parse_xhtml(raw: bytes) -> tuple[ET.Element, dict[str, str]]:
    # No remote resources, DTD subsets or entity declarations; one inert HTML DOCTYPE is fine.
    text = raw.decode("utf-8-sig")
    if "\x00" in text or _DECLARATION.search(_INERT_HTML_DOCTYPE.sub("", text, count=1)):
        raise ValueError("unsupported SEC filing declaration")
    parser = ET.iterparse(io.StringIO(text), events=("start-ns",))  # nosec B314
    namespaces: dict[str, str] = {}
    for _, (prefix, uri) in parser:
        if namespaces.setdefault(prefix, uri) != uri:
            raise ValueError("SEC filing changes namespace binding")
    return parser.root, namespaces  # type: ignore[attr-defined]


def _contexts(root: ET.Element) -> dict[str, str | None]:
    matched: dict[str, str | None] = {}
    for resources in root.iter(f"{_IX}resources"):
        for context in resources.findall(f"{_XBRL}context"):
            key = context.get("id")
            if not key:
                continue
            identifiers = context.findall(f"{_XBRL}entity/{_XBRL}identifier")
            issuer = None
            if len(identifiers) == 1 and identifiers[0].get("scheme") == _CIK_SCHEME:
                with suppress(ValueError):
                    issuer = SecEdgarQuery("submissions", (identifiers[0].text or "").strip()).cik
            matched[key] = None if key in matched else issuer
    return matched


def _hidden(node: ET.Element) -> bool:
    return (
        node.tag in (f"{_IX}header", f"{_IX}hidden", f"{_IX}resources", f"{_IX}exclude")
        or node.tag.removeprefix(_XHTML) in ("head", "script", "style", "template", "noscript")
        or "hidden" in node.attrib
        or node.get("aria-hidden", "").strip().lower() == "true"
        or _NON_VISIBLE.search(node.get("style", "")) is not None
    )


def _cover_fields(
    root: ET.Element, namespaces: dict[str, str], issuer: str
) -> dict[str, dict[str, set[str]]]:
    if root.tag not in ("html", f"{_XHTML}html"):
        return {}
    bodies = [node for node in root if node.tag in ("body", f"{_XHTML}body")]
    if len(bodies) != 1:
        return {}
    contexts = _contexts(root)
    stack = bodies
    fields: dict[str, dict[str, set[str]]] = {}
    while stack:
        node = stack.pop()
        if _hidden(node):
            continue
        if node.tag != f"{_IX}nonNumeric":
            stack.extend(node)
            continue
        context = node.get("contextRef", "")
        prefix, _, field_name = node.get("name", "").partition(":")
        if (
            not context
            or contexts.get(context) != issuer
            or field_name not in _FIELD_NAMES
            or not _DEI.fullmatch(namespaces.get(prefix, ""))
            or "continuedAt" in node.attrib
            or node.get(_NIL) in ("true", "1")
            or any(
                descendant is not node
                and (_hidden(descendant) or descendant.tag == f"{_IX}nonNumeric")
                for descendant in node.iter()
            )
        ):
            continue
        text = " ".join("".join(node.itertext()).split())
        if text:
            fields.setdefault(context, {}).setdefault(field_name, set()).add(text)
    return fields


def _entity_context_periods(
    root: ET.Element, contexts: dict[str, str | None], issuer: str
) -> dict[str, SecReportedDuration | date]:
    periods: dict[str, SecReportedDuration | date] = {}
    for resource in root.iter(f"{_IX}resources"):
        for context in resource.findall(f"{_XBRL}context"):
            ref = context.get("id", "")
            entity = context.find(f"{_XBRL}entity")
            period = context.find(f"{_XBRL}period")
            if (
                contexts.get(ref) != issuer
                or entity is None
                or [child.tag for child in entity] != [f"{_XBRL}identifier"]
                or period is None
                or len(context) != 2
            ):
                continue
            with suppress(ValueError):
                tags = [child.tag for child in period]
                if tags == [f"{_XBRL}startDate", f"{_XBRL}endDate"]:
                    periods[ref] = SecReportedDuration(
                        date.fromisoformat(period[0].text or ""),
                        date.fromisoformat(period[1].text or ""),
                    )
                elif tags == [f"{_XBRL}instant"]:
                    periods[ref] = date.fromisoformat(period[0].text or "")
    return periods


def _scope_text(value: str) -> str:
    return " ".join(value.translate(str.maketrans("“”‘’–—", "\"\"''--")).casefold().split())


def _note_blocks(node: ET.Element) -> list[str]:
    pieces: list[str] = []
    blocks: list[str] = []

    def flush() -> None:
        if text := _scope_text("".join(pieces)):
            blocks.append(text)
        pieces.clear()

    def walk(element: ET.Element) -> None:
        if _hidden(element):
            return
        block = element.tag.removeprefix(_XHTML) in {
            "div",
            "p",
            "br",
            "h1",
            "h2",
            "h3",
            "h4",
            "tr",
            "td",
        }
        if block:
            flush()
        pieces.append(element.text or "")
        for child in element:
            walk(child)
            pieces.append(child.tail or "")
        if block:
            flush()

    walk(node)
    flush()
    return blocks


def _explanatory_note(root: ET.Element) -> str | None:
    bodies = [node for node in root if node.tag in ("body", f"{_XHTML}body")]
    if root.tag not in ("html", f"{_XHTML}html") or len(bodies) != 1:
        return None
    blocks = _note_blocks(bodies[0])
    starts = [i for i, text in enumerate(blocks) if text == "explanatory note"]
    if len(starts) != 1 or any(
        re.match(r"part\s+(?:i|ii)(?:[.:\s-]|$)", text)
        or re.match(r"item\s+(?:[1-8]|9[a-c]?)(?:[.:\s-]|$)", text)
        or re.match(r"(?:consolidated\s+)?financial statements(?:[.:\s-]|$)", text)
        for text in blocks
    ):
        return None
    paragraphs: list[str] = []
    for text in blocks[starts[0] + 1 :]:
        if text in {"table of contents", "part iii", "part iv", "signatures"}:
            return " ".join(paragraphs) if paragraphs else None
        if text.replace(" ", "") and set(text.replace(" ", "")) == {"*"}:
            continue
        paragraphs.append(text)
        if sum(map(len, paragraphs)) > 4000:
            return None
    return None


def _description_text(root: ET.Element, fact: ET.Element) -> str | None:
    # Inline descriptions may continue in a visible paragraph. Only an unambiguous
    # chain of continuation elements is evidence, not a search for an arbitrary ID.
    values = []
    seen: set[str] = set()
    while True:
        if any(
            child.tag == f"{_IX}exclude" or child.get(_NIL) in {"true", "1"}
            for child in fact.iter()
        ):
            return None
        # Preserve boundaries between paragraphs and between continued sections.
        values.append(" ".join(_note_blocks(fact)))
        continuation = fact.get("continuedAt")
        if continuation is None:
            return _scope_text(" ".join(values)).removeprefix("explanatory note ").strip()
        if continuation in seen or len(seen) >= 8:
            return None
        seen.add(continuation)
        matches = [node for node in root.iter() if node.get("id") == continuation]
        if len(matches) != 1 or matches[0].tag != f"{_IX}continuation":
            return None
        fact = matches[0]


def _annual_amendment_note(
    note: str, original: SecPeriodicSubmissionMetadata, filed_on: date
) -> bool:
    """Two explicitly bounded scopes; an unmatched or additional clause is unresolved."""

    def long_date(value: date) -> str:
        return f"{value:%B} {value.day}, {value.year}".casefold()

    year = original.report_end.year
    period = re.escape(long_date(original.report_end))
    filed = re.escape(long_date(filed_on))
    company = r"[\w.,&'() -]{1,120}"
    proxy = (
        rf'{company} \(the "company"\) is filing this amendment no\. 1 '
        rf'\(this "amendment"\) to its annual report on form 10-k for the fiscal year '
        rf"ended {period}, "
        rf'as filed with the securities and exchange commission \(the "sec"\) on {filed} '
        rf'\(the "fiscal {year} form 10-k"\), solely to provide the remaining information required '
        r"by items 10-14 of part iii of form 10-k\. "
        r"except as it relates to the provision of such information, "
        r"this amendment does not reflect "
        rf"subsequent events occurring after the filing date of the fiscal {year} form 10-k or "
        rf"modify or update in any way disclosures made in the fiscal {year} form 10-k\. "
        r"pursuant to rule 12b-15 under the securities exchange act of 1934, as amended "
        r'\(the "exchange act"\), this amendment also contains new certifications of the company.s '
        r"principal executive officer and principal financial officer pursuant to section 302 "
        r"of the sarbanes-oxley act of 2002\. "
        r"because no financial statements are included in this amendment "
        r"and this amendment does not "
        r"contain or amend any disclosure with respect to items 307 or 308 of regulation s-k "
        r"promulgated by the sec under the exchange act, paragraphs 3, 4 and 5 of the section 302 "
        r"certifications have been omitted\. "
        r"in addition, because no financial statements are included in this amendment, new "
        r"certifications of the company.s principal executive officer and principal financial "
        r"officer pursuant to section 906 of the sarbanes-oxley act of 2002 are not required "
        r"to be included with this amendment\."
    )
    certification_scope = (
        r'this amendment no\. 1 \(the "amendment"\) to the annual report on form 10-k of '
        rf'{company} \(the "company"\) for the fiscal year ended {period}, originally filed with '
        rf'the securities and exchange commission \(the "sec"\) on {filed} '
        r'\(the "original filing"\), '
        r"is being filed solely for the purpose of filing revised versions of exhibits 31\.1 and "
        r'31\.2 \(the "exhibits"\) filed with the original filing\. '
        r"the company is filing revised exhibits solely in order to include in the certifications "
        r"set forth in the exhibits the language of revised paragraph 4\(b\), "
        r"which was inadvertently "
        r"omitted from the certifications when originally filed\. "
    )
    unchanged_disclosures = (
        r"the amendment does not reflect "
        r"events occurring after the date of the filing of the original filing or modify or update "
        r"any of the other disclosures contained therein in any way\. accordingly, the amendment "
        r"should be read in conjunction with the original filing\. "
    )
    certification_contents = (
        r"this amendment consists solely of the preceding cover page, this explanatory note, "
        r"the signature page and the revised certifications\. because no financial statements "
        r"have been included in this amendment, paragraph 3 of each of the certifications set "
        r"forth in the exhibits has been omitted\."
    )
    certs = "".join((certification_scope, unchanged_disclosures, certification_contents))
    return re.fullmatch(proxy, note) is not None or re.fullmatch(certs, note) is not None


def proves_nonfinancial_annual_amendment(
    capture: SecFilingCoverCapture,
    *,
    amendment: SecPeriodicSubmissionMetadata,
    original: SecPeriodicSubmissionMetadata,
    original_filing_date: date,
    cutoff: datetime,
) -> bool:
    if (
        amendment.form != "10-K/A"
        or original.form != "10-K"
        or amendment.issuer_cik != original.issuer_cik
        or amendment.report_end != original.report_end
        or amendment.accepted_at <= original.accepted_at
        or max(amendment.received_at, original.received_at) > cutoff
    ):
        return False
    parsed = _read_filing_cover(
        capture, filing=amendment, primary_document=amendment.primary_document, cutoff=cutoff
    )
    if isinstance(parsed, str):
        return False
    root, namespaces = parsed
    issuer = amendment.issuer_cik
    contexts = _entity_context_periods(root, _contexts(root), issuer)
    note = _explanatory_note(root)
    if note is None or not _annual_amendment_note(note, original, original_filing_date):
        return False
    descriptions = []
    types = []
    flags = []
    for node in root.iter():
        if node.tag not in {f"{_IX}nonNumeric", f"{_IX}nonFraction"}:
            continue
        prefix, _, field = node.get("name", "").partition(":")
        # An explicit statement of no changed financials must not coexist with
        # financial XBRL facts. DEI cover fields (shares/float) are not FY figures.
        if not _DEI.fullmatch(namespaces.get(prefix, "")):
            return False
        if field not in {
            "DocumentType",
            "AmendmentDescription",
            "AmendmentFlag",
            "DocumentFinStmtErrorCorrectionFlag",
        }:
            continue
        context = contexts.get(node.get("contextRef", ""))
        if not isinstance(context, SecReportedDuration) or context.end != amendment.report_end:
            return False
        value = _description_text(root, node)
        if value is None:
            return False
        if field == "DocumentType":
            types.append(value)
        elif field == "AmendmentDescription":
            descriptions.append(value)
        else:
            transform = node.get("format")
            transform_prefix, _, transform_name = (transform or "").partition(":")
            transform_namespace = namespaces.get(transform_prefix)
            fixed = transform_namespace in {
                "http://www.xbrl.org/inlineXBRL/transformation/2020-02-12",
                "http://www.xbrl.org/inlineXBRL/transformation/2022-02-16",
            }
            if field == "AmendmentFlag":
                if not (
                    (transform is None and value in {"true", "1"})
                    or (fixed and transform_name == "fixed-true" and value in {"", "true"})
                ):
                    return False
                flags.append(True)
            elif not (
                (transform is None and value in {"false", "0"})
                or (fixed and transform_name == "fixed-false" and value in {"", "false"})
                or (
                    transform_namespace == "http://www.sec.gov/inlineXBRL/transformation/2015-08-31"
                    and transform_name == "boolballotbox"
                    and value == "☐"
                )
            ):
                return False
    return types in (["10-k/a"], ["10-k"]) and descriptions == [note] and flags == [True]


def _usd_units(root: ET.Element, namespaces: dict[str, str]) -> dict[str, bool]:
    units: dict[str, bool] = {}
    for resource in root.iter(f"{_IX}resources"):
        for unit in resource.findall(f"{_XBRL}unit"):
            ref = unit.get("id", "")
            prefix, _, name = (
                (unit[0].text or "").partition(":") if len(unit) == 1 else ("", "", "")
            )
            units[ref] = (
                ref not in units
                and len(unit) == 1
                and unit[0].tag == f"{_XBRL}measure"
                and name == "USD"
                and namespaces.get(prefix) == "http://www.xbrl.org/2003/iso4217"
            )
    return units


def _gaap_fact(node: ET.Element, concept: str, namespaces: dict[str, str]) -> bool:
    prefix, _, local = node.get("name", "").partition(":")
    return (
        node.tag == f"{_IX}nonFraction"
        and local == concept
        and bool(_GAAP.fullmatch(namespaces.get(prefix, "")))
    )


def _row_label(row: ET.Element) -> str:
    for cell in row:
        if cell.tag.removeprefix(_XHTML) not in ("td", "th") or any(
            _hidden(node) for node in cell.iter()
        ):
            continue
        if text := " ".join("".join(cell.itertext()).split()).casefold():
            return text
    return ""


def _visible_statement_rows(
    root: ET.Element,
) -> tuple[set[ET.Element], list[list[ET.Element]]]:
    bodies = [node for node in root if node.tag in ("body", f"{_XHTML}body")]
    if root.tag not in ("html", f"{_XHTML}html") or len(bodies) != 1:
        return set(), []
    visible: set[ET.Element] = set()
    stack = bodies
    while stack:
        node = stack.pop()
        if _hidden(node):
            continue
        if node.tag.removeprefix(_XHTML) in ("table", "tr") or node.tag == f"{_IX}nonFraction":
            visible.add(node)
        stack.extend(node)
    tables = []
    for table in root.iter(f"{_XHTML}table"):
        if table not in visible:
            continue
        rows = [
            row
            for child in table
            for row in (
                child if child.tag.removeprefix(_XHTML) in ("thead", "tbody", "tfoot") else (child,)
            )
            if row.tag.removeprefix(_XHTML) == "tr" and row in visible
        ]
        tables.append(rows)
    return visible, tables


_TOTAL_EQUITY_CONCEPT = "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest"
_COMPETING_EQUITY_CONCEPTS = (
    "StockholdersEquity",
    "MinorityInterest",
    "RedeemableNoncontrollingInterestEquityCarryingAmount",
)
_SUBTOTAL_CONCEPTS = frozenset({"OperatingIncomeLoss", "GeneralAndAdministrativeExpense"})


def _scope_candidates(
    root: ET.Element, namespaces: dict[str, str]
) -> tuple[bool, set[str], set[str]]:
    """Collect only cheap necessary facts from the verified parsed primary."""
    totals: set[str] = set()
    competing: set[str] = set()
    subtotal_concepts: set[str] = set()
    for node in root.iter(f"{_IX}nonFraction"):
        concept = node.get("name", "").partition(":")[2]
        if concept in _SUBTOTAL_CONCEPTS and _gaap_fact(node, concept, namespaces):
            subtotal_concepts.add(concept)
        elif concept == _TOTAL_EQUITY_CONCEPT and _gaap_fact(node, concept, namespaces):
            totals.add(node.get("contextRef", ""))
        elif concept in _COMPETING_EQUITY_CONCEPTS and _gaap_fact(node, concept, namespaces):
            competing.add(node.get("contextRef", ""))
    return subtotal_concepts == _SUBTOTAL_CONCEPTS, totals, competing


def _pre_gna_operating_periods(
    root: ET.Element, namespaces: dict[str, str], issuer: str
) -> frozenset[SecReportedDuration]:
    """Recognize an expressly pre-G&A subtotal, not a general statement parser."""
    contexts = _contexts(root)
    periods = {
        ref: period
        for ref, period in _entity_context_periods(root, contexts, issuer).items()
        if isinstance(period, SecReportedDuration)
    }
    units = _usd_units(root, namespaces)
    # Include hidden occurrences in the set of competing facts. A visible subtotal
    # establishes scope only when every entity-wide occurrence for its period agrees.
    all_operating = tuple(
        node
        for node in root.iter(f"{_IX}nonFraction")
        if _gaap_fact(node, "OperatingIncomeLoss", namespaces)
    )
    if any(contexts.get(node.get("contextRef", "")) is None for node in all_operating):
        return frozenset()
    operating = {
        node: periods[node.get("contextRef", "")]
        for node in all_operating
        if node.get("contextRef", "") in periods
    }
    if not operating:
        return frozenset()
    visible, tables = _visible_statement_rows(root)
    subtotal_facts: set[ET.Element] = set()
    for rows in tables:
        labels = [_row_label(row) for row in rows]
        wanted = (
            _OPERATING_SUBTOTAL_HEADING,
            "total operating profit",
            "general and administrative expenses",
        )
        if any(labels.count(label) != 1 for label in wanted):
            continue
        heading, total, overhead = (labels.index(label) for label in wanted)
        if not heading < total < overhead or any(
            next(rows[i].iter(f"{_XHTML}table"), None) is not None
            for i in (heading, total, overhead)
        ):
            continue
        overhead_columns = {
            (node.get("contextRef"), node.get("unitRef"))
            for node in rows[overhead].iter(f"{_IX}nonFraction")
            if node in visible
            and _gaap_fact(node, "GeneralAndAdministrativeExpense", namespaces)
            and node.get(_NIL) not in ("true", "1")
            and not node.get("continuedAt")
        }
        subtotal_facts.update(
            node
            for node in rows[total].iter(f"{_IX}nonFraction")
            if node in operating
            and node in visible
            and units.get(node.get("unitRef", ""), False)
            and (node.get("contextRef"), node.get("unitRef")) in overhead_columns
            and node.get(_NIL) not in ("true", "1")
            and not node.get("continuedAt")
        )
    return frozenset(operating[node] for node in subtotal_facts) - frozenset(
        period for node, period in operating.items() if node not in subtotal_facts
    )


def _complete_parent_equity_dates(
    root: ET.Element,
    namespaces: dict[str, str],
    issuer: str,
    total_refs: set[str],
    competing_refs: set[str],
) -> frozenset[date]:
    """Prove the complete displayed parent portion; CompanyFacts owns the amounts."""
    # Every potentially relevant total in the exact same context is already
    # competing: no need to walk the entity periods or displayed statement.
    if not total_refs - competing_refs:
        return frozenset()
    instants = {
        ref: period
        for ref, period in _entity_context_periods(root, _contexts(root), issuer).items()
        if isinstance(period, date)
    }
    candidate_dates = {instants[ref] for ref in total_refs if ref in instants}
    # A competing direct parent or minority fact, including hidden facts and
    # alternative GAAP prefixes, excludes only its exact entity instant.
    competing_dates = {instants[ref] for ref in competing_refs if ref in instants}
    if not candidate_dates - competing_dates:
        return frozenset()
    units = _usd_units(root, namespaces)
    visible, tables = _visible_statement_rows(root)
    components = tuple(tag.removeprefix("us-gaap:") for tag in SEC_PARENT_EQUITY_COMPONENTS)
    tags = (*components, _TOTAL_EQUITY_CONCEPT)
    proven: set[date] = set()
    for table in tables:
        rows = [(row, _row_label(row).replace("’", "'")) for row in table]
        # Ignore only spacers, not a displayed but unlabeled numeric fact.
        rows = [
            (row, label)
            for row, label in rows
            if label or any(node in visible for node in row.iter(f"{_IX}nonFraction"))
        ]
        labels = [label for _, label in rows]
        if labels.count("shareholders' equity:") != 1:
            continue
        heading = labels.index("shareholders' equity:")
        section = rows[heading + 1 : heading + 7]
        if (
            len(section) != 6
            or "liabilities and shareholders' equity" not in labels[:heading]
            or "total liabilities" not in labels[:heading]
            or not section[0][1].startswith("preferred stock,")
            or not section[1][1].startswith("common stock,")
            or section[2][1]
            not in (
                "accumulated other comprehensive loss",
                "accumulated other comprehensive income",
            )
            or section[3][1] != "retained earnings"
            or section[4][1] != "total shareholders' equity"
            or section[5][1] != "total liabilities and shareholders' equity"
            or any(next(row.iter(f"{_XHTML}table"), None) is not None for row, _ in section)
        ):
            continue

        def valid_refs(row: ET.Element, concept: str) -> set[tuple[str, str]]:
            refs: dict[tuple[str, str], list[ET.Element]] = {}
            for node in row.iter(f"{_IX}nonFraction"):
                ref, unit = node.get("contextRef", ""), node.get("unitRef", "")
                if ref in instants and units.get(unit, False):
                    refs.setdefault((ref, unit), []).append(node)
            return {
                key
                for key, facts in refs.items()
                if len(facts) == 1
                and facts[0] in visible
                and _gaap_fact(facts[0], concept, namespaces)
                and facts[0].get(_NIL) not in ("true", "1")
                and not facts[0].get("continuedAt")
            }

        columns = [valid_refs(row, tag) for (row, _), tag in zip(section[:5], tags, strict=True)]
        proven.update(instants[ref] for ref, _ in set.intersection(*columns))
    return frozenset(proven - competing_dates)


def _venue(label: str) -> PrimaryUSVenue | None:
    return _PRIMARY_MIC.get(label.casefold().replace(",", "").replace(".", ""))


def _common_stock(title: str) -> bool | None:
    label = title.casefold()
    # A subordinate voting class remains an equity class; this is not evidence of equal rights.
    if re.fullmatch(r"class [a-z0-9]+(?:-[a-z0-9]+)? subordinate voting shares", label):
        return True
    if label == "no par value common stock" or _PAR_FIRST_COMMON.fullmatch(label):
        return True
    if _CLASS_VOTING_COMMON.fullmatch(label):
        return True
    if match := _COMMON.match(label):
        suffix = label[match.end() :].lstrip(" ,;:–—-\u2011")
        return True if _PAR_VALUE.fullmatch(suffix) else None
    if label == "rights, each right convertible into one-twentieth of one share of common stock":
        return False
    if _JUNIOR_SUBORDINATED_NOTES.fullmatch(label):
        return False
    return False if _WARRANT_CLASS.match(label) or _NON_COMMON.search(label) else None


def _read_filing_cover(
    capture: SecFilingCoverCapture,
    *,
    filing: SecFilingWitness | SecPeriodicSubmissionMetadata,
    primary_document: str,
    cutoff: datetime,
) -> tuple[ET.Element, dict[str, str]] | SecCoverUnavailable:
    if any(
        stamp.utcoffset() is None for stamp in (capture.received_at, cutoff, filing.accepted_at)
    ):
        raise ValueError("SEC cover evidence clocks require a timezone offset")
    received = capture.received_at.astimezone(UTC)
    if received > cutoff.astimezone(UTC):
        return "not_yet_received"
    query = SecFilingDocumentQuery(filing.issuer_cik, filing.accession, primary_document)
    url = query.url
    published_at = filing.published_at if isinstance(filing, SecFilingWitness) else None
    if (
        received < filing.accepted_at.astimezone(UTC)
        or (
            published_at is not None
            and (published_at.utcoffset() is None or received < published_at.astimezone(UTC))
        )
        or capture.request_url != url
        or capture.response_url != url
        or capture.status_code != 200
        or capture.complete is not True
        or capture.redirected is not False
        or not (0 < len(capture.body) <= SEC_ORIGINAL_MAX_BYTES)
        or sha256(capture.body).hexdigest() != capture.body_sha256
    ):
        return "unusable_filing_original"
    try:
        return _parse_xhtml(capture.body)
    except (ET.ParseError, ValueError):
        return "unusable_filing_original"


def is_sec_filing_cover_original(
    capture: SecFilingCoverCapture,
    *,
    filing: SecFilingWitness | SecPeriodicSubmissionMetadata,
    primary_document: str,
    cutoff: datetime,
) -> bool:
    """Reject a successful HTTP landing/error page without inferring share eligibility."""
    parsed = _read_filing_cover(
        capture,
        filing=filing,
        primary_document=primary_document,
        cutoff=cutoff,
    )
    if isinstance(parsed, str):
        return False
    root, _ = parsed
    issuer = SecEdgarQuery("submissions", filing.issuer_cik).cik
    return issuer in _contexts(root).values()


@dataclass(frozen=True)
class SecFilingCoverReader:
    """Read one original at one cutoff; each security still needs its own exact context."""

    capture: SecFilingCoverCapture
    filing: SecFilingWitness
    primary_document: str
    cutoff: datetime
    listing_keys: frozenset[ListingKey] | None = None

    @cached_property
    def _evidence(
        self,
    ) -> (
        tuple[dict[str, dict[str, set[str]]], frozenset[SecReportedDuration], frozenset[date]]
        | SecCoverUnavailable
    ):
        parsed = _read_filing_cover(
            self.capture,
            filing=self.filing,
            primary_document=self.primary_document,
            cutoff=self.cutoff,
        )
        if isinstance(parsed, str):
            return parsed
        root, namespaces = parsed
        issuer = SecEdgarQuery("submissions", self.filing.issuer_cik).cik
        fields = _cover_fields(root, namespaces, issuer)
        # Use the same verified parse as the listing cover; cheap structural
        # gates within the proofs exclude ordinary filings without changing scope.
        subtotal_possible, total_refs, competing_refs = _scope_candidates(root, namespaces)
        parent_possible = bool(total_refs - competing_refs)
        # A displayed heading may cross spans or use character references and
        # different capitalization. One transient text projection is a cheap
        # superset of exact visible rows; only the proofs establish their scope.
        text = "".join(root.itertext()).casefold() if subtotal_possible or parent_possible else ""
        subtotals = (
            _pre_gna_operating_periods(root, namespaces, issuer)
            if subtotal_possible and _OPERATING_SUBTOTAL_PROBE.search(text)
            else frozenset()
        )
        parent_equity = (
            _complete_parent_equity_dates(root, namespaces, issuer, total_refs, competing_refs)
            if parent_possible and _PARENT_EQUITY_PROBE.search(text)
            else frozenset()
        )
        return fields, subtotals, parent_equity

    @property
    def operating_income_subtotals(self) -> frozenset[SecReportedDuration]:
        evidence = self._evidence
        return frozenset() if isinstance(evidence, str) else evidence[1]

    def parent_equity_scope(self, report_end: date) -> SecParentEquityScope | None:
        evidence = self._evidence
        if isinstance(evidence, str) or report_end not in evidence[2]:
            return None
        return SecParentEquityScope(
            SecEdgarQuery("submissions", self.filing.issuer_cik).cik,
            self.filing.accession,
            report_end,
        )

    def _compact_match(
        self,
        association: SecListingIssuer,
        fields_by_context: dict[str, dict[str, set[str]]],
    ) -> tuple[str, str, str, str] | SecCoverUnavailable:
        # The fixed market roster must exclude a separate listing of this bare symbol.
        # This is a cover spelling only; it never changes directory or issuer binding.
        symbol = association.compact_filing_cover_symbol
        if (
            symbol is None
            or self.listing_keys is None
            or association.listing_key not in self.listing_keys
            or ("XNYS", symbol) in self.listing_keys
        ):
            return "no_matching_context"
        matches = [
            (context, fields)
            for context, fields in fields_by_context.items()
            if symbol in fields.get("TradingSymbol", set())
        ]
        if len(matches) != 1:
            return "ambiguous_context" if matches else "no_matching_context"
        context, fields = matches[0]
        symbols = fields["TradingSymbol"]
        exchanges = fields.get("SecurityExchangeName", set())
        titles = fields.get("Security12bTitle", set())
        if any(len(values) > 1 for values in (symbols, exchanges, titles)):
            return "ambiguous_context"
        if not exchanges or not titles:
            return "no_matching_context"
        exchange, title = next(iter(exchanges)), next(iter(titles))
        match = _CLASS_VOTING_COMMON.fullmatch(title.casefold())
        if (
            _venue(exchange) != "XNYS"
            or match is None
            or match["share_class"].upper() != symbol[-1]
        ):
            return "no_matching_context"
        return context, symbol, exchange, title

    def observe(self, association: SecListingIssuer) -> SecCoverSecurity | SecCoverUnavailable:
        primary_mic = association.listing_key[0]
        reported = association.reported_ticker.symbol
        if primary_mic not in US_PRIMARY_VENUES or not reported or reported != reported.strip():
            raise ValueError("SEC cover requires an exact primary venue and SEC symbol")
        issuer = SecEdgarQuery("submissions", self.filing.issuer_cik).cik
        candidates = association.filing_cover_symbols
        if association.issuer_cik != issuer or not candidates:
            return "no_matching_context"
        evidence = self._evidence
        if isinstance(evidence, str):
            return evidence
        fields_by_context, _, _ = evidence
        matches = []
        bound_token_present = False
        for context, fields in fields_by_context.items():
            symbols = fields.get("TradingSymbol", set())
            exchanges = fields.get("SecurityExchangeName", set())
            titles = fields.get("Security12bTitle", set())
            bound_symbols = symbols.intersection(candidates)
            # BAX 2026 Q3 includes the venue in the tagged symbol itself. Only
            # the exact NYSE suffix corroborated by this context's venue is an alias.
            if primary_mic == "XNYS":
                bound_symbols.update(
                    candidate for candidate in candidates if f"{candidate} (NYSE)" in symbols
                )
            if not bound_symbols:
                continue
            bound_token_present = True
            if not any(_venue(label) == primary_mic for label in exchanges):
                continue
            if any(len(values) > 1 for values in (symbols, exchanges, titles)):
                return "ambiguous_context"
            if titles:
                matches.append(
                    (context, next(iter(bound_symbols)), next(iter(exchanges)), next(iter(titles)))
                )
        # Never use a compact spelling to repair a contradictory or incomplete
        # exact/punctuated token. The old cover path remains authoritative.
        if not matches and not bound_token_present:
            compact = self._compact_match(association, fields_by_context)
            if isinstance(compact, str):
                return compact
            matches.append(compact)
        if len(matches) != 1:
            return "ambiguous_context" if matches else "no_matching_context"
        context, symbol, exchange, title = matches[0]
        common = _common_stock(title)
        if common is None and symbol == reported:
            # R's exact cover title begins with the visibly reported registrant name.
            registrants = {
                name.casefold()
                for fields in fields_by_context.values()
                for name in fields.get("EntityRegistrantName", set())
            }
            if len(registrants) == 1:
                prefix = f"{next(iter(registrants))} "
                label = title.casefold()
                if label.startswith(prefix) and _common_stock(label.removeprefix(prefix)) is True:
                    common = True
        if symbol != reported and (
            common is not True
            or any(
                share_class.upper() != symbol[-1]
                for share_class in _CLASSES_IN_TITLE.findall(title)
            )
        ):
            return "no_matching_context"
        return SecCoverSecurity(
            issuer,
            self.filing.accession,
            context,
            symbol,
            primary_mic,
            title,
            exchange,
            common,
            self.capture.received_at.astimezone(UTC),
            self.capture.request_url,
            self.capture.body_sha256,
        )
