"""Select displayed, literal iXBRL facts for research, without interpreting accounts."""

import re
from collections.abc import Iterable
from datetime import date
from xml.etree import ElementTree as ET  # nosec B405

from baibai_engine.data_collection.provider_contracts import SEC_ORIGINAL_MAX_BYTES
from baibai_engine.data_collection.providers.sec_edgar import SecEdgarQuery
from baibai_engine.machine_analysis.observations.financials.sec_filing_cover import (
    _contexts,
    _hidden,
    _parse_xhtml,
)

_IX = "{http://www.xbrl.org/2013/inlineXBRL}"
_XBRL = "{http://www.xbrl.org/2003/instance}"
_XBRLDI = "{http://xbrl.org/2006/xbrldi}"
_XHTML = "{http://www.w3.org/1999/xhtml}"
_NIL = "{http://www.w3.org/2001/XMLSchema-instance}nil"
_FACT = {f"{_IX}nonFraction", f"{_IX}nonNumeric"}
_QNAME = re.compile(r"[A-Za-z_][\w.-]*:[A-Za-z_][\w.-]*", re.ASCII)


def _text(node: ET.Element) -> str:
    parts: list[str] = []
    stack = [(node, False)]
    while stack:
        item, tail = stack.pop()
        if tail:
            parts.append(item.tail or "")
            continue
        # ix:exclude can be displayed (for example a footnote). Do not interpret
        # the numeric value; retain the source text, omitting explicitly hidden content.
        if _hidden(item) and item.tag != f"{_IX}exclude":
            continue
        parts.append(item.text or "")
        for child in reversed(item):
            stack.extend(((child, True), (child, False)))
    return " ".join("".join(parts).split())


def _period_matches(context: ET.Element, *, start: date | None, end: date) -> bool:
    periods = context.findall(f"{_XBRL}period")
    if len(periods) != 1:
        return False
    period = periods[0]
    tags = [(child.tag, child.text) for child in period]
    expected = (
        [(f"{_XBRL}instant", end.isoformat())]
        if start is None
        else [(f"{_XBRL}startDate", start.isoformat()), (f"{_XBRL}endDate", end.isoformat())]
    )
    return tags == expected


def _unique_ids(nodes: Iterable[ET.Element]) -> dict[str, ET.Element | None]:
    result: dict[str, ET.Element | None] = {}
    for node in nodes:
        if key := node.get("id"):
            result[key] = None if key in result else node
    return result


def _dimensions(context: ET.Element) -> list[dict[str, str | None]]:
    return [
        {
            "kind": node.tag.removeprefix(_XBRLDI),
            "axis": node.get("dimension"),
            "member_text": _text(node),
            "typed_xml": ET.tostring(node, encoding="unicode")
            if node.tag == f"{_XBRLDI}typedMember"
            else None,
        }
        for node in context.iter()
        if node.tag in (f"{_XBRLDI}explicitMember", f"{_XBRLDI}typedMember")
    ]


def _excerpt(
    row: ET.Element | None, block: ET.Element | None, fact: ET.Element
) -> dict[str, object]:
    if row is not None:
        return {
            "kind": "table_row",
            "cells": [
                _text(cell)
                for cell in row
                if cell.tag.removeprefix(_XHTML) in ("td", "th") and not _hidden(cell)
            ],
        }
    return {
        "kind": "block" if block is not None else "fact",
        "text": _text(block if block is not None else fact),
    }


def read_fact_fragments(
    body: bytes,
    *,
    issuer_cik: str,
    concepts: tuple[str, ...],
    period_end: date,
    period_start: date | None = None,
) -> list[dict[str, object]]:
    """Return each occurrence of the requested lexical QNames; no numeric transformation."""
    if (
        not 0 < len(body) <= SEC_ORIGINAL_MAX_BYTES
        or not concepts
        or any(_QNAME.fullmatch(name) is None for name in concepts)
        or len(set(concepts)) != len(concepts)
        or (period_start is not None and period_start > period_end)
    ):
        raise ValueError("invalid local SEC fact selection")
    issuer = SecEdgarQuery("submissions", issuer_cik).cik
    try:
        root, namespaces = _parse_xhtml(body)
    except ET.ParseError as error:
        raise ValueError("invalid SEC primary XHTML") from error
    owners = _contexts(root)
    bodies = [node for node in root if node.tag in ("body", f"{_XHTML}body")]
    if (
        root.tag not in ("html", f"{_XHTML}html")
        or len(bodies) != 1
        or issuer not in owners.values()
    ):
        raise ValueError("local SEC original does not establish the issuer")
    resources = tuple(root.iter(f"{_IX}resources"))
    contexts = _unique_ids(
        context for resource in resources for context in resource.findall(f"{_XBRL}context")
    )
    units = _unique_ids(unit for resource in resources for unit in resource.findall(f"{_XBRL}unit"))
    chosen = {
        key: context
        for key, context in contexts.items()
        if context is not None
        and owners.get(key) == issuer
        and _period_matches(context, start=period_start, end=period_end)
    }
    results: list[dict[str, object]] = []
    stack: list[tuple[ET.Element, ET.Element | None, ET.Element | None]] = [(bodies[0], None, None)]
    ordinal = 0
    while stack:
        node, row, block = stack.pop()
        if _hidden(node):
            continue
        tag = node.tag.removeprefix(_XHTML)
        if tag == "tr":
            row = node
        elif tag in ("p", "div"):
            block = node
        if node.tag in _FACT:
            ordinal += 1
            name, ref = node.get("name", ""), node.get("contextRef", "")
            context = chosen.get(ref)
            namespace = namespaces.get(name.split(":", 1)[0])
            if name in concepts and context is not None and namespace:
                unit_ref = node.get("unitRef")
                unit = units.get(unit_ref) if unit_ref is not None else None
                results.append(
                    {
                        "qname": name,
                        "namespace": namespace,
                        "fact_id": node.get("id"),
                        "visible_fact_ordinal": ordinal,
                        "context_ref": ref,
                        "dimensions": _dimensions(context),
                        "unit_ref": unit_ref,
                        "unit_definition_xml": ET.tostring(unit, encoding="unicode")
                        if unit is not None
                        else None,
                        "scale": node.get("scale"),
                        "decimals": node.get("decimals"),
                        "sign": node.get("sign"),
                        "format": node.get("format"),
                        "nil": node.get(_NIL),
                        "continued_at": node.get("continuedAt"),
                        "display_text": _text(node),
                        "source_excerpt": _excerpt(row, block, node),
                    }
                )
        stack.extend((child, row, block) for child in reversed(node))
    return results
