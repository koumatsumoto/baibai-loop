"""口座を参照しない銘柄評価。L2の観測、作成者の判断、査読後の保存を分ける。"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from collections.abc import Iterator
from contextlib import ExitStack, closing
from datetime import UTC, date, datetime
from pathlib import Path
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

if TYPE_CHECKING:
    from baibai_engine.data_collection.providers.edinet.archive_native import NativeArchive
    from baibai_engine.data_collection.providers.edinet.list_native import NativeListReceipt
    from baibai_engine.machine_analysis.generation.contracts import (
        GeneratedModel,
        GenerationMetadata,
    )
    from baibai_engine.machine_analysis.generation.edinet_inputs import (
        EdinetModelInput,
        LocalEdinetResearchInput,
    )
    from baibai_engine.machine_analysis.observations.financials.edinet_cash_bridge import (
        SourceFieldRequest,
        SourceLabelRequest,
    )

from pydantic import ValidationError

from baibai_engine.opportunities.model import (
    OpportunityAssessment,
    OpportunityReview,
    ReviewedOpportunity,
)
from baibai_engine.opportunities.store import read_current, save_reviewed
from baibai_engine.primitives.json import unique_json_object
from baibai_engine.primitives.stocks import normalize_ticker
from baibai_engine.primitives.time import JST
from baibai_engine.storage.paths import RUNS_DB_PATH


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="baibai-engine opportunity")
    commands = parser.add_subparsers(dest="command", required=True)
    evidence = commands.add_parser(
        "evidence", help="read the issuer and its shared L2 context; not an executable quote"
    )
    evidence.add_argument("--runs-path", type=Path, default=RUNS_DB_PATH)
    evidence.add_argument("--generation-id", required=True)
    evidence.add_argument("--market", choices=("JP", "US"), required=True)
    evidence.add_argument(
        "--subject",
        action="append",
        required=True,
        help="JP code or exact US L2 instrument ID; repeat within one fixed generation",
    )
    evidence.add_argument(
        "--model",
        action="append",
        default=[],
        help="only the selected models on the exact subject (no shared context); repeat",
    )
    evidence.add_argument(
        "--market-context-db", type=Path, help="fixed App copy; broad issuer evidence only"
    )
    evidence.add_argument(
        "--market-context-asof", type=date.fromisoformat, help="market assessment target day (JST)"
    )
    evidence.add_argument(
        "--market-context-known-at",
        type=datetime.fromisoformat,
        help="research receipt cutoff with timezone",
    )
    evidence.add_argument(
        "--edinet-cash-flow",
        action="store_true",
        help="also resolve retained Japanese cash-flow sources; optional retained source read",
    )
    evidence.add_argument(
        "--edinet-mirror",
        type=Path,
        help="read the fixed EDINET sources from this private mirror only, without R2",
    )
    evidence.add_argument(
        "--edinet-source-field",
        action="append",
        nargs=2,
        default=[],
        metavar=("QNAME", "CONTEXT"),
        help="read exact reported cells in the selected retained JP annual/interim EDINET source; "
        "repeat for specific fields",
    )
    evidence.add_argument(
        "--edinet-source-label",
        action="append",
        nargs=2,
        default=[],
        metavar=("LABEL", "CONTEXT"),
        help="find actual reported labels containing this literal text in an exact context "
        "of the selected retained JP EDINET source",
    )
    evidence.add_argument(
        "--edinet-source-prior-annual",
        action="store_true",
        help="also look up the requested exact fields/labels in the preceding annual source "
        "of the same proven retained cash-flow bridge",
    )
    jp_close = commands.add_parser(
        "retained-jp-close",
        help="read one unadjusted J-Quants close and session prices from a fixed Market store",
        description=(
            "Read only the requested ticker and session from an already verified Market copy. "
            "This is not proof of screening adoption, a first receipt, or a trade."
        ),
    )
    jp_close.add_argument("--ticker", required=True, help="four-character JP code")
    jp_close.add_argument("--session", type=date.fromisoformat, required=True)
    jp_close.add_argument("--market-path", type=Path, required=True, help="fixed Market SQLite")
    balance_sheet = commands.add_parser(
        "retained-jp-balance-sheet",
        help="locate or read one explicit retained Japanese quarterly balance-sheet PDF",
        description="Read a complete local or fixed-Lake JPX source bundle at a receipt cutoff. "
        "Locate matching declarations without reading response bodies with --locate. "
        "No new provider retrieval, financial model or ledger update.",
    )
    balance_source = balance_sheet.add_mutually_exclusive_group(required=True)
    balance_source.add_argument("--receipts-path", type=Path)
    balance_source.add_argument("--release", help="fixed Lake release")
    balance_sheet.add_argument("--manifest-sha256")
    balance_sheet.add_argument("--mirror", type=Path)
    balance_sheet.add_argument("--bucket", help="read missing fixed objects from this R2 bucket")
    balance_sheet.add_argument("--bundle-started-on", type=date.fromisoformat, help="UTC start day")
    balance_mode = balance_sheet.add_mutually_exclusive_group(required=True)
    balance_mode.add_argument("--bundle-id")
    balance_mode.add_argument(
        "--locate", action="store_true", help="list matching fixed headers only"
    )
    balance_sheet.add_argument(
        "--bundle-started-through", type=date.fromisoformat, help="UTC end day for --locate"
    )
    balance_sheet.add_argument("--resource-name", required=True)
    balance_sheet.add_argument("--source-sha256", help="required for a local receipt file")
    balance_sheet.add_argument(
        "--as-of", type=date.fromisoformat, help="required to extract a balance sheet"
    )
    balance_sheet.add_argument("--known-at", type=datetime.fromisoformat, required=True)
    own_shares = commands.add_parser(
        "retained-edinet-own-shares",
        help="read one explicit EDINET own-share report from local original files",
        description=(
            "Read an exact type-1 original (220) and its native list receipt, optionally "
            "an explicitly linked correction (230). No network, financial-period selection "
            "or ledger update."
        ),
    )
    own_shares.add_argument("--list-body", type=Path, required=True)
    own_shares.add_argument("--list-receipt", type=Path, required=True)
    own_shares.add_argument("--archive", type=Path, required=True)
    own_shares.add_argument("--archive-metadata", type=Path, required=True)
    own_shares.add_argument("--as-of", type=date.fromisoformat, required=True)
    own_shares.add_argument("--known-at", type=datetime.fromisoformat, required=True)
    own_shares.add_argument("--correction-list-body", type=Path)
    own_shares.add_argument("--correction-list-receipt", type=Path)
    own_shares.add_argument("--correction-archive", type=Path)
    own_shares.add_argument("--correction-archive-metadata", type=Path)
    capital_pair = commands.add_parser(
        "retained-edinet-capital-action",
        help="read one explicit retained completed ordinary issuance and treasury disposal report",
        description=(
            "Read the supported original EDINET 180 Type 1 filing and its native list receipt. "
            "No new retrieval or current share adjustment."
        ),
    )
    for source in ("list-body", "list-receipt", "archive", "archive-metadata"):
        capital_pair.add_argument("--" + source, type=Path, required=True)
    capital_pair.add_argument("--as-of", type=date.fromisoformat, required=True)
    capital_pair.add_argument("--known-at", type=datetime.fromisoformat, required=True)
    draft = commands.add_parser(
        "draft", help="validate and print an authored assessment with its cited price and evidence"
    )
    draft.add_argument(
        "--public-view",
        action="store_true",
        help="preview the public row from this unsigned draft; does not review or publish",
    )
    digest = commands.add_parser("digest", help="print the exact assessment digest")
    digest.add_argument(
        "--for-review", action="store_true", help="check new assessment requirements before hashing"
    )
    save = commands.add_parser("save", help="save the assessment and its independent review")
    for command in (draft, digest, save):
        command.add_argument("--assessment", type=Path, required=True)
    save.add_argument("--review", type=Path, required=True)
    listing = commands.add_parser("list", help="list reviewed assessments in the local database")
    listing.add_argument("--market", choices=("JP", "US"))
    for command in (save, listing):
        command.add_argument(
            "--db", type=Path, required=True, help="dedicated opportunity database"
        )
    return parser


def _retained_jp_close(args: argparse.Namespace) -> dict[str, object]:
    from baibai_engine.machine_analysis.observations.jquants_decode import JQuantsProviderError
    from baibai_engine.machine_analysis.observations.prices.price_models import (
        jquants_positive_number,
    )
    from baibai_engine.machine_analysis.observations.prices.price_reader import (
        read_retained_jquants_session,
        retained_session_rows_unavailable,
    )
    from baibai_engine.storage.sqlite.source_cache.lake_origin import (
        LakeStoreOriginError,
        read_lake_store_origin_from_connection,
    )
    from baibai_engine.storage.sqlite.source_cache.read import connect_read_only
    from baibai_engine.storage.sqlite.source_cache.schema import SQLiteSchemaError

    ticker = normalize_ticker(args.ticker)
    try:
        with closing(connect_read_only(args.market_path)) as connection:
            connection.execute("BEGIN")
            origin = read_lake_store_origin_from_connection(connection)
            if origin is None:
                raise ValueError("market_origin_not_recorded")
            bars = read_retained_jquants_session(connection, ticker=ticker, session=args.session)
            if bars == [] and retained_session_rows_unavailable(connection, args.session):
                raise ValueError("retained_jp_price_rows_unavailable")
    except LakeStoreOriginError as exc:
        raise ValueError("market_origin_invalid") from exc
    except (JQuantsProviderError, SQLiteSchemaError, sqlite3.Error) as exc:
        raise ValueError("fixed_market_read_failed") from exc
    if bars is None:
        raise ValueError("retained_jp_price_coverage_unavailable")
    if not bars or bars[0].bar.close <= 0:
        raise ValueError("retained_jp_close_not_found")
    observed = bars[0]
    bar = observed.bar
    low, high = observed.session_range or (None, None)
    return {
        "market": "JP",
        "ticker": bar.ticker,
        "session": bar.traded_at.isoformat(),
        "close_yen": bar.close,
        "open_yen": observed.open_price,
        "session_low_yen": low,
        "session_high_yen": high,
        "volume": bar.volume,
        "turnover_value_yen": jquants_positive_number(bar.turnover_value),
        "price_basis": "unadjusted_daily_close",
        "source": "jquants.daily_bars",
        "release_id": origin.release_id,
        "release_manifest_sha256": origin.release_manifest_sha256,
    }


def _retained_jp_balance_sheet(args: argparse.Namespace) -> dict[str, object]:
    from hashlib import sha256

    from baibai_engine.data_collection.providers.jpx.receipt_store import validate_receipts
    from baibai_engine.data_collection.providers.jpx.receipts import read_complete_bundle
    from baibai_engine.machine_analysis.observations.financials.quarterly_balance_pdf import (
        extract_quarterly_balance_sheet,
    )

    if args.known_at.utcoffset() is None or args.known_at > datetime.now(UTC):
        raise ValueError("known-at must be a recorded, nonfuture instant with a timezone")
    if args.locate:
        if args.release is None or args.as_of is not None or args.source_sha256 is not None:
            raise ValueError("--locate requires --release without --as-of or --source-sha256")
    elif args.as_of is None or args.bundle_started_through is not None:
        raise ValueError(
            "balance extraction requires --as-of; --bundle-started-through is for --locate"
        )
    fixed_identity: dict[str, object] = {}
    if args.release is not None:
        from baibai_engine.data_collection.providers.jpx.fixed_reader import (
            locate_fixed_financial_bundles,
            read_fixed_complete_bundle,
        )
        from baibai_engine.storage.snapshots.objects import (
            LakeCredentialError,
            LakeObjectCache,
            LakeObjectError,
            open_lake_source,
        )
        from baibai_engine.storage.snapshots.reader import LakeReadError, resolve_release

        if args.manifest_sha256 is None or args.mirror is None or args.bundle_started_on is None:
            raise ValueError(
                "fixed JPX reads require --manifest-sha256, --mirror and --bundle-started-on"
            )
        try:
            with open_lake_source(mirror=args.mirror, bucket=args.bucket) as source:
                release = resolve_release(
                    source, args.release, manifest_sha256=args.manifest_sha256
                )
                cache = LakeObjectCache(root=args.mirror, source=source)
                if args.locate:
                    end = args.bundle_started_through or args.bundle_started_on
                    return {
                        "release_id": release.release_id,
                        "release_manifest_sha256": release.manifest_sha256,
                        "resource_name": args.resource_name,
                        "bundle_started_on": args.bundle_started_on.isoformat(),
                        "bundle_started_through": end.isoformat(),
                        "known_at": args.known_at.isoformat(),
                        "header_only": True,
                        "bundles": locate_fixed_financial_bundles(
                            release,
                            cache,
                            resource_name=args.resource_name,
                            started_from=args.bundle_started_on,
                            started_through=end,
                            known_at=args.known_at,
                        ),
                    }
                bundle = read_fixed_complete_bundle(
                    release,
                    cache,
                    bundle_id=args.bundle_id,
                    started_on=args.bundle_started_on,
                    known_at=args.known_at,
                )
        except (LakeCredentialError, LakeObjectError, LakeReadError) as error:
            raise ValueError(str(error)) from error
        fixed_identity = {
            "release_id": release.release_id,
            "release_manifest_sha256": release.manifest_sha256,
        }
    else:
        if args.source_sha256 is None:
            raise ValueError("local JPX receipts require --source-sha256")
        if any(
            value is not None
            for value in (args.manifest_sha256, args.mirror, args.bucket, args.bundle_started_on)
        ):
            raise ValueError("fixed Lake read arguments require --release")
        with closing(
            sqlite3.connect(args.receipts_path.resolve().as_uri() + "?mode=ro", uri=True)
        ) as connection:
            connection.execute("BEGIN")
            validate_receipts(connection)
            bundle = read_complete_bundle(connection, args.bundle_id)
    if bundle.collection_name != "financial_statements":
        raise ValueError("quarterly balance sheet requires a financial statements bundle")
    assert bundle.completed_at is not None  # read_complete_bundle verifies the whole packet.
    if bundle.completed_at > args.known_at:
        raise ValueError("JPX bundle completed after the research cutoff")
    receipt = next(
        (item for item in bundle.responses if item.resource_name == args.resource_name), None
    )
    if receipt is None or not receipt.resource_name.startswith("pdf:"):
        raise ValueError("one retained actual financial PDF resource is required")
    response = receipt.response
    if response.content_type != "application/pdf":
        raise ValueError("retained JPX response is not a PDF")
    if args.source_sha256 is not None and sha256(response.body).hexdigest() != args.source_sha256:
        raise ValueError("retained JPX PDF differs from its pinned source digest")
    assert args.as_of is not None  # Only the header locator omits the valuation date.
    result = extract_quarterly_balance_sheet(
        content=response.body,
        source_url=response.requested_url,
        received_at=response.received_at,
        bundle_id=bundle.bundle_id,
        resource_name=receipt.resource_name,
        as_of=args.as_of,
        known_at=args.known_at,
    ).model_dump(mode="json")
    return {**result, **fixed_identity}


def _read_edinet_report_sources(
    list_body: Path, list_entry: Path, archive_path: Path, archive_metadata: Path
) -> tuple[NativeListReceipt, NativeArchive]:
    from hashlib import sha256
    from zlib import error as ZlibError

    from baibai_engine.data_collection.providers.edinet.archive_native import (
        ArchiveMetadata,
        NativeArchive,
    )
    from baibai_engine.data_collection.providers.edinet.list_native import NativeListReceipt

    entry = _read_authored_json(list_entry, flag="list receipt")
    if (
        not isinstance(entry, dict)
        or set(entry) != {"receipt_id", "doc_date", "received_at_utc", "sha256"}
        or not all(isinstance(value, str) for value in entry.values())
    ):
        raise ValueError("list receipt must be one native list head entry")
    body = list_body.read_bytes()
    if sha256(body).hexdigest() != entry["sha256"]:
        raise ValueError("retained EDINET list body differs from its receipt digest")
    try:
        list_receipt = NativeListReceipt(
            entry["receipt_id"],
            date.fromisoformat(entry["doc_date"]),
            datetime.fromisoformat(entry["received_at_utc"]),
            body,
        )
    except (EOFError, ZlibError) as error:
        raise ValueError("retained EDINET list body has an invalid gzip stream") from error
    metadata = ArchiveMetadata.model_validate_json(
        json.dumps(_read_authored_json(archive_metadata, flag="archive metadata"))
    )
    return list_receipt, NativeArchive(metadata, archive_path.read_bytes())


def _retained_edinet_capital_action(args: argparse.Namespace) -> dict[str, object]:
    from baibai_engine.machine_analysis.observations.financials import edinet_capital_action_report

    if args.known_at.utcoffset() is None or args.known_at > datetime.now(UTC):
        raise ValueError("known-at must be a recorded, nonfuture instant with a timezone")
    sources = _read_edinet_report_sources(
        args.list_body, args.list_receipt, args.archive, args.archive_metadata
    )
    return edinet_capital_action_report.read_completed_ordinary_capital_report(
        *sources, as_of=args.as_of, known_at=args.known_at
    ).model_dump(mode="json")


def _retained_edinet_own_shares(args: argparse.Namespace) -> dict[str, object]:
    from baibai_engine.machine_analysis.observations.financials.edinet_own_shares import (
        read_own_share_report,
    )

    if args.known_at.utcoffset() is None or args.known_at > datetime.now(UTC):
        raise ValueError("known-at must be a recorded, nonfuture instant with a timezone")
    correction_paths = (
        args.correction_list_body,
        args.correction_list_receipt,
        args.correction_archive,
        args.correction_archive_metadata,
    )
    if any(path is not None for path in correction_paths) and not all(
        path is not None for path in correction_paths
    ):
        raise ValueError("an explicit correction requires all four retained source files")
    original = _read_edinet_report_sources(
        args.list_body, args.list_receipt, args.archive, args.archive_metadata
    )
    if all(path is not None for path in correction_paths):
        correction = _read_edinet_report_sources(*correction_paths)
        # The interpretation and exact parent lineage belong to the source reader.
        return read_own_share_report(
            *original,
            as_of=args.as_of,
            known_at=args.known_at,
            correction_list_receipt=correction[0],
            correction_archive=correction[1],
        ).model_dump(mode="json")
    return read_own_share_report(*original, as_of=args.as_of, known_at=args.known_at).model_dump(
        mode="json"
    )


def _selected_edinet_source(
    financial: object, document_type: str, *, usgaap_summary_requested: bool = False
) -> tuple[str, str, str | None, str, str] | None:
    """The selected EDINET observation, not the latest J-Quants statement."""
    if (
        not isinstance(financial, dict)
        or document_type not in {"120", "130", "160", "170"}
        or financial.get("edinet_document_type") != document_type
    ):
        return None
    flows = financial.get("edinet_reported_flows")
    if not isinstance(flows, dict) or flows.get("period_kind") != (
        "annual" if document_type in {"120", "130"} else "interim"
    ):
        return None
    doc = flows.get("source_doc_id")
    submitted = financial.get("edinet_source_submit_datetime")
    basis = flows.get("consolidation_basis")
    period = flows.get("filing_fiscal_period")
    if (
        not isinstance(doc, str)
        or doc != financial.get("edinet_source_doc_id")
        or not isinstance(submitted, str)
        or not isinstance(period, dict)
    ):
        return None
    start, end = period.get("start"), period.get("end")
    if not isinstance(start, str) or not isinstance(end, str):
        return None
    if any(
        financial.get(key) not in (None, value)
        for key, value in (
            ("edinet_source_period_start", start),
            ("edinet_source_period_end", end),
        )
    ):
        return None
    if basis not in ("consolidated", "non_consolidated"):
        # A named raw request may read only the verified US GAAP summary of a
        # selected unsupported archive. Unknown model scope is not defaulted.
        failures = financial.get("edinet_failure_reasons")
        if not (
            usgaap_summary_requested
            and document_type == "160"
            and basis is None
            and financial.get("consolidation_basis") is None
            and financial.get("cash_bridge_sources") is None
            and isinstance(failures, str)
            and "accounting_standard_dei_unsupported" in failures.split(",")
            and financial.get("edinet_source_period_start") == start
            and financial.get("edinet_source_period_end") == end
        ):
            return None
    return doc, submitted, basis, start, end


def _selected_annual_cash_source(financial: object) -> tuple[str, str, str | None, str, str] | None:
    return _selected_edinet_source(financial, "120")


class _EdinetResearchInput:
    """Resolve the generation's fixed metadata once, only for eligible subjects."""

    def __init__(self, scope: GenerationMetadata, stack: ExitStack, mirror: Path | None) -> None:
        self.scope = scope
        self.stack = stack
        self.mirror = mirror
        self.fixed: EdinetModelInput | LocalEdinetResearchInput | None = None
        self.failure: BaseException | None = None

    def read(self) -> EdinetModelInput | LocalEdinetResearchInput:
        from baibai_engine.data_collection.providers.edinet.models import EDINETProviderError
        from baibai_engine.machine_analysis.generation.edinet_inputs import (
            read_edinet_input,
            read_local_edinet_research_input,
        )
        from baibai_engine.storage.objects.r2 import (
            Boto3R2Store,
            LakePublishError,
            R2OperationStopped,
        )

        if self.failure is not None:
            raise self.failure
        if self.fixed is None:
            try:
                saved = self.scope.inputs["edinet"]
                if self.mirror is not None:
                    self.fixed = read_local_edinet_research_input(self.mirror, saved)
                else:
                    store = self.stack.enter_context(
                        closing(
                            Boto3R2Store(
                                bucket=os.environ.get("R2_STORES_BUCKET") or "baibai-stores"
                            )
                        )
                    )
                    self.fixed = read_edinet_input(store, saved)
            except (
                EDINETProviderError,
                LakePublishError,
                OSError,
                R2OperationStopped,
                ValueError,
            ) as exc:
                self.failure = exc
                raise
        return self.fixed


def _edinet_research_evidence(
    scope: GenerationMetadata,
    model: GeneratedModel | None,
    *,
    include_cash: bool,
    requests: tuple[SourceFieldRequest, ...],
    labels: tuple[SourceLabelRequest, ...],
    include_prior_annual: bool = False,
    mirror: Path | None = None,
    shared_input: _EdinetResearchInput | None = None,
) -> dict[str, object]:
    from baibai_engine.data_collection.providers.edinet.fields import filing_submitted_at
    from baibai_engine.data_collection.providers.edinet.models import EDINETProviderError
    from baibai_engine.machine_analysis.observations.financials.edinet_cash_bridge import (
        CashBridgeSources,
        SelectedEdinetResearchReader,
        read_annual_cash_research,
        read_edinet_pair_research,
        read_selected_edinet_fields,
        read_selected_interim_research,
        usgaap_summary_source_requests,
    )
    from baibai_engine.storage.objects.r2 import (
        LakePublishError,
        R2Error,
        R2OperationStopped,
    )

    financial = model.payload.get("financial") if model else None
    pair = financial.get("cash_bridge_sources") if isinstance(financial, dict) else None
    basis = financial.get("consolidation_basis") if isinstance(financial, dict) else None
    saved = scope.inputs.get("edinet")
    annual = _selected_annual_cash_source(financial) if include_cash and pair is None else None
    interim = _selected_edinet_source(financial, "160") if include_cash else None
    document_type = financial.get("edinet_document_type") if isinstance(financial, dict) else None
    selected = (
        _selected_edinet_source(
            financial,
            document_type,
            usgaap_summary_requested=usgaap_summary_source_requests(requests, labels),
        )
        if (requests or labels) and isinstance(document_type, str)
        else None
    )
    source_fields = None
    prior_annual_source_fields = None
    field_reason = (
        "unproven_selected_source_scope" if selected is not None else "no_selected_retained_source"
    )
    result = None
    bounds = None
    post_period_events_note = None
    annual_result = None
    interim_result = None
    reason = "no_eligible_retained_source_pair"
    pair_eligible = (
        include_cash
        and pair is not None
        and isinstance(basis, str)
        and basis in {"consolidated", "non_consolidated"}
    )
    cash_eligible = annual is not None or (pair is None and interim is not None) or pair_eligible
    if saved is not None and model is not None and (cash_eligible or selected is not None):
        try:
            if cash_eligible:
                reason = "incomparable_or_unproven_periods"
            with ExitStack() as stack:
                fixed = (shared_input or _EdinetResearchInput(scope, stack, mirror)).read()
                if fixed.selected_at <= scope.evaluation_time:
                    selected_source = selected or interim
                    reader = SelectedEdinetResearchReader(
                        fixed.archives, selected_source[0] if selected_source else None
                    )
                    if selected is not None and isinstance(document_type, str):
                        try:
                            doc, submitted, selected_basis, start, end = selected
                            pinned = (
                                CashBridgeSources.model_validate(pair).interim
                                if pair is not None
                                else None
                            )
                            if pinned is None or document_type == "160":
                                source_fields = read_selected_edinet_fields(
                                    model.subject,
                                    reader,
                                    doc_id=doc,
                                    document_type=document_type,
                                    submitted_at=filing_submitted_at(submitted),
                                    expected_period=(
                                        date.fromisoformat(start),
                                        date.fromisoformat(end),
                                    ),
                                    basis=selected_basis,
                                    cutoff=scope.evaluation_time,
                                    requests=requests,
                                    pinned_source=pinned,
                                    labels=labels,
                                )
                            if source_fields is not None:
                                source_fields["source_selection_at"] = fixed.selected_at.isoformat()
                        except (
                            EDINETProviderError,
                            LakePublishError,
                            OSError,
                            R2OperationStopped,
                            ValueError,
                        ) as exc:
                            field_reason = "retained_source_read_failed"
                            print(
                                f"optional EDINET source fields unavailable: {type(exc).__name__}",
                                file=sys.stderr,
                            )
                    if annual is not None:
                        doc, submitted, annual_basis, start, end = annual
                        assert annual_basis is not None
                        annual_result = read_annual_cash_research(
                            model.subject,
                            fixed.archives,
                            doc_id=doc,
                            submitted_at=filing_submitted_at(submitted),
                            expected_period=(date.fromisoformat(start), date.fromisoformat(end)),
                            basis=annual_basis,
                            cutoff=scope.evaluation_time,
                            reader=reader,
                        )
                        if annual_result is not None:
                            annual_result["source_selection_at"] = fixed.selected_at.isoformat()
                    elif (pair is None and interim is not None) or pair_eligible:
                        research: Iterator[tuple[str, dict[str, object]]]
                        if pair is None and interim is not None:
                            doc, submitted, interim_basis, start, end = interim
                            assert interim_basis is not None
                            research = read_selected_interim_research(
                                model.subject,
                                reader,
                                doc_id=doc,
                                submitted_at=filing_submitted_at(submitted),
                                expected_period=(
                                    date.fromisoformat(start),
                                    date.fromisoformat(end),
                                ),
                                basis=interim_basis,
                                cutoff=scope.evaluation_time,
                            )
                        else:
                            assert isinstance(basis, str)
                            sources = CashBridgeSources.model_validate(pair)
                            selected_interim_period = None
                            if interim is not None:
                                doc, submitted, interim_basis, start, end = interim
                                try:
                                    if (
                                        doc == sources.interim.doc_id
                                        and filing_submitted_at(submitted)
                                        == sources.interim.submitted_at
                                        and interim_basis == basis
                                    ):
                                        selected_interim_period = (
                                            date.fromisoformat(start),
                                            date.fromisoformat(end),
                                        )
                                except ValueError:
                                    # Unproven model metadata is not an independent current source.
                                    pass
                            research = read_edinet_pair_research(
                                model.subject,
                                sources,
                                fixed.archives,
                                basis=basis,
                                cutoff=scope.evaluation_time,
                                reader=reader,
                                selected_interim_period=selected_interim_period,
                                prior_annual_requests=requests
                                if include_prior_annual and source_fields is not None
                                else (),
                                prior_annual_labels=labels
                                if include_prior_annual and source_fields is not None
                                else (),
                            )
                        for kind, value in research:
                            if kind == "cash_flow":
                                result = value
                            elif kind == "interim_cash_flow":
                                value["source_selection_at"] = fixed.selected_at.isoformat()
                                interim_result = value
                            elif kind == "ordinary_share_bounds":
                                bounds = value
                            elif kind == "post_period_events_note":
                                post_period_events_note = value
                            elif kind == "prior_annual_source_fields":
                                value["source_selection_at"] = fixed.selected_at.isoformat()
                                prior_annual_source_fields = value
        except (
            EDINETProviderError,
            LakePublishError,
            OSError,
            R2OperationStopped,
            ValueError,
        ) as exc:
            # Stop the optional source read, retaining the issuer and its locally read context.
            if shared_input is not None and (
                isinstance(exc, R2OperationStopped)
                or (isinstance(exc, R2Error) and exc.http_status in (403, 429))
            ):
                shared_input.failure = exc
            if cash_eligible:
                reason = "retained_source_read_failed"
            if selected is not None and source_fields is None:
                field_reason = "retained_source_read_failed"
            print(
                f"optional EDINET {'cash-flow evidence' if include_cash else 'source fields'} "
                f"unavailable: {type(exc).__name__}",
                file=sys.stderr,
            )
    out: dict[str, object] = (
        {
            "supplemental_edinet_cash_flow": result,
            **({"reported_ordinary_share_bounds": bounds} if bounds is not None else {}),
            **(
                {"reported_post_period_events_note": post_period_events_note}
                if post_period_events_note is not None
                else {}
            ),
            **(
                {"reported_edinet_annual_cash_flow": annual_result}
                if annual_result is not None
                else {}
            ),
            **(
                {"reported_edinet_interim_cash_flow": interim_result}
                if result is None and interim_result is not None
                else {}
            ),
            **(
                {"edinet_cash_flow_unavailable": reason}
                if result is None
                and annual_result is None
                and (interim_result is None or pair_eligible)
                else {}
            ),
        }
        if include_cash
        else {}
    )
    if requests or labels:
        out["reported_edinet_source_fields"] = source_fields
        if source_fields is None:
            out["edinet_source_fields_unavailable"] = field_reason
    if include_prior_annual:
        out["reported_edinet_prior_annual_source_fields"] = prior_annual_source_fields
        if prior_annual_source_fields is None:
            out["edinet_prior_annual_source_fields_unavailable"] = (
                "no_eligible_retained_source_pair"
                if not pair_eligible
                else field_reason
                if source_fields is None
                else "unproven_prior_annual_source_scope"
                if result is not None
                else reason
            )
    return out


def _evidence(args: argparse.Namespace) -> dict[str, object]:
    from baibai_engine.investment_judgment.workflow.generated_inputs import (
        evidence_notes,
        market_context_evidence_roles,
    )
    from baibai_engine.machine_analysis.generation.contracts import research_subjects
    from baibai_engine.machine_analysis.generation.query import (
        read_research_model_inputs,
        stream_generation_subjects,
    )

    requests: tuple[SourceFieldRequest, ...] = ()
    labels: tuple[SourceLabelRequest, ...] = ()
    if args.edinet_source_field or args.edinet_source_label:
        from baibai_engine.machine_analysis.observations.financials.edinet_cash_bridge import (
            source_field_requests,
            source_label_requests,
        )

        requests = source_field_requests(args.edinet_source_field)
        labels = source_label_requests(args.edinet_source_label)
    if args.edinet_source_prior_annual and not (args.edinet_cash_flow and (requests or labels)):
        raise ValueError(
            "--edinet-source-prior-annual requires --edinet-cash-flow "
            "and an exact source field or label"
        )
    edinet_options = args.edinet_cash_flow or bool(requests or labels)
    if args.edinet_mirror is not None and not edinet_options:
        raise ValueError("--edinet-mirror requires an EDINET source read")
    subjects = tuple(args.subject)
    requested_models = tuple(args.model)
    market_options = (
        args.market_context_db,
        args.market_context_asof,
        args.market_context_known_at,
    )
    include_market_assessment = any(value is not None for value in market_options)
    if include_market_assessment:
        if requested_models or not all(value is not None for value in market_options):
            raise ValueError(
                "market judgment requires broad evidence, a fixed App copy and both cutoff inputs"
            )
        from baibai_engine.investment_judgment.workflow.selection import validate_input_known_at

        validate_input_known_at(args.market_context_known_at, now=datetime.now(UTC))
        if args.market_context_asof > args.market_context_known_at.astimezone(JST).date():
            raise ValueError("market judgment date exceeds the Japan cutoff date")
    multiple_subjects = len(subjects) > 1
    multiple_models = len(requested_models) > 1
    if len(set(subjects)) != len(subjects):
        raise ValueError("duplicate evidence subjects")
    if len(set(requested_models)) != len(requested_models):
        raise ValueError("duplicate evidence models")
    if (
        multiple_subjects
        and edinet_options
        and (requests or labels or requested_models != ("company_financials",))
    ):
        raise ValueError(
            "multiple subjects cannot use optional EDINET source reads except "
            "--model company_financials --edinet-cash-flow"
        )
    if multiple_models and edinet_options:
        raise ValueError("multiple models cannot use optional EDINET source reads")
    if edinet_options and (
        args.market != "JP" or requested_models not in ((), ("company_financials",))
    ):
        raise ValueError("optional EDINET source reads apply only to Japanese company financials")
    if not requested_models:
        # L2 owns sector/market membership. A shared observation is a research
        # input, not evidence that the issuer is exposed or a valuation adjustment.
        scope = read_research_model_inputs(
            args.generation_id, targets=subjects, market=args.market, path=args.runs_path
        )
        if scope is None:
            raise ValueError("generation not found for the requested market")
        observed = {model.subject for model in scope.models}
        if any(subject not in observed for subject in subjects):
            raise ValueError("no saved issuer observation for this subject")
        market_assessment: dict[str, object] = {}
        if include_market_assessment:
            from baibai_engine.investment_judgment.market_assessment.projection import (
                assessment_projection,
            )
            from baibai_engine.investment_judgment.market_assessment.query import latest_assessment
            from baibai_engine.investment_judgment.workflow.selection import (
                validate_generation_cutoff,
            )

            cutoff = args.market_context_known_at
            # The market-assessment date is JST, not the issuer's trading date.
            market_day = cutoff.astimezone(
                JST if scope.market == "JP" else ZoneInfo("America/New_York")
            ).date()
            validate_generation_cutoff(
                scope.as_of, scope.evaluation_time, as_of=market_day, known_at=cutoff
            )
            judgment = latest_assessment(
                args.market_context_db, as_of=args.market_context_asof, known_at=cutoff
            )
            if judgment is not None and judgment.recorded_at is None:
                raise ValueError("market judgment has no confirmed App receipt")
            market_assessment = {
                "market_context_as_of": args.market_context_asof.isoformat(),
                "market_context_known_at": cutoff.isoformat(),
                "saved_market_context_assessment": None
                if judgment is None
                else assessment_projection(judgment, as_of=args.market_context_asof),
            }

        def issuer_notes(subject: str, models: tuple[GeneratedModel, ...]) -> dict[str, object]:
            return {
                **evidence_notes(scope, scope.result("company_financials", subject)),
                **market_context_evidence_roles(
                    scope, subject=subject, models=models, shared_read=True
                ),
            }

        if multiple_subjects:
            # Share exact owner rows only once. Use the L2 closure to avoid
            # attributing one requested issuer's industry context to another.
            entries = []
            for subject in subjects:
                observation_subjects = research_subjects(scope, (subject,))
                included = set(observation_subjects)
                entries.append(
                    {
                        "subject": subject,
                        "observation_subjects": observation_subjects,
                        **issuer_notes(
                            subject,
                            tuple(model for model in scope.models if model.subject in included),
                        ),
                    }
                )
            return {
                "market": scope.market,
                **market_assessment,
                **scope.model_dump(
                    mode="json",
                    include={
                        "generation_id",
                        "as_of",
                        "evaluation_time",
                        "subject_plan",
                        "models",
                        "storage_predecessor",
                    },
                ),
                "subjects": entries,
            }
        subject = subjects[0]
        financial = scope.result("company_financials", subject)
        return {
            "market": scope.market,
            **market_assessment,
            "subject": subject,
            **issuer_notes(subject, scope.models),
            **(
                _edinet_research_evidence(
                    scope,
                    financial,
                    include_cash=args.edinet_cash_flow,
                    requests=requests,
                    labels=labels,
                    include_prior_annual=args.edinet_source_prior_annual,
                    mirror=args.edinet_mirror,
                )
                if edinet_options
                else {}
            ),
            **scope.model_dump(
                mode="json",
                include={
                    "generation_id",
                    "as_of",
                    "evaluation_time",
                    "subject_plan",
                    "models",
                    "storage_predecessor",
                },
            ),
        }

    model_ids = requested_models
    if (
        args.market == "JP"
        and "company_financials" in model_ids
        and "market_context" not in model_ids
    ):
        # The issuer market model is also needed for financial evidence notes.
        model_ids = (*model_ids, "market_context")
    with (
        stream_generation_subjects(
            args.generation_id,
            market=args.market,
            subjects=subjects,
            model_ids=model_ids,
            path=args.runs_path,
        ) as saved,
        ExitStack() as stack,
    ):
        if saved is None:
            raise ValueError("generation not found for the requested market")
        metadata, rows = saved
        shared_input = (
            _EdinetResearchInput(metadata, stack, args.edinet_mirror)
            if multiple_subjects and edinet_options
            else None
        )
        for subject in subjects:
            metadata.require_stock_target(subject)
        base = {
            "market": metadata.market,
            "generation_id": metadata.generation_id,
            "as_of": metadata.as_of.isoformat(),
            "evaluation_time": metadata.evaluation_time.isoformat(),
            **metadata.model_dump(mode="json", include={"storage_predecessor"}),
        }
        evidence = {}
        for subject, models in rows:
            by_model = {item.model_id: item for item in models}
            for model_id in requested_models:
                model = by_model.get(model_id)
                if model is None:
                    continue
                evidence[subject, model_id] = {
                    "observation": model.model_dump(mode="json"),
                    **evidence_notes(
                        metadata, model, issuer_market_context=by_model.get("market_context")
                    ),
                    **(
                        _edinet_research_evidence(
                            metadata,
                            model,
                            include_cash=args.edinet_cash_flow,
                            requests=requests,
                            labels=labels,
                            include_prior_annual=args.edinet_source_prior_annual,
                            mirror=args.edinet_mirror,
                            shared_input=shared_input,
                        )
                        if edinet_options
                        else {}
                    ),
                }
        if multiple_subjects or multiple_models:
            unobserved = set(requested_models) - {model_id for _, model_id in evidence}
            if unobserved and not unobserved <= {
                model_id
                for planned in metadata.subject_plan.values()
                if planned.scope == "stock"
                for model_id in planned.model_ids
            }:
                raise ValueError("no saved observation or planned stock model in this generation")
            missing = {"observation": None, "reason": "no_saved_observation"}
            if multiple_models:
                return {
                    **base,
                    "observations": [
                        {
                            "subject": subject,
                            "models": [
                                {"model_id": model_id, **evidence.get((subject, model_id), missing)}
                                for model_id in requested_models
                            ],
                        }
                        for subject in subjects
                    ],
                }
            return {
                **base,
                "observations": [
                    {
                        "subject": subject,
                        **evidence.get((subject, requested_models[0]), missing),
                    }
                    for subject in subjects
                ],
            }
        key = (subjects[0], requested_models[0])
        if key not in evidence:
            raise ValueError("no saved observation for this subject and model")
        return {**base, **evidence[key]}


def _read_authored_json(path: Path, *, flag: str) -> object:
    # 訂正前後の値が同じ原稿に残ると、後の値だけで旧査読が通り得る。
    text = path.read_text(encoding="utf-8")
    try:
        return json.loads(text, object_pairs_hook=unique_json_object)
    except json.JSONDecodeError as error:
        raise ValueError(f"{flag}: {error}") from None


def main(argv: list[str] | None = None, /) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.command == "evidence":
            if args.market == "JP":
                args.subject = [normalize_ticker(subject) for subject in args.subject]
            print(json.dumps(_evidence(args), ensure_ascii=False, allow_nan=False))
        elif args.command == "retained-jp-close":
            print(json.dumps(_retained_jp_close(args), ensure_ascii=False, allow_nan=False))
        elif args.command == "retained-jp-balance-sheet":
            print(json.dumps(_retained_jp_balance_sheet(args), ensure_ascii=False, allow_nan=False))
        elif args.command == "retained-edinet-capital-action":
            print(
                json.dumps(
                    _retained_edinet_capital_action(args), ensure_ascii=False, allow_nan=False
                )
            )
        elif args.command == "retained-edinet-own-shares":
            print(
                json.dumps(_retained_edinet_own_shares(args), ensure_ascii=False, allow_nan=False)
            )
        elif args.command == "list":
            rows = read_current(args.db, market=args.market)
            print(
                json.dumps(
                    [row.public_view().model_dump(mode="json") for row in rows],
                    ensure_ascii=False,
                    allow_nan=False,
                )
            )
        else:
            assessment = OpportunityAssessment.model_validate(
                _read_authored_json(args.assessment, flag="--assessment")
            )
            if args.command == "draft":
                if args.public_view:
                    print(
                        json.dumps(
                            {
                                "draft_public_view": assessment.draft_public_view().model_dump(
                                    mode="json"
                                )
                            },
                            ensure_ascii=False,
                            allow_nan=False,
                            indent=2,
                        )
                    )
                else:
                    print(assessment.model_dump_json(indent=2))
            elif args.command == "digest":
                if args.for_review:
                    assessment.require_new_reviewed_inputs()
                print(assessment.digest())
            else:
                review = OpportunityReview.model_validate(
                    _read_authored_json(args.review, flag="--review")
                )
                reviewed = ReviewedOpportunity(assessment=assessment, review=review)
                if reviewed.review.reviewed_at.astimezone(UTC) > datetime.now(UTC):
                    raise ValueError("reviewed_at is in the future")
                assessment.require_new_reviewed_inputs()
                print(save_reviewed(args.db, reviewed))
    except ValidationError as error:
        # Do not echo a pasted private URL or the assessment body on invalid input.
        reasons = [
            f"{'.'.join(map(str, item['loc'])) or 'record'}: {item['msg']}"
            for item in error.errors(include_input=False, include_context=False, include_url=False)
        ]
        print(f"error: {'; '.join(reasons)}", file=sys.stderr)
        return 1
    except (OSError, ValueError, sqlite3.Error) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    return 0
