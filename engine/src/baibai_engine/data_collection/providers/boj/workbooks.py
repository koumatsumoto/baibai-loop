from __future__ import annotations

import io
import logging
import zipfile
from collections import defaultdict
from collections.abc import Iterable, Sequence
from datetime import date, datetime, time

import openpyxl

from baibai_engine.data_collection.catalog import SourceDefinition
from baibai_engine.data_collection.provider_contracts import ProviderSpec
from baibai_engine.data_collection.receipts.native_sources.records import NativeRecords
from baibai_engine.data_collection.transport.context import (
    MAX_ZIP_RESPONSE_BYTES,
    FetchContext,
    HttpSession,
    IndicatorsProviderError,
    fetch_bytes,
)


class BojSource:
    """Bank of Japan long time-series Excel workbook (no auth).

    BOJ publishes stable ``.xlsx`` long-series workbooks (e.g. the monetary base
    at ``other/mb/mblong.xlsx``); the stat-search interactive CSV is session /
    cgi based and not a stable GET URL. The first sheet holds the headline series
    with native dates and values in numbered columns. For RERI, date-aligned
    Data2 research detail from the same response is nested in the Data1 row.
    Full rows, leading metadata and original date cells are retained. The monthly
    date key is only a lookup coordinate. L2 validates the requested column/header/
    unit and interprets its numeric or missing value.
    """

    spec = ProviderSpec(name="boj", all_history_start=date(1957, 1, 1))

    def fetch_records(
        self,
        series: SourceDefinition,
        *,
        start: date,
        end: date,
        session: HttpSession,
        context: FetchContext | None = None,
    ) -> NativeRecords:
        content = fetch_bytes(
            session,
            series.source_url,
            params=None,
            max_bytes=MAX_ZIP_RESPONSE_BYTES,
            context=context,
            retry_transient=True,
        )
        return parse_boj_xlsx(series, content, start=start, end=end)


def parse_boj_xlsx(
    series: SourceDefinition, content: bytes, *, start: date, end: date
) -> NativeRecords:
    if not zipfile.is_zipfile(io.BytesIO(content)):
        raise IndicatorsProviderError("BOJ response is not a .xlsx (zip) workbook")
    try:
        workbook = openpyxl.load_workbook(io.BytesIO(content), read_only=True, data_only=True)
        try:
            worksheet = workbook[workbook.sheetnames[0]]
            records, saw_date_row = _sheet_records(
                worksheet.title, worksheet.iter_rows(values_only=True), start=start, end=end
            )
            if (
                series.source_id == "boj-reri"
                and worksheet.title == "Data1"
                and "Data2" in workbook.sheetnames
            ):
                try:
                    detail = workbook["Data2"]
                    details, _ = _sheet_records(
                        detail.title, detail.iter_rows(values_only=True), start=start, end=end
                    )
                except Exception as exc:
                    # Research detail must not prevent receipt of the headline workbook.
                    logging.getLogger(__name__).warning("BOJ RERI Data2 could not be read: %s", exc)
                else:
                    _attach_reri_details(records, details)
        finally:
            workbook.close()
    except Exception as exc:
        raise IndicatorsProviderError(f"BOJ workbook could not be read: {exc}") from exc
    if not saw_date_row:
        raise IndicatorsProviderError("BOJ workbook has no parseable date rows")
    return records


def _sheet_records(
    sheet_name: str,
    rows: Iterable[Sequence[object]],
    *,
    start: date,
    end: date,
) -> tuple[dict[date, list[dict[str, object]]], bool]:
    records: dict[date, list[dict[str, object]]] = defaultdict(list)
    preamble: list[list[object]] = []
    saw_date_row = False
    for cells in rows:
        observed_at = _row_month(cells)
        native_cells = [_native_cell(cell) for cell in cells]
        if observed_at is None:
            if not saw_date_row:
                preamble.append(native_cells)
            continue
        saw_date_row = True
        if start <= observed_at <= end:
            records[observed_at].append(
                {
                    "sheet": sheet_name,
                    "preamble": list(preamble),
                    "row": native_cells,
                }
            )
    return dict(records), saw_date_row


def _attach_reri_details(
    records: dict[date, list[dict[str, object]]],
    details: dict[date, list[dict[str, object]]],
) -> None:
    for day, rows in records.items():
        detail_rows = details.get(day, [])
        if len(rows) != 1 or len(detail_rows) != 1:
            continue
        main_cells, detail_cells = rows[0]["row"], detail_rows[0]["row"]
        if (
            isinstance(main_cells, list)
            and main_cells
            and isinstance(detail_cells, list)
            and detail_cells
            and main_cells[0] == detail_cells[0]
            and main_cells[0] in (day.isoformat(), f"{day.isoformat()}T00:00:00")
        ):
            rows[0]["detail"] = detail_rows[0]


def _native_cell(value: object) -> object:
    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    raise ValueError(f"unsupported BOJ workbook cell type: {type(value).__name__}")


def _row_month(cells: Sequence[object]) -> date | None:
    for cell in cells:
        if isinstance(cell, datetime):
            return date(cell.year, cell.month, 1)
        if isinstance(cell, date):
            return date(cell.year, cell.month, 1)
    return None
