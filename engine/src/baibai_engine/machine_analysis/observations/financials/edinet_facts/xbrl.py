"""Read bounded EDINET instance/label bytes without fetching taxonomy resources."""

from __future__ import annotations

import io
import math
import re
import zipfile
import zlib
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import PurePosixPath
from xml.etree import ElementTree as ET  # nosec B405 -- DTD/entities rejected in xml_root

XBRLI = "http://www.xbrl.org/2003/instance"
XBRLDI = "http://xbrl.org/2006/xbrldi"
XLINK = "http://www.w3.org/1999/xlink"
XSI = "http://www.w3.org/2001/XMLSchema-instance"
MAX_XML_BYTES = 32 * 1024 * 1024
MAX_BUNDLE_BYTES = 96 * 1024 * 1024


class SourceFormatError(ValueError):
    """The supported source structure cannot establish an unambiguous fact."""


def local_name(name: str) -> str:
    return name.rsplit("}", 1)[-1].rsplit(":", 1)[-1]


def xml_root(content: bytes) -> tuple[ET.Element, dict[str, str]]:
    if len(content) > MAX_XML_BYTES:
        raise SourceFormatError("xml_size_limit")
    try:
        text = content.decode("utf-8-sig")
        if "\x00" in text:
            raise SourceFormatError("xml_encoding_unsupported")
        if re.search(r"<!\s*(?:DOCTYPE|ENTITY)\b", text, re.IGNORECASE):
            raise SourceFormatError("xml_dtd_forbidden")
        namespaces: dict[str, str] = {}
        parser = ET.iterparse(io.StringIO(text), events=("start-ns",))  # nosec B314
        for _, (prefix, uri) in parser:
            if prefix in namespaces and namespaces[prefix] != uri:
                raise SourceFormatError("namespace_rebinding_unsupported")
            namespaces[prefix] = uri
        # typeshed omits iterparse's documented root attribute.
        return parser.root, namespaces  # type: ignore[attr-defined]
    except (UnicodeError, ET.ParseError) as exc:
        raise SourceFormatError("xml_invalid") from exc


def read_xml_member(
    archive: zipfile.ZipFile, info: zipfile.ZipInfo
) -> tuple[ET.Element, dict[str, str]]:
    """Decode one selected physical entry; a corrupt stream is a source-format failure."""
    try:
        content = archive.read(info)
    except zlib.error as exc:
        raise SourceFormatError("zip_invalid") from exc
    return xml_root(content)


def expand_qname(value: str, namespaces: dict[str, str]) -> str:
    prefix, separator, name = value.partition(":")
    if not separator or prefix not in namespaces:
        raise SourceFormatError("qname_namespace_missing")
    return "{" + namespaces[prefix] + "}" + name


@dataclass(frozen=True)
class Context:
    context_id: str
    issuer_id: str
    period_start: str | None
    period_end: str
    dimensions: tuple[tuple[str, str], ...]

    @property
    def consolidation_basis(self) -> str:
        # EDINET's consolidation axis defaults to consolidated. Explicit non-consolidated
        # members must never be pooled with that default, including segment contexts.
        return (
            "non_consolidated"
            if any(local_name(member) == "NonConsolidatedMember" for _, member in self.dimensions)
            else "consolidated"
        )


@dataclass(frozen=True)
class Instance:
    filename: str
    root: ET.Element
    contexts: dict[str, Context]
    units: dict[str, str]
    labels: dict[str, str]
    namespaces: dict[str, str]


def read_instance(content: bytes, *, include_labels: bool = True) -> Instance:
    try:
        archive = zipfile.ZipFile(io.BytesIO(content))
    except zipfile.BadZipFile as exc:
        raise SourceFormatError("zip_invalid") from exc
    with archive:
        selected = [
            info
            for info in archive.infolist()
            if "/PublicDoc/" in info.filename
            and info.filename.endswith(
                (".xbrl", ".xsd", "_lab.xml") if include_labels else (".xbrl",)
            )
        ]
        if sum(info.file_size for info in selected) > MAX_BUNDLE_BYTES:
            raise SourceFormatError("zip_size_limit")
        instances = [info for info in selected if info.filename.endswith(".xbrl")]
        if len(instances) != 1:
            raise SourceFormatError("instance_count_unsupported")
        documents = {info.filename: read_xml_member(archive, info) for info in selected}
    filename = instances[0].filename
    root, namespaces = documents[filename]
    contexts: dict[str, Context] = {}
    for element in root.findall(f"{{{XBRLI}}}context"):
        identifier = element.findtext(f"{{{XBRLI}}}entity/{{{XBRLI}}}identifier")
        period = element.find(f"{{{XBRLI}}}period")
        context_id = element.get("id", "")
        if not identifier or period is None or not context_id:
            raise SourceFormatError("context_identity_missing")
        if element.find(f".//{{{XBRLDI}}}typedMember") is not None:
            continue
        start = period.findtext(f"{{{XBRLI}}}startDate")
        end = period.findtext(f"{{{XBRLI}}}endDate") or period.findtext(f"{{{XBRLI}}}instant")
        if not end:
            continue
        try:
            date.fromisoformat(end)
            if start and date.fromisoformat(start) > date.fromisoformat(end):
                raise ValueError("period reversed")
        except ValueError as exc:
            raise SourceFormatError("context_period_invalid") from exc
        dimensions = tuple(
            sorted(
                (
                    expand_qname(member.get("dimension", ""), namespaces),
                    expand_qname(member.text or "", namespaces),
                )
                for member in element.findall(f".//{{{XBRLDI}}}explicitMember")
            )
        )
        context = Context(context_id, identifier, start, end, dimensions)
        if context_id in contexts and contexts[context_id] != context:
            raise SourceFormatError("context_conflict")
        contexts[context_id] = context
    # Only an unambiguous monetary unit can support a fact.
    unit_currencies: dict[str, str | None] = {}
    for unit in root.findall(f"{{{XBRLI}}}unit"):
        unit_id = unit.get("id", "")
        if not unit_id.strip():
            continue
        currency = None
        measures = unit.findall(f"{{{XBRLI}}}measure")
        if len(measures) == 1 and len(unit) == 1:
            measure = expand_qname(measures[0].text or "", namespaces)
            if measure.startswith("{http://www.xbrl.org/2003/iso4217}"):
                currency = local_name(measure)
        if unit_currencies.setdefault(unit_id, currency) != currency:
            unit_currencies[unit_id] = None
    units = {
        unit_id: currency for unit_id, currency in unit_currencies.items() if currency is not None
    }
    return Instance(filename, root, contexts, units, _labels(documents), namespaces)


def _labels(documents: dict[str, tuple[ET.Element, dict[str, str]]]) -> dict[str, str]:
    identities: dict[tuple[str, str], str] = {}
    for path, (root, _) in documents.items():
        if not path.endswith(".xsd"):
            continue
        namespace = root.get("targetNamespace", "")
        for element in root:
            if local_name(element.tag) == "element" and element.get("id") and element.get("name"):
                identities[(PurePosixPath(path).name, element.attrib["id"])] = (
                    "{" + namespace + "}" + element.attrib["name"]
                )
    result: dict[str, str] = {}
    # XLink endpoint names are local to each extended link, even in the same file.
    links = (
        link
        for path, (root, _) in documents.items()
        if path.endswith("_lab.xml")
        for link in root.iter("{http://www.xbrl.org/2003/linkbase}labelLink")
    )
    for link in links:
        locators: dict[str, set[str]] = {}
        labels: dict[str, set[str]] = {}
        for element in link:
            label = element.get(f"{{{XLINK}}}label", "")
            if local_name(element.tag) == "loc":
                filename, _, fragment = element.get(f"{{{XLINK}}}href", "").partition("#")
                identity = identities.get((PurePosixPath(filename).name, fragment))
                if identity:
                    locators.setdefault(label, set()).add(identity)
            elif (
                local_name(element.tag) == "label"
                and element.get("{http://www.w3.org/XML/1998/namespace}lang") == "ja"
                and element.get(f"{{{XLINK}}}role") == "http://www.xbrl.org/2003/role/label"
            ):
                text = "".join(element.itertext()).strip()
                if text:
                    labels.setdefault(label, set()).add(text)
        for arc in link:
            if local_name(arc.tag) != "labelArc":
                continue
            members = locators.get(arc.get(f"{{{XLINK}}}from", ""))
            names = labels.get(arc.get(f"{{{XLINK}}}to", ""))
            if not members or not names:
                continue
            # An arc reaches every endpoint with the matching local name.
            if len(names) != 1:
                raise SourceFormatError("member_label_conflict")
            name = next(iter(names))
            for identity in members:
                if result.setdefault(identity, name) != name:
                    raise SourceFormatError("member_label_conflict")
    return result


def numeric_fact(element: ET.Element) -> float | None:
    if element.get(f"{{{XSI}}}nil") in {"true", "1"}:
        return None
    text = (element.text or "").strip()
    if not text:
        return None
    try:
        value = Decimal(text)
        result = float(value)
    except (InvalidOperation, ValueError, OverflowError) as exc:
        raise SourceFormatError("numeric_fact_invalid") from exc
    if not math.isfinite(result):
        raise SourceFormatError("numeric_fact_nonfinite")
    return result
