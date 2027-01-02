"""EDINET principal facts and explicitly requested raw annual debt-risk tables."""

from __future__ import annotations

import re
import unicodedata
from datetime import date
from decimal import Decimal
from xml.etree import ElementTree as ET  # nosec B405 -- parsed by bounded xml_root

from baibai_engine.machine_analysis.observations.financials.edinet_facts.models import (
    DebtFact,
    FactIdentity,
)
from baibai_engine.machine_analysis.observations.financials.edinet_facts.xbrl import (
    Context,
    Instance,
    SourceFormatError,
    expand_qname,
    local_name,
    xml_root,
)

_BLOCKS = {
    "AnnexedConsolidatedDetailedScheduleOfBorrowingsTextBlock": ("borrowings", "consolidated"),
    "AnnexedDetailedScheduleOfBorrowingsFinancialStatementsTextBlock": (
        "borrowings",
        "non_consolidated",
    ),
    "AnnexedConsolidatedDetailedScheduleOfCorporateBondsTextBlock": ("bonds", "consolidated"),
    "AnnexedDetailedScheduleOfCorporateBondsFinancialStatementsTextBlock": (
        "bonds",
        "non_consolidated",
    ),
}
_UNITS = {"百万円": 1_000_000, "千円": 1_000, "円": 1}
_CURRENT_ROWS = {
    "短期借入金": "short_term_borrowings",
    "1年以内に返済予定の長期借入金": "long_term_borrowings",
    "1年内に返済予定の長期借入金": "long_term_borrowings",
    "1年内返済予定の長期借入金": "long_term_borrowings",
}


def normalized(text: str) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", text))


def _cells(table: ET.Element) -> list[list[str]]:
    if any(local_name(e.tag) == "table" for child in table for e in child.iter()):
        raise SourceFormatError("debt_nested_table_unsupported")
    result: list[list[str]] = []
    for row in table.iter():
        if local_name(row.tag) != "tr":
            continue
        cells = [e for e in row if local_name(e.tag) in {"td", "th"}]
        if any(e.get("colspan", "1") != "1" or e.get("rowspan", "1") != "1" for e in cells):
            raise SourceFormatError("debt_spanned_table_unsupported")
        result.append([normalized("".join(e.itertext())) for e in cells])
    if not result or not result[0] or any(len(row) != len(result[0]) for row in result):
        raise SourceFormatError("debt_ragged_table_unsupported")
    return result


def is_borrowings_source_request(concept: str, basis: str) -> bool:
    return concept.startswith("jpcrp_cor:") and _BLOCKS.get(concept.removeprefix("jpcrp_cor:")) == (
        "borrowings",
        basis,
    )


def _annual_source_block(
    instance: Instance,
    *,
    concept: str,
    context_id: str,
    ticker: str,
    issuer: str,
    basis: str,
    standard: str,
    period: tuple[date, date],
) -> tuple[ET.Element, Context, str] | None:
    qname = expand_qname(concept, instance.namespaces)
    taxonomy = "jpigp" if standard == "IFRS" else "jpcrp"
    if not qname.startswith("{http://disclosure.edinet-fsa.go.jp/taxonomy/" + taxonomy + "/"):
        return None
    # Bind the independently retained type-1 instance to the previously
    # verified type-5 annual filing and its issuer/scope/period.
    filing_context = instance.contexts.get("FilingDateInstant")
    if filing_context is None or filing_context.issuer_id != issuer + "-000":
        return None
    dei_values = {
        "EDINETCode": issuer,
        "SecurityCode": ticker + "0",
        "AccountingStandards": standard,
        "WhetherConsolidatedFinancialStatementsArePrepared": (
            "true" if basis == "consolidated" else "false"
        ),
        "CurrentFiscalYearStartDate": period[0].isoformat(),
        "CurrentFiscalYearEndDate": period[1].isoformat(),
        "CurrentPeriodEndDate": period[1].isoformat(),
        "TypeOfCurrentPeriod": "FY",
        "AmendmentFlag": "false",
    }
    for name, expected in dei_values.items():
        tag = expand_qname("jpdei_cor:" + name + "DEI", instance.namespaces)
        if not tag.startswith("{http://disclosure.edinet-fsa.go.jp/taxonomy/jpdei/"):
            return None
        values = [
            element.text
            for element in instance.root.findall(tag)
            if element.get("contextRef") == "FilingDateInstant"
        ]
        if values != [expected]:
            return None
    context = instance.contexts.get(context_id)
    member = "NonConsolidatedMember" if basis == "non_consolidated" else "ConsolidatedMember"
    if (
        context is None
        or context.issuer_id != filing_context.issuer_id
        or (context.period_start, context.period_end) != tuple(day.isoformat() for day in period)
        or any(
            local_name(axis) != "ConsolidatedOrNonConsolidatedAxis"
            or local_name(axis_member) != member
            for axis, axis_member in context.dimensions
        )
    ):
        return None
    elements = [
        element
        for element in instance.root.findall(qname)
        if element.get("contextRef") == context_id
    ]
    if len(elements) != 1:
        return None
    html, _ = xml_root(("<root>" + (elements[0].text or "") + "</root>").encode())
    return html, context, qname


def borrowing_source_tables(
    instance: Instance,
    *,
    concept: str,
    context_id: str,
    ticker: str,
    issuer: str,
    basis: str,
    period: tuple[date, date],
) -> dict[str, object] | None:
    """Exact annual borrowing TextBlock cells, not interpreted debt principal."""
    if not is_borrowings_source_request(concept, basis):
        return None
    block = _annual_source_block(
        instance,
        concept=concept,
        context_id=context_id,
        ticker=ticker,
        issuer=issuer,
        basis=basis,
        standard="Japan GAAP",
        period=period,
    )
    if block is None:
        return None
    html, context, qname = block
    tables = [element for element in html.iter() if local_name(element.tag) == "table"]
    if not tables:
        return None
    locator = f"{instance.filename}#{qname}[contextRef={context_id}]"
    # Keep the same rectangular table parser used for bank/bond principal,
    # but preserve every reported cell, including leases, dashes and units.
    table_descendants = {element for table in tables for element in table.iter()}
    notes = [
        text
        for element in html.iter()
        if local_name(element.tag) == "p"
        and element not in table_descendants
        and (text := normalized("".join(element.itertext())))
    ]
    return {
        "source_element": qname,
        "source_context": context_id,
        "issuer_id": context.issuer_id,
        "period_start": context.period_start,
        "period_end": context.period_end,
        "consolidation_basis": basis,
        "tables": [
            {"source_locator": f"{locator}/table[{index}]", "cells": _cells(table)}
            for index, table in enumerate(tables)
        ],
        "notes": notes,
        "read_semantics": "reported_annual_borrowing_table_cells_not_interpreted_principal",
    }


IFRS_FINANCIAL_RISK_REQUEST = (
    "jpigp_cor:NotesFinancialInstrumentsConsolidatedFinancialStatementsIFRSTextBlock",
    "CurrentYearDuration",
)


def _ifrs_unit_and_maturity_cells(table: ET.Element) -> list[list[str]] | None:
    # Only the observed unit-only leading spanning row is exceptional. All
    # data/header rows use the same strict rectangular debt table parser.
    rows = [row for row in table.iter() if local_name(row.tag) == "tr"]
    if not rows or any(local_name(e.tag) == "table" for child in table for e in child.iter()):
        return None
    unit_cells = [cell for cell in rows[0] if local_name(cell.tag) in {"td", "th"}]
    if len(unit_cells) != 1:
        return None
    cell = unit_cells[0]
    if (
        cell.get("colspan") != "7"
        or cell.get("rowspan", "1") != "1"
        or normalized("".join(cell.itertext())) != "(単位:百万円)"
    ):
        return None
    matrix = ET.Element("table")
    for row in rows[1:]:
        matrix.append(row)
    cells = _cells(matrix)
    if (
        cells[0]
        != [
            "",
            "帳簿価額",
            "契約上のキャッシュ・フロー",
            "1年以内",
            "1年超2年以内",
            "2年超5年以内",
            "5年超",
        ]
        or sum(row[0] == "社債及び借入金" for row in cells[1:]) != 1
    ):
        return None
    return cells


def ifrs_financial_risk_source_tables(
    instance: Instance,
    *,
    concept: str,
    context_id: str,
    ticker: str,
    issuer: str,
    basis: str,
    period: tuple[date, date],
) -> dict[str, object] | None:
    """Observed IFRS liquidity and rate-sensitivity layouts, not estimated obligations."""
    if (concept, context_id) != IFRS_FINANCIAL_RISK_REQUEST or basis != "consolidated":
        return None
    block = _annual_source_block(
        instance,
        concept=concept,
        context_id=context_id,
        ticker=ticker,
        issuer=issuer,
        basis=basis,
        standard="IFRS",
        period=period,
    )
    if block is None:
        return None
    html, context, qname = block
    locator = f"{instance.filename}#{qname}[contextRef={context_id}]"

    def jp_day(day: date) -> str:
        return f"{day.year}年{day.month}月{day.day}日"

    latest_heading = f"当連結会計年度({jp_day(period[1])})"
    latest_sensitivity = f"当連結会計年度(自{jp_day(period[0])}至{jp_day(period[1])})"
    tables = [element for element in html.iter() if local_name(element.tag) == "table"]
    indices = {table: index for index, table in enumerate(tables)}
    descendants = {element for table in tables for element in table.iter()}
    before: list[str] = []
    maturity: list[dict[str, object]] = []
    sensitivity: list[dict[str, object]] = []
    pending_note: dict[str, object] | None = None
    for element in html.iter():
        if element in indices:
            pending_note = None
            index = indices[element]
            if before and before[-1] == latest_heading:
                # The enclosing financial note contains unrelated tables
                # sharing the date heading. Only the exact contractual-cash
                # flow header/shape is admitted.
                try:
                    cells = _ifrs_unit_and_maturity_cells(element)
                except SourceFormatError:
                    cells = None
                if cells is not None:
                    maturity.append(
                        {
                            "kind": "contractual_financial_liability_cash_flows",
                            "source_locator": f"{locator}/table[{index}]",
                            "heading": before[-1],
                            "unit_header": "(単位:百万円)",
                            "cells": cells,
                        }
                    )
            if len(before) >= 2 and (
                "変動金利の借入金の金利が1%上昇した場合" in before[-2]
                and "税引前利益に与える影響額" in before[-2]
                and before[-1] == "なお、その他の変動要因は一定であることを前提としています。"
            ):
                # An FX sensitivity table has a similar shape; admit only
                # the immediate observed interest-rate scenario paragraph.
                try:
                    cells = _cells(element)
                except SourceFormatError:
                    cells = []
                if (
                    len(cells) == 3
                    and cells[0] == ["", "", "(単位:百万円)"]
                    and len(cells[1]) == 3
                    and cells[1][0] == "項目"
                    and cells[1][1].startswith("前連結会計年度(")
                    and cells[1][2] == latest_sensitivity
                    and cells[2][0] == "税引前利益への影響額"
                ):
                    pending_note = {
                        "kind": "reported_interest_rate_sensitivity",
                        "source_locator": f"{locator}/table[{index}]",
                        "scenario_text": before[-2:],
                        "cells": cells,
                        "notes": [],
                    }
                    sensitivity.append(pending_note)
            before = []
        elif local_name(element.tag) == "p" and element not in descendants:
            if text := normalized("".join(element.itertext())):
                before.append(text)
                if pending_note is not None:
                    if text.startswith("(注)") and "マイナスの影響額" in text:
                        pending_note["notes"] = [text]
                    pending_note = None
    if len(maturity) != 1 or len(sensitivity) != 1:
        return None
    return {
        "source_element": qname,
        "source_context": context_id,
        "issuer_id": context.issuer_id,
        "period_start": context.period_start,
        "period_end": context.period_end,
        "consolidation_basis": basis,
        "tables": [maturity[0], sensitivity[0]],
        "read_semantics": "reported_ifrs_cash_flows_and_pretax_sensitivity_not_principal",
    }


def _unit(header: str) -> int | None:
    for name, scale in _UNITS.items():
        if header.endswith(f"({name})"):
            return scale
    return None


def _amount(text: str, scale: int) -> float | None:
    if text in {"", "-", "－", "―", "—", "–"}:
        return None
    if not re.fullmatch(r"(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?", text):
        raise SourceFormatError("debt_amount_unsupported")
    value = float(Decimal(text.replace(",", "")) * scale)
    if value > 1e18:
        raise SourceFormatError("debt_amount_out_of_range")
    return value


def _bucket(header: str) -> tuple[int, int, int] | None:
    scale = _unit(header)
    if scale is None:
        return None
    label = header[: header.rfind("(")]
    if label == "1年以内":
        return 0, 12, scale
    match = re.fullmatch(r"([1-4])年超([2-5])年以内", label)
    if match and int(match[2]) == int(match[1]) + 1:
        return 12 * int(match[1]), 12 * int(match[2]), scale
    return None


def _table_values(
    kind: str, rows: list[list[str]]
) -> list[tuple[str, int, int, float | None, int, int]]:
    header = rows[0]
    result: list[tuple[str, int, int, float | None, int, int]] = []
    current_columns = [
        i for i, cell in enumerate(header) if cell.startswith("当期末残高(") and _unit(cell)
    ]
    if kind == "borrowings" and header[0] == "区分" and len(current_columns) == 1:
        column = current_columns[0]
        scale = _unit(header[column])
        assert scale is not None
        for row_index, row in enumerate(rows[1:], 1):
            category = _CURRENT_ROWS.get(row[0])
            if category:
                result.append((category, 0, 12, _amount(row[column], scale), row_index, column))
        return result
    columns = [(i, _bucket(cell)) for i, cell in enumerate(header)]
    buckets = [(i, bucket) for i, bucket in columns if bucket is not None]
    if not buckets:
        return []
    expected_columns = set(range(1 if kind == "borrowings" else 0, len(header)))
    if {i for i, _ in buckets} != expected_columns:
        raise SourceFormatError("debt_bucket_headers_unsupported")
    if kind == "bonds" and len(rows) != 2:
        raise SourceFormatError("debt_bond_rows_unsupported")
    for row_index, row in enumerate(rows[1:], 1):
        if kind == "borrowings" and row[0] != "長期借入金":
            continue  # Leases are intentionally outside the principal dataset.
        for column, (start, end, scale) in buckets:
            result.append(
                (
                    "bonds" if kind == "bonds" else "long_term_borrowings",
                    start,
                    end,
                    _amount(row[column], scale),
                    row_index,
                    column,
                )
            )
    return result


def _block_rows(
    instance: Instance,
    identity: FactIdentity,
    element: ET.Element,
    context: Context,
    kind: str,
    basis: str,
) -> tuple[list[DebtFact], set[str]]:
    html, _ = xml_root(("<root>" + (element.text or "") + "</root>").encode())
    tables = [e for e in html.iter() if local_name(e.tag) == "table"]
    rows: list[DebtFact] = []
    reasons: set[str] = set()
    if not tables:
        reasons.add("debt_no_table")
    for table_index, table in enumerate(tables):
        try:
            values = _table_values(kind, _cells(table))
        except SourceFormatError as exc:
            reasons.add(str(exc))
            continue
        for category, start, end, value, row_index, column in values:
            rows.append(
                DebtFact(
                    **identity.model_dump(),
                    source_element=element.tag,
                    source_context=context.context_id,
                    issuer_id=context.issuer_id,
                    balance_sheet_date=context.period_end,
                    consolidation_basis=basis,
                    debt_category=category,
                    due_from_months=start,
                    due_to_months=end,
                    principal=value,
                    currency="JPY",
                    source_locator=f"{instance.filename}#{element.tag}[contextRef={context.context_id}]/table[{table_index}]/row[{row_index}]/cell[{column}]",
                )
            )
    return rows, reasons


def debt_facts(
    instance: Instance, identity: FactIdentity
) -> tuple[tuple[DebtFact, ...], tuple[str, ...]]:
    rows: dict[tuple[str, str, str, int, int], DebtFact] = {}
    conflicts: set[tuple[str, str, str, int, int]] = set()
    reasons: set[str] = set()
    for element in instance.root:
        spec = _BLOCKS.get(local_name(element.tag))
        if spec is None or not element.tag.startswith(
            "{http://disclosure.edinet-fsa.go.jp/taxonomy/jpcrp/"
        ):
            continue
        kind, basis = spec
        context = instance.contexts.get(element.get("contextRef", ""))
        # The annex element itself identifies the statements' scope. A standalone
        # annual report may use CurrentYearDuration without a consolidation dimension.
        member = "NonConsolidatedMember" if basis == "non_consolidated" else "ConsolidatedMember"
        if (
            context is None
            or context.period_start is None
            or any(
                local_name(axis) != "ConsolidatedOrNonConsolidatedAxis"
                or local_name(axis_member) != member
                for axis, axis_member in context.dimensions
            )
        ):
            reasons.add("debt_context_unsupported")
            continue
        try:
            block, block_reasons = _block_rows(instance, identity, element, context, kind, basis)
        except SourceFormatError as exc:
            reasons.add(str(exc))
            continue
        reasons.update(block_reasons)
        for row in block:
            key = (
                row.balance_sheet_date,
                row.consolidation_basis,
                row.debt_category,
                row.due_from_months,
                row.due_to_months,
            )
            if key in rows:
                conflicts.add(key)
                reasons.add("debt_duplicate_bucket")
            rows[key] = row
    result = tuple(rows[key] for key in sorted(rows) if key not in conflicts)
    if not result:
        reasons.add("debt_supported_facts_not_found")
    return result, tuple(sorted(reasons))
