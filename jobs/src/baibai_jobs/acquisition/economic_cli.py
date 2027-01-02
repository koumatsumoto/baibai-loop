"""List and acquire external economic sources owned by Collection."""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from collections.abc import Sequence
from contextlib import closing
from dataclasses import asdict
from datetime import UTC, date, datetime
from hashlib import sha256
from pathlib import Path
from stat import S_ISREG

from baibai_engine.cli.environment import load_project_env
from baibai_engine.data_collection.acquisition.policy import (
    acquisition_group_sources,
    acquisition_groups,
)
from baibai_engine.data_collection.acquisition.refresh import (
    SourceRefreshFailure,
    SourceRefreshSuccess,
    refresh_sources,
)
from baibai_engine.data_collection.catalog import DOCUMENT_PROVIDERS, load_sources, require_source
from baibai_engine.data_collection.providers.cao_consumer_confidence_document import (
    read_saved_consumer_confidence,
)
from baibai_engine.data_collection.providers.cic_installment import read_saved_installment
from baibai_engine.data_collection.providers.meti_commerce_channels import (
    read_saved_commerce_channels,
)
from baibai_engine.data_collection.providers.meti_ita_food_demand import read_saved_activity_series
from baibai_engine.data_collection.providers.meti_plastic_film import read_saved_plastic_film
from baibai_engine.data_collection.providers.mhlw_dispensing_medias import (
    read_saved_dispensing_medias,
)
from baibai_engine.data_collection.providers.mhlw_labor_economy import read_saved_labor_economy
from baibai_engine.data_collection.providers.mlit_existing_housing import read_saved_volume_series
from baibai_engine.data_collection.providers.mlit_prime_orders import read_saved_prime_orders
from baibai_engine.data_collection.providers.world_bis_cn_property_document import (
    SOURCE_ID as BIS_CN_PROPERTY,
)
from baibai_engine.data_collection.providers.world_bis_cn_property_document import (
    read_price_document,
)
from baibai_engine.data_collection.providers.world_macro_document import (
    BIS_CPI,
    BIS_RATE,
    REQUEST_KEY,
    SOURCES,
    read_bis_monthly_history,
    request_history_start,
)
from baibai_engine.data_collection.providers.world_national_gdp_document import (
    HK_GDP,
    TW_GDP,
    national_expenditure_rows,
)
from baibai_engine.data_collection.providers.world_nbs_property_document import (
    SOURCE_ID as NBS_CN_PROPERTY,
)
from baibai_engine.data_collection.providers.world_nbs_property_document import (
    read_property_document,
)
from baibai_engine.data_collection.providers.world_oecd_employment_rate import (
    MAX_BYTES as OECD_EMPLOYMENT_MAX_BYTES,
)
from baibai_engine.data_collection.providers.world_oecd_employment_rate import (
    SOURCE_ID as OECD_EMPLOYMENT_RATE,
)
from baibai_engine.data_collection.providers.world_oecd_employment_rate import (
    SOURCE_URL as OECD_EMPLOYMENT_SOURCE_URL,
)
from baibai_engine.data_collection.providers.world_oecd_employment_rate import (
    accepted_document as accept_oecd_employment_document,
)
from baibai_engine.data_collection.providers.world_oecd_employment_rate import (
    read_employment_document,
)
from baibai_engine.data_collection.providers.world_oecd_fixed_capital_formation import (
    MAX_BYTES as OECD_P51G_MAX_BYTES,
)
from baibai_engine.data_collection.providers.world_oecd_fixed_capital_formation import (
    SOURCE_ID as OECD_P51G,
)
from baibai_engine.data_collection.providers.world_oecd_fixed_capital_formation import (
    SOURCE_URL as OECD_P51G_SOURCE_URL,
)
from baibai_engine.data_collection.providers.world_oecd_fixed_capital_formation import (
    accepted_document as accept_oecd_p51g_document,
)
from baibai_engine.data_collection.providers.world_oecd_fixed_capital_formation import (
    read_fixed_capital_document,
)
from baibai_engine.data_collection.providers.world_wdi_asean_annual import (
    accepted_document as accept_wdi_annual_document,
)
from baibai_engine.data_collection.providers.world_wdi_asean_annual_document import (
    MAX_BYTES as WDI_MAX_BYTES,
)
from baibai_engine.data_collection.providers.world_wdi_asean_annual_document import (
    SOURCE_ID as WDI_ASEAN_ANNUAL,
)
from baibai_engine.data_collection.providers.world_wdi_asean_annual_document import (
    SOURCE_URL as WDI_SOURCE_URL,
)
from baibai_engine.data_collection.providers.world_wdi_asean_annual_document import (
    read_annual_document,
)
from baibai_engine.data_collection.providers.zenshinhoren import read_saved_credit_guarantees
from baibai_engine.data_collection.receipts.native_sources.documents import (
    SourceDocument,
    latest_retained_document_date,
    read_documents,
    read_retained_document_receipts,
    store_document,
)
from baibai_engine.data_collection.receipts.native_sources.receipt_policy import retain_rechecks
from baibai_engine.data_collection.receipts.native_sources.records import (
    decode_records,
    read_receipt_snapshots,
    read_receipt_summaries,
    read_snapshot_rows,
)
from baibai_engine.data_collection.receipts.native_sources.store import (
    DEFAULT_DB_PATH,
    EconomicSchemaError,
    initialize_database,
    open_read_only_connection,
    validate_current_schema,
)
from baibai_engine.data_collection.transport.context import IndicatorsProviderError
from baibai_engine.primitives.time import JST
from baibai_engine.storage.filesystem import write_private_bytes_new


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="baibai-jobs acquire-economic")
    commands = parser.add_subparsers(dest="command", required=True)
    listing = commands.add_parser("list", help="list registered external economic sources")
    listing.add_argument("--format", choices=("text", "json"), default="text")
    commands.add_parser("groups", help="list shared provider/rate acquisition groups as JSON")
    reading = commands.add_parser(
        "read", help="read retained source observations or a fixed publication without acquisition"
    )
    reading.add_argument("source_id")
    reading.add_argument("--published-on", type=date.fromisoformat)
    reading.add_argument(
        "--latest-retained",
        action="store_true",
        help="read the latest actually retained publication by the receipt cutoff",
    )
    reading.add_argument("--fiscal-year", type=int)
    reading.add_argument("--cutoff", type=datetime.fromisoformat)
    reading.add_argument(
        "--series-code",
        action="append",
        help=(
            "METI ITA item code or MLIT prime-orders column (repeatable), "
            "or one HK/TW national expenditure component or BIS history area"
        ),
    )
    reading.add_argument("--start", type=date.fromisoformat)
    reading.add_argument("--end", type=date.fromisoformat)
    reading.add_argument(
        "--fetched-at",
        type=datetime.fromisoformat,
        help="read only records retained with this exact receipt time in an observation range",
    )
    reading.add_argument(
        "--list-receipts",
        action="store_true",
        help=(
            "list exact retained receipt clocks in an observation range, "
            "or document receipts by cutoff, without reading payloads"
        ),
    )
    reading.add_argument(
        "--nonempty",
        action="store_true",
        help="omit retained days without raw records (explicit null records remain)",
    )
    reading.add_argument("--db", required=True, type=Path)
    for command, label in (
        ("accept-wdi-annual", "WDI"),
        ("accept-oecd-employment-rate", "OECD employment"),
        ("accept-oecd-fixed-capital-formation", "OECD P51G"),
    ):
        accepting = commands.add_parser(
            command,
            help=f"accept one already verified {label} original into a new private packet",
        )
        accepting.add_argument("--raw", required=True, type=Path)
        accepting.add_argument("--raw-sha256", required=True)
        accepting.add_argument("--source-url", required=True)
        accepting.add_argument("--received-at", required=True)
        accepting.add_argument("--output-dir", required=True, type=Path)
    refresh = commands.add_parser("refresh", help="acquire and save selected source records")
    refresh.add_argument("source_ids", nargs="*")
    refresh.add_argument("--group", choices=acquisition_groups())
    window = refresh.add_mutually_exclusive_group(required=True)
    window.add_argument("--start", type=date.fromisoformat)
    window.add_argument("--all-history", action="store_true")
    window.add_argument("--recent", action="store_true")
    refresh.add_argument("--end", type=date.fromisoformat, required=True)
    refresh.add_argument("--db", type=Path, default=DEFAULT_DB_PATH)
    return parser


def _unretained_ranges(start: date, end: date, retained: Sequence[date]) -> list[dict[str, str]]:
    """Calendar lookup dates without rows, not missing expected economic periods."""
    gaps = []
    first = start.toordinal()
    for day in (*retained, None):
        next_day = end.toordinal() + 1 if day is None else day.toordinal()
        if first < next_day:
            gaps.append(
                {
                    "start": date.fromordinal(first).isoformat(),
                    "end": date.fromordinal(next_day - 1).isoformat(),
                }
            )
        first = next_day + 1
    return gaps


def _retained_days_output(days: list[dict[str, object]], *, nonempty: bool) -> dict[str, object]:
    if not nonempty:
        return {"days": days}
    retained = [day for day in days if day["records"]]
    return {"empty_days_omitted": len(days) - len(retained), "days": retained}


def _read_property_original(args: argparse.Namespace) -> dict[str, object]:
    cutoff = args.cutoff
    if (
        not args.latest_retained
        or cutoff is None
        or cutoff.utcoffset() is None
        or args.published_on is not None
        or args.fiscal_year is not None
        or args.start is not None
        or args.end is not None
        or args.fetched_at is not None
        or args.series_code is not None
        or args.nonempty
    ):
        raise ValueError(
            "China property document read requires --latest-retained and aware --cutoff only"
        )
    with closing(open_read_only_connection(args.db)) as connection:
        validate_current_schema(connection)
        connection.execute("BEGIN")
        if args.source_id == NBS_CN_PROPERTY:
            # The NBS date key is its cumulative reporting period end, not its publication date.
            period_end = latest_retained_document_date(
                connection,
                args.source_id,
                published_through=cutoff.astimezone(JST).date(),
                cutoff=cutoff,
            )
            if period_end is None:
                raise ValueError("no retained NBS property reporting period by cutoff")
            key = period_end.isoformat()
        else:
            key = "current"
        documents = tuple(
            read_documents(connection, args.source_id, request_key=key, cutoff=cutoff)
        )
        if not documents:
            raise ValueError("no retained China property source receipt by cutoff")
        (document,) = documents
        if args.source_id == NBS_CN_PROPERTY:
            rows = [
                {
                    "measure": row.measure,
                    "native_label": row.native_label,
                    "amount": row.amount,
                    "unit": row.unit,
                    "published_comparable_yoy_percent": str(row.comparable_yoy_percent),
                }
                for row in read_property_document(document).rows
            ]
        else:
            rows = [
                {
                    "measure": row.measure,
                    "period_start": row.period_start.isoformat(),
                    "period_end": row.period_end.isoformat(),
                    "value": str(row.value),
                    "comparison_eligible": row.comparison_eligible,
                }
                for row in read_price_document(document)
            ]
        return {
            "source_id": document.source_id,
            "request_key": document.request_key,
            "scope": "retained_native_property_document",
            "source_url": document.source_url,
            "fetched_at": document.fetched_at.isoformat(timespec="microseconds"),
            "cutoff": cutoff.astimezone(UTC).isoformat(timespec="microseconds"),
            "body_sha256": sha256(document.payload).hexdigest(),
            "metadata": dict(document.metadata),
            "rows": rows,
        }


def _read_current_world_document(
    db: Path, source_id: str, cutoff: datetime, *, label: str
) -> tuple[SourceDocument, date]:
    with closing(open_read_only_connection(db)) as connection:
        validate_current_schema(connection)
        connection.execute("BEGIN")
        documents = tuple(
            read_documents(connection, source_id, request_key=REQUEST_KEY, cutoff=cutoff)
        )
        if not documents:
            raise ValueError(f"no retained {label} source receipt by cutoff")
        (document,) = documents
    source = SOURCES[document.source_id]
    completed_raw = document.metadata.get("completed_through")
    if not isinstance(completed_raw, str):
        raise ValueError(f"{label} receipt lacks its completed period")
    completed = date.fromisoformat(completed_raw)
    request_history_start(document.source_id, completed, document.source_url)
    if (
        document.content_type != source.content_type
        or document.metadata.get("edition") != source.edition
        or completed > document.fetched_at.astimezone(JST).date()
    ):
        raise ValueError(f"{label} receipt identity or clock differs")
    return document, completed


def _read_national_expenditure(args: argparse.Namespace) -> dict[str, object]:
    cutoff = args.cutoff
    if (
        cutoff is None
        or cutoff.utcoffset() is None
        or args.published_on is not None
        or args.fiscal_year is not None
        or args.latest_retained
        or args.start is not None
        or args.end is not None
        or args.fetched_at is not None
        or args.list_receipts
        or args.nonempty
        or not args.series_code
        or len(args.series_code) != 1
    ):
        raise ValueError(
            "national expenditure read requires one --series-code and aware --cutoff only"
        )
    (component,) = args.series_code
    document, completed = _read_current_world_document(
        args.db, args.source_id, cutoff, label="national GDP"
    )
    unit = (
        "HKD million chained 2024"
        if args.source_id == HK_GDP
        else "TWD million chained reference year 2021"
    )
    return {
        "source_id": document.source_id,
        "request_key": document.request_key,
        "scope": "retained_native_national_expenditure_component",
        "component": component,
        "source_url": document.source_url,
        "fetched_at": document.fetched_at.isoformat(timespec="microseconds"),
        "cutoff": cutoff.astimezone(UTC).isoformat(timespec="microseconds"),
        "body_sha256": sha256(document.payload).hexdigest(),
        "metadata": dict(document.metadata),
        "rows": [
            {
                **asdict(row),
                "period_start": row.period_start.isoformat(),
                "frequency": "quarterly",
                "unit": unit if row.measure == "level" else "percent",
            }
            for row in national_expenditure_rows(
                document.source_id,
                document.payload,
                component=component,
                completed_through=completed,
            )
        ],
    }


def _read_bis_history(args: argparse.Namespace) -> dict[str, object]:
    cutoff = args.cutoff
    if (
        cutoff is None
        or cutoff.utcoffset() is None
        or args.start is None
        or args.end is None
        or args.published_on is not None
        or args.fiscal_year is not None
        or args.latest_retained
        or args.fetched_at is not None
        or args.list_receipts
        or args.nonempty
        or not args.series_code
        or len(args.series_code) != 1
    ):
        raise ValueError("BIS history requires one area, --start/--end and aware --cutoff only")
    (area_id,) = args.series_code
    document, completed = _read_current_world_document(args.db, args.source_id, cutoff, label="BIS")
    if args.end > completed:
        raise ValueError("BIS history end exceeds the retained receipt's completed period")
    rows, unreturned = read_bis_monthly_history(
        document.source_id,
        document.payload,
        area_id=area_id,
        start=args.start,
        end=args.end,
    )
    return {
        "source_id": document.source_id,
        "request_key": document.request_key,
        "scope": "retained_native_bis_monthly_history",
        "area_id": area_id,
        "measure": "771" if document.source_id == BIS_CPI else "policy",
        "frequency": "monthly",
        "unit": "percent",
        "start": args.start.isoformat(),
        "end": args.end.isoformat(),
        "source_url": document.source_url,
        "fetched_at": document.fetched_at.isoformat(timespec="microseconds"),
        "cutoff": cutoff.astimezone(UTC).isoformat(timespec="microseconds"),
        "body_sha256": sha256(document.payload).hexdigest(),
        "metadata": dict(document.metadata),
        "not_returned_periods": [day.isoformat() for day in unreturned],
        "rows": [
            {
                **asdict(row),
                "period_start": row.period_start.isoformat(),
                "period_end": row.period_end.isoformat(),
                "frequency": "monthly",
                "unit": "percent",
            }
            for row in rows
        ],
    }


def _accept_fixed_original(args: argparse.Namespace) -> dict[str, object]:
    """Native offline intake of one explicitly supported, verified original."""
    if args.command == "accept-wdi-annual":
        label = "WDI"
        source_url = WDI_SOURCE_URL
        max_bytes = WDI_MAX_BYTES
        accept_document = accept_wdi_annual_document
        scope = "source_only_wdi_annual_receipt"
        url_label = "WDI annual"
    elif args.command == "accept-oecd-employment-rate":
        label = url_label = "OECD employment"
        source_url = OECD_EMPLOYMENT_SOURCE_URL
        max_bytes = OECD_EMPLOYMENT_MAX_BYTES
        accept_document = accept_oecd_employment_document
        scope = "source_only_oecd_employment_rate_receipt"
    elif args.command == "accept-oecd-fixed-capital-formation":
        label = url_label = "OECD P51G"
        source_url = OECD_P51G_SOURCE_URL
        max_bytes = OECD_P51G_MAX_BYTES
        accept_document = accept_oecd_p51g_document
        scope = "source_only_oecd_fixed_capital_formation_receipt"
    else:
        raise ValueError("unsupported fixed original intake")
    if args.source_url != source_url:
        raise ValueError(f"{url_label} original URL differs")
    received_at = datetime.fromisoformat(args.received_at)
    if received_at.utcoffset() is None or received_at > datetime.now(UTC):
        raise ValueError(f"{label} original receipt must be timezone aware and not in the future")

    raw = args.raw
    state = raw.lstat()
    if not S_ISREG(state.st_mode) or not 0 < state.st_size <= max_bytes:
        raise ValueError(f"{label} original must be a bounded regular file")
    flags = (
        os.O_RDONLY
        | getattr(os, "O_BINARY", 0)
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )
    with os.fdopen(os.open(raw, flags), "rb") as stream:
        opened = os.fstat(stream.fileno())
        if not S_ISREG(opened.st_mode) or (opened.st_dev, opened.st_ino, opened.st_size) != (
            state.st_dev,
            state.st_ino,
            state.st_size,
        ):
            raise ValueError(f"{label} original file identity changed")
        body = stream.read(max_bytes + 1)
    body_sha256 = sha256(body).hexdigest()
    if len(body) != state.st_size or body_sha256 != args.raw_sha256:
        raise ValueError(f"{label} original SHA-256 or size differs")
    document = accept_document(body, received_at=received_at)

    # This command cannot update an existing store or stage anything. Only a
    # new private directory with a verified closed result is an accepted packet.
    directory = args.output_dir
    directory.mkdir(mode=0o700)
    receipt_path = directory / "receipts.sqlite"
    write_private_bytes_new(receipt_path, b"")
    with closing(initialize_database(receipt_path)) as connection, connection:
        if not store_document(connection, document):
            raise ValueError(f"new {label} receipt was not stored")
    with closing(open_read_only_connection(receipt_path)) as connection:
        validate_current_schema(connection)
        connection.execute("BEGIN")
        receipts = tuple(
            read_documents(
                connection, document.source_id, request_key=document.request_key, cutoff=received_at
            )
        )
        if receipts != (document,):
            raise ValueError(f"{label} original receipt readback differs")
        counts = tuple(
            connection.execute(
                "SELECT (SELECT COUNT(*) FROM economic_source_records), "
                "(SELECT COUNT(*) FROM economic_source_documents), "
                "(SELECT COUNT(*) FROM economic_source_runs), "
                "(SELECT COUNT(*) FROM economic_source_record_confirmations), "
                "(SELECT COUNT(*) FROM economic_source_collection_confirmations)"
            ).fetchone()
        )
        if counts != (0, 1, 0, 0, 0):
            raise ValueError(f"{label} receipt packet is not source-only")
    if any(
        receipt_path.with_name(receipt_path.name + suffix).exists()
        for suffix in ("-wal", "-shm", "-journal")
    ):
        raise ValueError(f"{label} receipt packet is not a closed SQLite file")
    result = {
        "scope": scope,
        "source_id": document.source_id,
        "request_key": document.request_key,
        "source_url": document.source_url,
        "body_sha256": body_sha256,
        "body_bytes": len(body),
        # The original clock text can record greater precision than the native
        # SQLite receipt; this is the capture supplied by the operator.
        "original_received_at": args.received_at,
        "native_fetched_at": document.fetched_at.astimezone(UTC).isoformat(timespec="microseconds"),
        "metadata": dict(document.metadata),
        "receipt_db_sha256": sha256(receipt_path.read_bytes()).hexdigest(),
        "documents": 1,
        "records": 0,
        "runs": 0,
        "record_confirmations": 0,
        "collection_confirmations": 0,
    }
    write_private_bytes_new(
        directory / "result.json",
        (json.dumps(result, ensure_ascii=False, sort_keys=True, allow_nan=False) + "\n").encode(),
    )
    return result


def _read_fixed_research_document(
    args: argparse.Namespace, *, label: str
) -> tuple[SourceDocument, datetime]:
    cutoff = args.cutoff
    if (
        not args.latest_retained
        or cutoff is None
        or cutoff.utcoffset() is None
        or args.published_on is not None
        or args.fiscal_year is not None
        or args.start is not None
        or args.end is not None
        or args.fetched_at is not None
        or args.series_code is not None
        or args.nonempty
    ):
        raise ValueError(f"{label} read requires --latest-retained and aware --cutoff only")
    with closing(open_read_only_connection(args.db)) as connection:
        validate_current_schema(connection)
        connection.execute("BEGIN")
        documents = tuple(
            read_documents(connection, args.source_id, request_key="current", cutoff=cutoff)
        )
        if not documents:
            raise ValueError(f"no retained {label} source receipt by cutoff")
        (document,) = documents
    return document, cutoff


def _read_wdi_annual(args: argparse.Namespace) -> dict[str, object]:
    document, cutoff = _read_fixed_research_document(args, label="WDI annual")
    edition = read_annual_document(document)
    rows = [
        {
            "countryiso3code": row.countryiso3code,
            "area_id": row.area_id,
            "country_name": row.country_name,
            "indicator_id": row.indicator_id,
            "indicator_name": row.indicator_name,
            "reporting_year": row.reporting_year,
            "unit": "percent",
            "native_unit": row.native_unit,
            "native_value": str(row.native_value) if row.native_value is not None else None,
            "value": str(row.usable_value) if row.usable_value is not None else None,
            "native_status": row.native_status,
            "value_status": row.value_status,
            "native_decimal": row.native_decimal,
            "footnote": row.footnote,
        }
        for row in edition.rows
    ]
    return {
        "source_id": document.source_id,
        "request_key": document.request_key,
        "scope": "retained_native_wdi_annual",
        "source_url": document.source_url,
        "fetched_at": document.fetched_at.isoformat(timespec="microseconds"),
        "cutoff": cutoff.astimezone(UTC).isoformat(timespec="microseconds"),
        "body_sha256": sha256(document.payload).hexdigest(),
        "metadata": dict(document.metadata),
        "rows": rows,
    }


def _read_oecd_employment_rate(args: argparse.Namespace) -> dict[str, object]:
    document, cutoff = _read_fixed_research_document(args, label="OECD employment")
    rows = read_employment_document(document)
    return {
        "source_id": document.source_id,
        "request_key": document.request_key,
        "scope": "retained_native_oecd_employment_rate",
        "source_url": document.source_url,
        "fetched_at": document.fetched_at.isoformat(timespec="microseconds"),
        "cutoff": cutoff.astimezone(UTC).isoformat(timespec="microseconds"),
        "body_sha256": sha256(document.payload).hexdigest(),
        "metadata": dict(document.metadata),
        "rows": [
            {
                "countryiso3code": row.countryiso3code,
                "area_id": row.area_id,
                "country_name": row.country_name,
                "reporting_quarter": row.reporting_quarter,
                "unit": "percent",
                "native_value": str(row.native_value),
                "value": str(row.usable_value) if row.usable_value is not None else None,
                "native_status": row.native_status,
                "value_status": "observed" if row.native_status == "A" else "estimated",
            }
            for row in rows
        ],
    }


def _read_oecd_fixed_capital_formation(args: argparse.Namespace) -> dict[str, object]:
    document, cutoff = _read_fixed_research_document(args, label="OECD P51G")
    return {
        "source_id": document.source_id,
        "request_key": document.request_key,
        "scope": "retained_native_oecd_fixed_capital_formation",
        "source_url": document.source_url,
        "fetched_at": document.fetched_at.isoformat(timespec="microseconds"),
        "cutoff": cutoff.astimezone(UTC).isoformat(timespec="microseconds"),
        "body_sha256": sha256(document.payload).hexdigest(),
        "metadata": dict(document.metadata),
        "rows": [
            {
                **asdict(row),
                "period_start": row.period_start.isoformat(),
                "period_end": row.period_end.isoformat(),
                "unit": "percent",
                "value": str(row.value) if row.value is not None else None,
            }
            for row in read_fixed_capital_document(document)
        ],
    }


def _read_retained(args: argparse.Namespace) -> dict[str, object]:
    """Read retained records or one date-keyed publication from this copy."""
    source = require_source(args.source_id)
    if args.list_receipts and source.provider in DOCUMENT_PROVIDERS:
        if (
            args.cutoff is None
            or args.cutoff.utcoffset() is None
            or args.published_on is not None
            or args.fiscal_year is not None
            or args.latest_retained
            or args.start is not None
            or args.end is not None
            or args.fetched_at is not None
            or args.series_code is not None
            or args.nonempty
        ):
            raise ValueError("document --list-receipts requires a timezone-aware --cutoff only")
        with closing(open_read_only_connection(args.db)) as connection:
            validate_current_schema(connection)
            connection.execute("BEGIN")
            return {
                "source_id": source.source_id,
                "scope": "retained_native_document_receipts",
                "cutoff": args.cutoff.astimezone(UTC).isoformat(timespec="microseconds"),
                "receipts": [
                    {
                        **asdict(receipt),
                        "fetched_at": receipt.fetched_at.isoformat(timespec="microseconds"),
                    }
                    for receipt in read_retained_document_receipts(
                        connection, source.source_id, cutoff=args.cutoff
                    )
                ],
            }
    if args.source_id == WDI_ASEAN_ANNUAL:
        return _read_wdi_annual(args)
    if args.source_id == OECD_EMPLOYMENT_RATE:
        return _read_oecd_employment_rate(args)
    if args.source_id == OECD_P51G:
        return _read_oecd_fixed_capital_formation(args)
    if args.source_id in {NBS_CN_PROPERTY, BIS_CN_PROPERTY}:
        return _read_property_original(args)
    if args.source_id in {HK_GDP, TW_GDP} and args.series_code is not None:
        return _read_national_expenditure(args)
    if args.source_id in {BIS_CPI, BIS_RATE}:
        return _read_bis_history(args)
    if args.nonempty and (args.start is None or args.end is None or args.list_receipts):
        raise ValueError("--nonempty requires an observation range read without --list-receipts")
    if args.list_receipts:
        if args.start is None or args.end is None:
            raise ValueError("--list-receipts requires --start and --end")
        if args.fetched_at is not None:
            raise ValueError("do not combine --list-receipts and --fetched-at")
    if args.fetched_at is not None:
        if args.start is None or args.end is None:
            raise ValueError("--fetched-at requires --start and --end")
        if args.fetched_at.utcoffset() is None:
            raise ValueError("exact source receipt requires a timezone-aware --fetched-at")
    if args.series_code is not None and source.provider not in {
        "meti_ita_food_demand",
        "mlit_prime_orders",
    }:
        raise ValueError("--series-code is only available for METI ITA and MLIT prime orders")
    if args.fiscal_year is not None:
        if (
            source.provider != "cic_installment"
            or args.cutoff is None
            or args.published_on is not None
            or args.latest_retained
            or args.start is not None
            or args.end is not None
        ):
            raise ValueError("CIC fiscal-year read requires --fiscal-year and --cutoff only")
        with closing(open_read_only_connection(args.db)) as connection:
            validate_current_schema(connection)
            connection.execute("BEGIN")
            return read_saved_installment(
                connection,
                source_id=source.source_id,
                fiscal_year=args.fiscal_year,
                cutoff=args.cutoff,
            )
    if args.start is not None or args.end is not None:
        if args.published_on is not None or args.latest_retained or args.cutoff is not None:
            raise ValueError("do not combine observation range and publication date/cutoff")
        if args.start is None or args.end is None or args.end < args.start:
            raise ValueError("read requires an ordered --start and --end range")
        if source.provider in DOCUMENT_PROVIDERS:
            raise ValueError("document sources require a fixed publication reader")
        with closing(open_read_only_connection(args.db)) as connection:
            validate_current_schema(connection)
            connection.execute("BEGIN")
            if args.list_receipts:
                return {
                    "source_id": source.source_id,
                    "start": args.start.isoformat(),
                    "end": args.end.isoformat(),
                    "scope": "retained_native_receipts",
                    "receipts": [
                        asdict(receipt)
                        for receipt in read_receipt_summaries(
                            connection, args.start, args.end, source_id=source.source_id
                        )
                    ],
                }
            if args.fetched_at is not None:
                snapshots = tuple(
                    read_receipt_snapshots(
                        connection,
                        args.start,
                        args.end,
                        source_id=source.source_id,
                        fetched_at=args.fetched_at,
                    )
                )
                receipt_days: list[dict[str, object]] = [
                    {
                        "observed_at": snapshot.observed_at.isoformat(),
                        "records": snapshot.records,
                    }
                    for snapshot in snapshots
                ]
                return {
                    "source_id": source.source_id,
                    "start": args.start.isoformat(),
                    "end": args.end.isoformat(),
                    "scope": "exact_retained_native_receipt",
                    "fetched_at": args.fetched_at.astimezone(UTC).isoformat(
                        timespec="microseconds"
                    ),
                    "not_retained_ranges": _unretained_ranges(
                        args.start, args.end, [snapshot.observed_at for snapshot in snapshots]
                    ),
                    **_retained_days_output(receipt_days, nonempty=args.nonempty),
                }
            days: list[dict[str, object]] = [
                {
                    "observed_at": observed,
                    "fetched_at": fetched,
                    "checked_at": checked,
                    "records": decode_records(payload),
                }
                for _, observed, fetched, _, payload, checked in read_snapshot_rows(
                    connection, args.start, args.end, source_id=source.source_id
                )
            ]
        return {
            "source_id": source.source_id,
            "start": args.start.isoformat(),
            "end": args.end.isoformat(),
            "scope": "current_retained_native_records",
            **_retained_days_output(days, nonempty=args.nonempty),
        }
    if args.latest_retained and args.published_on is not None:
        raise ValueError("choose --published-on or --latest-retained, not both")
    if (
        (args.published_on is None and not args.latest_retained)
        or args.cutoff is None
        or args.cutoff.utcoffset() is None
    ):
        raise ValueError(
            "read requires --start/--end or a publication selection and timezone-aware --cutoff"
        )
    if source.provider == "cao_consumer_confidence":
        with closing(open_read_only_connection(args.db)) as connection:
            validate_current_schema(connection)
            connection.execute("BEGIN")
            return read_saved_consumer_confidence(
                connection,
                source_id=source.source_id,
                published_on=args.published_on,
                cutoff=args.cutoff,
            )
    if source.provider == "mlit_existing_housing":
        reader = read_saved_volume_series
    elif source.provider == "meti_commerce_channels":
        reader = read_saved_commerce_channels
    elif source.provider == "meti_plastic_film":
        reader = read_saved_plastic_film
    elif source.provider == "mhlw_dispensing_medias":
        reader = read_saved_dispensing_medias
    elif source.provider == "mhlw_labor_economy":
        reader = read_saved_labor_economy
    elif source.provider == "mlit_prime_orders":
        reader = read_saved_prime_orders
    elif source.provider == "zenshinhoren_credit_guarantee":
        reader = read_saved_credit_guarantees
    elif source.provider == "meti_ita_food_demand":
        reader = read_saved_activity_series
    else:
        raise ValueError("no native publication reader for the requested source")
    with closing(open_read_only_connection(args.db)) as connection:
        validate_current_schema(connection)
        connection.execute("BEGIN")
        published_on = args.published_on
        if args.latest_retained:
            published_on = latest_retained_document_date(
                connection,
                source.source_id,
                published_through=args.cutoff.astimezone(JST).date(),
                cutoff=args.cutoff,
            )
            if published_on is None:
                raise ValueError("no retained publication by the requested cutoff")
        if args.series_code is not None:
            series_reader = (
                read_saved_prime_orders
                if source.provider == "mlit_prime_orders"
                else read_saved_activity_series
            )
            return series_reader(
                connection,
                source_id=source.source_id,
                published_on=published_on,
                cutoff=args.cutoff,
                series_codes=args.series_code,
            )
        return reader(
            connection,
            source_id=source.source_id,
            published_on=published_on,
            cutoff=args.cutoff,
        )


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.command == "groups":
            print(json.dumps([{"group": group} for group in acquisition_groups()]))
            return 0
        if args.command == "list":
            sources = sorted(load_sources().values(), key=lambda item: item.source_id)
            if args.format == "json":
                print(json.dumps([asdict(source) for source in sources], ensure_ascii=False))
            else:
                print("source_id\tprovider\tfrequency\tsource_url")
                for source in sources:
                    print(
                        f"{source.source_id}\t{source.provider}\t{source.frequency}\t{source.source_url}"
                    )
            return 0
        if args.command == "read":
            print(json.dumps(_read_retained(args), ensure_ascii=False, allow_nan=False))
            return 0
        if args.command in {
            "accept-wdi-annual",
            "accept-oecd-employment-rate",
            "accept-oecd-fixed-capital-formation",
        }:
            print(json.dumps(_accept_fixed_original(args), ensure_ascii=False, allow_nan=False))
            return 0
        load_project_env()
        source_ids = args.source_ids
        if args.group:
            members = [source.source_id for source in acquisition_group_sources(args.group)]
            if any(source_id not in members for source_id in source_ids):
                raise ValueError("selected source does not belong to the acquisition group")
            source_ids = source_ids or members
        if not source_ids:
            raise ValueError("select source IDs or an acquisition group")
        # A long local acquisition can overlap newer canonical publications.
        # Do not discard a real receipt merely because this working copy has its value.
        with retain_rechecks():
            outcomes = refresh_sources(
                source_ids,
                db_path=args.db,
                start=args.start,
                end=args.end,
                recent=args.recent,
            )
    except (
        OSError,
        sqlite3.Error,
        ValueError,
        EconomicSchemaError,
        IndicatorsProviderError,
    ) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    failures = []
    for outcome in outcomes:
        if isinstance(outcome, SourceRefreshSuccess):
            print(
                f"{outcome.source_id}\t{outcome.start}\t{outcome.end}\t{outcome.record_count}\tok"
            )
        elif isinstance(outcome, SourceRefreshFailure):
            failures.append(outcome)
            print(f"- {outcome.source_id}: {outcome.message}", file=sys.stderr)
    if failures:
        print(
            f"error: refresh failed for {len(failures)} of {len(outcomes)} sources: "
            + ", ".join(item.source_id for item in failures),
            file=sys.stderr,
        )
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
