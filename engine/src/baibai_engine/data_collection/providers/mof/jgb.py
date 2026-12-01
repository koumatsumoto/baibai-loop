from __future__ import annotations

import csv
import io
import re
from collections import defaultdict
from dataclasses import replace
from datetime import date
from urllib.parse import urljoin

from baibai_engine.data_collection.catalog import SourceDefinition
from baibai_engine.data_collection.provider_contracts import ProviderSpec
from baibai_engine.data_collection.receipts.native_sources.records import NativeRecords
from baibai_engine.data_collection.transport.context import (
    MAX_CSV_RESPONSE_BYTES,
    FetchContext,
    HttpSession,
    IndicatorsProviderError,
    fetch_bytes,
)

_ERA_OFFSETS = {"S": 1925, "H": 1988, "R": 2018}
_ERA_DATE_RE = re.compile(r"^(?P<era>[SHR])(?P<year>\d+)\.(?P<month>\d+)\.(?P<day>\d+)$")


class MofJgbSource:
    """Acquire the complete MOF constant-maturity yield tables.

    Both historical and current-month files retain all received columns.
    Selecting a maturity column and interpreting its value belong to L2.
    """

    spec = ProviderSpec(name="mof_jgb", all_history_start=date(1974, 1, 1))

    def fetch_records(
        self,
        series: SourceDefinition,
        *,
        start: date,
        end: date,
        session: HttpSession,
        context: FetchContext | None = None,
    ) -> NativeRecords:
        records: dict[date, list[dict[str, object]]] = defaultdict(list)
        for url, allow_empty in (
            (series.source_url, False),
            (_current_month_csv_url(series.source_url), True),
        ):
            content = fetch_bytes(
                session,
                url,
                params=None,
                max_bytes=MAX_CSV_RESPONSE_BYTES,
                context=context,
                retry_transient=True,
            )
            native = parse_mof_jgb_csv(
                replace(series, source_url=url),
                content.decode("cp932"),
                start=start,
                end=end,
                allow_empty=allow_empty,
            )
            for day, rows in native.items():
                records[day].extend(dict(row) for row in rows)
        return dict(records)


def parse_mof_jgb_csv(
    series: SourceDefinition, text: str, *, start: date, end: date, allow_empty: bool = False
) -> NativeRecords:
    reader = csv.reader(io.StringIO(text), strict=True)
    header: list[str] | None = None
    preamble: list[list[str]] = []
    records: dict[date, list[dict[str, object]]] = defaultdict(list)
    has_dated_rows = False
    for row in reader:
        if not row:
            continue
        if row[0] == "基準日":
            header = row
            if len(header) != len(set(header)):
                raise IndicatorsProviderError("MOF JGB CSV has duplicate columns")
            continue
        if header is None:
            preamble.append(row)
            continue
        observed_at = _parse_era_date(row[0])
        if observed_at is None:
            continue
        has_dated_rows = True
        if not start <= observed_at <= end:
            continue
        if len(row) > len(header):
            raise IndicatorsProviderError("MOF JGB CSV row has more fields than its header")
        cells = {column: row[i] if i < len(row) else None for i, column in enumerate(header)}
        records[observed_at].append(
            {
                "row": cells,
                "source_url": series.source_url,
                "preamble": list(preamble),
            }
        )
    if header is None:
        raise IndicatorsProviderError("MOF JGB CSV missing header row")
    # jgbcm_all.csv has history since 1974; only the current-month file can
    # legitimately be empty. Check before applying the selected local window.
    if not allow_empty and not has_dated_rows:
        raise IndicatorsProviderError("MOF JGB full history contains no dated observations")
    return dict(records)


def _parse_era_date(raw: str) -> date | None:
    match = _ERA_DATE_RE.match(raw.strip())
    if match is None:
        return None
    offset = _ERA_OFFSETS[match.group("era")]
    year = offset + int(match.group("year"))
    month = int(match.group("month"))
    day = int(match.group("day"))
    return date(year, month, day)


def _current_month_csv_url(source_url: str) -> str:
    return urljoin(source_url, "../jgbcm.csv")
