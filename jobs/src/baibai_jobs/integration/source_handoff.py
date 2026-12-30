"""Private original-receipt handoffs; publishers replay onto freshly hydrated stores."""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Mapping
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from baibai_engine.machine_analysis.observations.jquants_decode import JQuantsProviderError
from baibai_engine.primitives.time import JST
from baibai_engine.storage.json import write_json_atomic
from baibai_engine.storage.objects.r2 import (
    Boto3R2Store,
    LakePublishError,
)
from baibai_engine.storage.paths import MARKET_DB_PATH
from baibai_jobs.acquisition.economic_staging import (
    NATIVE_JQUANTS_MARKET_SOURCES,
    load_handoff,
    save_handoff,
)
from baibai_jobs.integration.jpx_handoff import export_handoff as export_jpx_handoff
from baibai_jobs.integration.jpx_handoff import import_handoff as import_jpx_handoff
from baibai_jobs.integration.market_l1_cycle import L1PriceStage, run_market_l1_cycle
from baibai_jobs.integration.replay_result import ReplayResult

FINANCIAL_HISTORY_DAYS = 2200
# Re-read recent filings because a provider can publish a past disclosure late.
FINANCIAL_REVISION_OVERLAP_DAYS = 7

SOURCES = (
    "tradingview",
    "alpaca-us-assets",
    "alpaca-us-daily",
    "alpaca-us-technical",
    *NATIVE_JQUANTS_MARKET_SOURCES,
    "jquants-price",
    "jpx-earnings",
    "jpx-regulations",
    "edinet-list",
    "edinet-metrics",
    "edinet-facts",
    "jpx-financial-pdfs",
    "jpx-capital-actions",
)
_EDINET_SOURCES = {"edinet-list", "edinet-metrics", "edinet-facts"}
_JPX_COLLECTION = {
    "jpx-earnings": "earnings_calendar",
    "jpx-regulations": "regulations",
    "jpx-financial-pdfs": "financial_statements",
    "jpx-capital-actions": "capital_actions",
}


def _workflow_output(*lines: str) -> None:
    if output := os.environ.get("GITHUB_OUTPUT"):
        with Path(output).open("a", encoding="utf-8") as stream:
            print(*lines, sep="\n", file=stream)


def _export(
    source: str,
    asof: date,
    since: datetime,
    database: Path,
    directory: Path,
) -> bool:
    if source not in _JPX_COLLECTION:
        raise ValueError("unsupported market handoff source")
    directory.mkdir(parents=True, exist_ok=True)
    bundles = export_jpx_handoff(
        database, directory / "receipts.sqlite", since=since, collection=_JPX_COLLECTION[source]
    )
    report: dict[str, object] = {
        "source": source,
        "asof": asof.isoformat(),
        "started_at": since.isoformat(),
        "bundle_ids": bundles,
    }
    if bundles:
        report["acquisition"] = {"status": "received"}
    write_json_atomic(directory / "result.json", report)
    return bool(bundles)


def _jpx_bundle_ids(report: object) -> tuple[str, ...]:
    values = report.get("bundle_ids") if isinstance(report, dict) else None
    if not isinstance(values, list) or any(not isinstance(value, str) for value in values):
        raise ValueError("invalid JPX handoff bundle_ids")
    return tuple(values)


def _replay(source: str, database: Path, directory: Path) -> ReplayResult:
    if source not in _JPX_COLLECTION:
        raise ValueError("unsupported market handoff source")
    report = json.loads((directory / "result.json").read_text(encoding="utf-8"))
    if not isinstance(report, dict) or report.get("source") != source:
        raise ValueError("handoff source differs from the publication plan")
    return import_jpx_handoff(
        directory / "receipts.sqlite",
        database,
        _jpx_bundle_ids(report),
        collection=_JPX_COLLECTION[source],
    )


def _prior_jpx_regulation_receipts(asof: date, started: datetime, directory: Path) -> Path | None:
    """Reuse one exact same-owner original packet, never the market projection."""
    import hashlib

    from baibai_engine.storage.objects.json import read_write_once_private
    from baibai_jobs.acquisition.economic_staging import stage_prefix
    from baibai_jobs.acquisition.receipts import available_handoffs

    with closing(
        Boto3R2Store(bucket=os.environ.get("R2_STORES_BUCKET") or "baibai-stores")
    ) as store:
        entries = available_handoffs(
            store, source="jpx-regulations", market=True, include_integrated=True
        )
        for entry in reversed(entries):
            if (
                entry.get("invalid")
                or entry.get("late_before_integrated")
                or date.fromisoformat(str(entry["asof"])) > asof
                or datetime.fromisoformat(str(entry["started_at"])) >= started
            ):
                continue
            stage = str(entry["stage_id"])
            digest = str(entry["manifest_sha256"])
            fixed = read_write_once_private(
                store, stage_prefix(stage, market=True) + "/handoff.json"
            )
            if fixed is None or hashlib.sha256(fixed.payload).hexdigest() != digest:
                raise LakePublishError("JPX regulation prior handoff identity differs")
            report = json.loads(fixed.payload)["result"]
            if report.get("supervision_list_status") != "received":
                if report.get("acquisition", {}).get("status") == "received":
                    # Older successful packet predates the reason contract.
                    return None
                continue
            target = directory / "prior-regulation-receipts"
            load_handoff(
                store,
                stage,
                target,
                market=True,
                expected_market_source="jpx-regulations",
                expected_manifest_sha256=digest,
            )
            return target / "receipts.sqlite"
    return None


def _acquire_edinet_lists(asof: date, directory: Path) -> bool:
    from baibai_engine.data_collection.providers.edinet.http import EDINETHTTP
    from baibai_engine.data_collection.providers.edinet.list_native import EdinetListL1
    from baibai_jobs.acquisition.edinet_list_native import acquire_lists

    with (
        closing(
            Boto3R2Store(bucket=os.environ.get("R2_STORES_BUCKET") or "baibai-stores")
        ) as store,
        closing(EDINETHTTP(os.environ.get("EDINET_API_KEY", ""))) as client,
    ):
        owner = EdinetListL1(store, directory)
        started = datetime.now(UTC)
        try:
            report = acquire_lists(owner, client, start=asof - timedelta(days=540), end=asof)
            owner.require_clean_work()
        except Exception:
            from baibai_jobs.integration.edinet_list_native import export_pending_handoff

            if export_pending_handoff(owner, asof=asof, started_at=started):
                _workflow_output("stage_ready=true")
            raise
    print(json.dumps(report, sort_keys=True))
    return not bool(report["failed"])


def _acquire_edinet_archives(source: str, asof: date, directory: Path) -> bool:
    from baibai_engine.data_collection.providers.edinet.archive_native import EdinetArchiveL1
    from baibai_engine.data_collection.providers.edinet.http import EDINETHTTP
    from baibai_engine.data_collection.providers.edinet.list_native import EdinetListL1
    from baibai_jobs.acquisition.edinet_archive_native import acquire_archives
    from baibai_jobs.integration.edinet_archive_native import export_pending_handoff

    if source not in {"edinet-metrics", "edinet-facts"}:
        raise ValueError("unsupported native EDINET archive group")
    with (
        closing(
            Boto3R2Store(bucket=os.environ.get("R2_STORES_BUCKET") or "baibai-stores")
        ) as store,
        closing(EDINETHTTP(os.environ.get("EDINET_API_KEY", ""))) as client,
    ):
        owner = EdinetArchiveL1(store, directory)
        lists = EdinetListL1(store, directory / "lists").freeze()
        started = datetime.now(UTC)
        try:
            report = acquire_archives(
                owner,
                client,
                lists,
                group="edinet-metrics" if source == "edinet-metrics" else "edinet-facts",
                asof=asof,
            )
            owner.require_clean_work()
        except Exception:
            if export_pending_handoff(owner, source=source, asof=asof, started_at=started):
                _workflow_output("stage_ready=true")
            raise
    print(json.dumps(report, sort_keys=True))
    return report["status"] != "failed"


def _acquire_missing_price_l1(asof: date, directory: Path, *, evaluated_at: datetime) -> bool:
    """Repair one unconfirmed post-close day, not the usual market acquisition."""
    from baibai_engine.data_collection.providers.jquants.full_day_native import (
        require_visible_full_day_scopes,
    )
    from baibai_engine.data_collection.providers.jquants.http import JQuantsHTTP
    from baibai_engine.data_collection.providers.jquants.price_native import (
        PriceL1,
        read_price_requests,
    )
    from baibai_engine.machine_analysis.observations.prices.from_l1 import rebuild_price_days
    from baibai_jobs.acquisition.jquants_full_day_native import log_target_receipt
    from baibai_jobs.acquisition.jquants_price_native import acquire_price_native
    from baibai_jobs.integration.price_native import price_day_unresolved

    with closing(
        Boto3R2Store(
            bucket=os.environ.get("R2_STORES_BUCKET") or "baibai-stores", verify_put_with_head=False
        )
    ) as store:
        owner = PriceL1(store, directory)
        # The shared provider queue may have completed this day while the job
        # waited. Verify only its retained original using the normal projection.
        head = owner.fixed().value()
        scope = head["scopes"].get(asof.isoformat(), {})
        require_visible_full_day_scopes((scope,), evaluated_at)
        if scope.get("adopted") and not (scope.get("failure") or scope.get("held")):
            (receipt,) = read_price_requests(
                store, scopes={asof.isoformat(): scope}, receipts=head["receipts"], days=(asof,)
            )
            request = receipt.request
            if (
                receipt.request_id != scope["adopted"]
                or receipt.first_query != {"date": asof.isoformat()}
                or (
                    request is not None
                    and (
                        request.source != "daily_bars"
                        or set(request.params) != {"date"}
                        or date.fromisoformat(request.params["date"]) != asof
                    )
                )
            ):
                raise LakePublishError("fixed price receipt differs from requested day")
            day = rebuild_price_days((receipt,), days=(asof,))[asof]
            if (
                day.request_id == scope["adopted"]
                and day.rows
                and not price_day_unresolved(day, scope)
            ):
                log_target_receipt("daily_bars", asof, "already_retained")
                return True
        with closing(JQuantsHTTP(os.environ.get("JQUANTS_API_KEY", ""))) as client:
            result = acquire_price_native(
                owner,
                start=asof,
                end=asof,
                revision_overlap_days=0,
                client=client,
                current_target_first=True,
            )
    return not bool(result["failed"] or result["held"] or result["halted"])


def _acquire_financial_l1(asof: date, directory: Path) -> bool:
    """Acquire independent native originals, without a lake or copied L2 input."""
    from baibai_engine.data_collection.providers.jquants.financial_native import FinancialL1
    from baibai_engine.data_collection.providers.jquants.http import JQuantsHTTP
    from baibai_jobs.acquisition.jquants_financial_native import acquire_financial_native

    with (
        closing(
            Boto3R2Store(
                bucket=os.environ.get("R2_STORES_BUCKET") or "baibai-stores",
                verify_put_with_head=False,
            )
        ) as store,
        closing(JQuantsHTTP(os.environ.get("JQUANTS_API_KEY", ""))) as client,
    ):
        result = acquire_financial_native(
            FinancialL1(store, directory),
            start=asof - timedelta(days=FINANCIAL_HISTORY_DAYS),
            end=asof,
            revision_overlap_days=FINANCIAL_REVISION_OVERLAP_DAYS,
            client=client,
            current_target_first=True,
        )
    print(
        json.dumps(
            {"source": "jquants-financial", "asof": asof.isoformat(), "outcomes": result},
            sort_keys=True,
        ),
        flush=True,
    )
    return not bool(result["failed"] or result["held"])


@dataclass(frozen=True, slots=True)
class _JPCurrentL1:
    master: dict[str, object]
    listing: dict[str, object]
    provider_halted: bool


def _acquire_market_l1(asof: date, directory: Path) -> bool:
    """Acquire each market source using retained originals, not L2 copies."""
    from baibai_engine.data_collection.providers.jquants.http import JQuantsHTTP

    bucket = os.environ.get("R2_STORES_BUCKET") or "baibai-stores"
    from baibai_engine.data_collection.providers.jquants.calendar_native import CalendarL1
    from baibai_jobs.acquisition.jquants_calendar_native import acquire_calendar_native

    with (
        closing(Boto3R2Store(bucket=bucket, verify_put_with_head=False)) as calendar_store,
        closing(JQuantsHTTP(os.environ.get("JQUANTS_API_KEY", ""))) as calendar_client,
    ):
        owner = CalendarL1(calendar_store, directory / "calendar-native")
        calendar_result, calendar_fixed = acquire_calendar_native(
            owner, window=asof, client=calendar_client
        )
    calendar_ok = not bool(
        calendar_result["failed"] or calendar_result["held"] or calendar_result["incomplete"]
    )
    calendar_halted = bool(calendar_result.get("halted"))
    write_json_atomic(directory / "calendar-native-result.json", calendar_result)

    def acquire_prices() -> L1PriceStage[dict[str, object]]:
        from baibai_jobs.acquisition.jquants_full_day_native import log_target_receipt

        if calendar_halted:
            log_target_receipt("daily_bars", asof, "unattempted")
            return L1PriceStage({"halted": 1, "status": "provider_halted"}, "retry", "provider")
        from baibai_engine.data_collection.providers.jquants.market_rules import (
            MARKET_REVISION_OVERLAP_DAYS,
        )
        from baibai_engine.data_collection.providers.jquants.price_native import PriceL1
        from baibai_jobs.acquisition.jquants_price_native import acquire_price_native

        # Commit price originals before independent sources and L2 work.
        try:
            with (
                closing(Boto3R2Store(bucket=bucket, verify_put_with_head=False)) as price_store,
                closing(JQuantsHTTP(os.environ.get("JQUANTS_API_KEY", ""))) as price_client,
            ):
                price_owner = PriceL1(price_store, directory / "price-native")
                result = acquire_price_native(
                    price_owner,
                    start=asof - timedelta(days=FINANCIAL_HISTORY_DAYS),
                    end=asof,
                    revision_overlap_days=MARKET_REVISION_OVERLAP_DAYS,
                    client=price_client,
                    current_target_first=True,
                )
            native_result: dict[str, object] = dict(result)
            stage = L1PriceStage(
                native_result,
                "retry" if result["failed"] or result["held"] else "ready",
                "provider" if result.get("halted") else None,
            )
        except LakePublishError:
            raise
        except Exception as error:
            stage = L1PriceStage({"error": type(error).__name__}, "retry")
        directory.mkdir(parents=True, exist_ok=True)
        write_json_atomic(directory / "price-native-result.json", stage.handoff)
        return stage

    from baibai_engine.data_collection.providers.jquants.master_native import MasterL1
    from baibai_engine.data_collection.providers.jquants.native_index import calendar_sessions
    from baibai_jobs.acquisition.jquants_master_native import acquire_master_native
    from baibai_jobs.integration.jp_listing_refresh import (
        is_latest_open_jp_listing_session,
        refresh_current_jp_listings,
        verified_jp_listing_session,
    )

    def refresh_current() -> _JPCurrentL1:
        listing_result: dict[str, object] = {"status": "not_current_session"}
        # A delayed schedule can refresh today's roster without changing the
        # frozen price date. Manual historical runs never refresh the roster.
        now = datetime.now(UTC)
        today = now.astimezone(JST).date()
        scheduled = os.environ.get("GITHUB_EVENT_NAME") == "schedule"
        if asof < today and not scheduled:
            return _JPCurrentL1({"status": "not_current_session"}, listing_result, False)
        halted = False
        try:
            with closing(Boto3R2Store(bucket=bucket, verify_put_with_head=False)) as master_store:
                roster_session = asof
                if asof < today:
                    today_is_open = verified_jp_listing_session(
                        master_store, today, now, calendar_fixed
                    )
                    if today_is_open is True:
                        roster_session = today
                    elif today_is_open is None or not is_latest_open_jp_listing_session(
                        master_store, asof, now, calendar_fixed
                    ):
                        return _JPCurrentL1(
                            {"status": "not_current_session"}, listing_result, False
                        )
                if scheduled and asof == today:
                    sessions, unknown = calendar_sessions(
                        calendar_fixed.index(), start=asof, end=asof
                    )
                    if (
                        sessions[asof] is False
                        and not unknown
                        and verified_jp_listing_session(master_store, asof, now, calendar_fixed)
                        is False
                    ):
                        # A confirmed cash-market closure has no current universe to refresh.
                        return _JPCurrentL1(
                            {"status": "not_required_non_business_day"},
                            {"status": "closed"},
                            False,
                        )
                master_owner = MasterL1(master_store, directory / "master-native")
                with closing(JQuantsHTTP(os.environ.get("JQUANTS_API_KEY", ""))) as master_client:
                    acquired_master = acquire_master_native(
                        master_owner,
                        start=roster_session,
                        end=roster_session,
                        client=master_client,
                    )
                master_result: dict[str, object] = dict(acquired_master.report)
                halted = bool(master_result.get("halted", 0))
                master_ok = not bool(
                    master_result["failed"] or master_result["held"] or master_result["incomplete"]
                )
                evaluated_at = datetime.now(UTC)
                evaluated_day = evaluated_at.astimezone(JST).date()
                if halted:
                    listing_result = {"status": "provider_halted"}
                elif roster_session == evaluated_day or (
                    scheduled
                    and (
                        evaluated_day == today
                        or is_latest_open_jp_listing_session(
                            master_store, roster_session, evaluated_at, calendar_fixed
                        )
                    )
                ):
                    try:
                        status = refresh_current_jp_listings(
                            master_store,
                            session=roster_session,
                            evaluated_at=evaluated_at,
                            calendar=calendar_fixed,
                            master=acquired_master.exact_receipt if master_ok else None,
                        )
                        listing_result = {"status": status}
                        if status in {"updated", "unchanged"}:
                            listing_result["session"] = roster_session.isoformat()
                    except (ValueError, JQuantsProviderError) as error:
                        listing_result = {"status": "unavailable", "error": type(error).__name__}
        except LakePublishError:
            raise
        except Exception as error:
            master_result = {"error": type(error).__name__}
            listing_result = {"status": "unavailable", "error": type(error).__name__}
        return _JPCurrentL1(master_result, listing_result, halted)

    # JP's native day and request status survive a master refresh without a separate pin.
    price, current = run_market_l1_cycle(
        acquire_prices=acquire_prices, refresh_current=refresh_current
    )
    if current is None:
        current = _JPCurrentL1(
            {"halted": 1, "status": "provider_halted"},
            {"status": "provider_halted"},
            True,
        )
    master_result, listing_result = current.master, current.listing
    provider_halted = current.provider_halted
    directory.mkdir(parents=True, exist_ok=True)
    write_json_atomic(directory / "master-native-result.json", master_result)
    from baibai_engine.data_collection.providers.jquants.margin_alerts_native import (
        MarginAlertsL1,
    )
    from baibai_jobs.acquisition.jquants_margin_alerts_native import (
        acquire_margin_alerts_native,
    )

    if provider_halted:
        alerts_result = {"halted": 1, "status": "provider_halted"}
        alerts_ok = False
    else:
        # Independent source commits survive later acquisition or L2 failures.
        with (
            closing(Boto3R2Store(bucket=bucket, verify_put_with_head=False)) as alerts_store,
            closing(JQuantsHTTP(os.environ.get("JQUANTS_API_KEY", ""))) as alerts_client,
        ):
            acquired_alerts = acquire_margin_alerts_native(
                MarginAlertsL1(alerts_store, directory / "margin-alerts-native"),
                asof=asof,
                client=alerts_client,
            )
        alerts_result = dict(acquired_alerts)
        provider_halted = bool(acquired_alerts.get("halted"))
        alerts_ok = not bool(acquired_alerts["failed"] or acquired_alerts["held"])
    write_json_atomic(directory / "margin-alerts-native-result.json", alerts_result)
    from baibai_engine.data_collection.providers.jquants.short_sale_reports_native import (
        ShortSaleReportsL1,
    )
    from baibai_jobs.acquisition.jquants_short_sale_reports_native import (
        acquire_short_sale_reports_native,
    )

    if provider_halted:
        shorts_result = {"halted": 1, "status": "provider_halted"}
        shorts_ok = False
    else:
        # Independent source commits survive later acquisition or L2 failures.
        with (
            closing(Boto3R2Store(bucket=bucket, verify_put_with_head=False)) as shorts_store,
            closing(JQuantsHTTP(os.environ.get("JQUANTS_API_KEY", ""))) as shorts_client,
        ):
            acquired_shorts = acquire_short_sale_reports_native(
                ShortSaleReportsL1(shorts_store, directory / "short-sale-reports-native"),
                asof=asof,
                client=shorts_client,
            )
        shorts_result = dict(acquired_shorts)
        provider_halted = bool(acquired_shorts.get("halted"))
        shorts_ok = not bool(acquired_shorts["failed"] or acquired_shorts["held"])
    write_json_atomic(directory / "short-sale-reports-native-result.json", shorts_result)
    from baibai_engine.data_collection.providers.jquants.margin_interest_native import (
        MarginInterestL1,
    )
    from baibai_jobs.acquisition.jquants_margin_interest_native import (
        acquire_margin_interest_native,
    )

    if provider_halted:
        interest_result = {"halted": 1, "status": "provider_halted"}
        interest_ok = False
    else:
        with (
            closing(Boto3R2Store(bucket=bucket, verify_put_with_head=False)) as interest_store,
            closing(JQuantsHTTP(os.environ.get("JQUANTS_API_KEY", ""))) as interest_client,
        ):
            acquired_interest = acquire_margin_interest_native(
                MarginInterestL1(interest_store, directory / "margin-interest-native"),
                calendar_fixed,
                asof=asof,
                client=interest_client,
            )
        interest_result = dict(acquired_interest)
        # Balance coverage is for separate research, not the current models. Keep
        # request failures visible: the report does not distinguish a refusal.
        interest_ok = not bool(
            acquired_interest["failed"]
            or acquired_interest["held"]
            or acquired_interest.get("halted")
        )
        if interest_ok and (
            acquired_interest["incomplete"]
            or acquired_interest["remaining"]["unknown_calendar_days"]
            or acquired_interest["remaining"]["unknown_incomplete_requests"]
        ):
            print(
                "warning: optional J-Quants margin balance coverage is incomplete", file=sys.stderr
            )
    write_json_atomic(directory / "margin-interest-native-result.json", interest_result)
    independent: dict[str, Mapping[str, object]] = {
        "daily_bars": price.handoff,
        "master": master_result,
        "market_calendar": calendar_result,
        "margin_alerts": alerts_result,
        "short_sale_reports": shorts_result,
        "margin_interest": interest_result,
    }
    write_json_atomic(
        directory / "result.json",
        {
            "source": "jquants-market",
            "asof": asof.isoformat(),
            "native_l1": True,
            "acquisition": {"status": "native_l1"},
            "listing_master_current": listing_result,
            "independent_l1": independent,
        },
    )
    # This is the completed acquisition report, even if a source is partial.
    # Do not expose source identities, raw data or missing-date/receipt lists.
    outcome_fields = {
        "changed",
        "equal",
        "failed",
        "held",
        "retried",
        "halted",
        "incomplete",
        "status",
        "error",
    }
    outcomes = {
        source: {name: value for name, value in report.items() if name in outcome_fields}
        for source, report in independent.items()
    }
    if isinstance(remaining := interest_result.get("remaining"), dict):
        outcomes["margin_interest"].update(
            unknown_calendar_days=len(remaining["unknown_calendar_days"]),
            unknown_incomplete_requests=len(remaining["unknown_incomplete_requests"]),
        )
    print(
        json.dumps(
            {
                "source": "jquants-market",
                "asof": asof.isoformat(),
                "listing_master_current": listing_result,
                "independent_l1": outcomes,
            },
            sort_keys=True,
        ),
        flush=True,
    )
    # A failed roster update changes today's selectable targets, not verified prices.
    # A provider stop still prevents all later requests and remains in each diagnostic.
    return (
        price.succeeded
        and calendar_ok
        and (current.provider_halted or (alerts_ok and shorts_ok and interest_ok))
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "command",
        choices=("acquire", "export", "stage", "download", "replay-copy"),
    )
    parser.add_argument("--source", choices=SOURCES, required=True)
    parser.add_argument("--directory", type=Path, required=True)
    parser.add_argument("--database", type=Path)
    parser.add_argument("--since", type=datetime.fromisoformat)
    parser.add_argument("--asof", type=date.fromisoformat)
    parser.add_argument("--stage-id")
    parser.add_argument("--current-listing-master", type=Path)
    parser.add_argument(
        "--technical-sample",
        metavar="MIC=UUID",
        action="append",
        help="private one-asset Alpaca split trial only",
    )
    parser.add_argument(
        "--closed-session-pin",
        action="store_true",
        help="private Alpaca technical acquire for an explicit NY session's pre-close roster",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    directory = args.directory
    try:
        if args.technical_sample is not None and (args.command, args.source) != (
            "acquire",
            "alpaca-us-technical",
        ):
            raise ValueError("--technical-sample requires alpaca-us-technical acquire")
        if args.closed_session_pin and (
            (args.command, args.source) != ("acquire", "alpaca-us-technical")
            or args.asof is None
            or args.technical_sample is not None
        ):
            raise ValueError(
                "--closed-session-pin requires technical acquire --asof without a trial"
            )
        if args.source == "alpaca-us-assets":
            if args.command != "acquire":
                raise ValueError("Alpaca Assets is a private local acquire-only handoff")
            from baibai_jobs.integration.us_assets_handoff import acquire_us_assets_from_env

            assets_report = acquire_us_assets_from_env(
                previous=args.current_listing_master,
                directory=directory,
                expected_ny_date=args.asof,
            )
            print(json.dumps(assets_report, sort_keys=True))
            return 0
        if args.source in {"alpaca-us-daily", "alpaca-us-technical"}:
            if args.command != "acquire" or args.current_listing_master is None:
                raise ValueError(
                    "US price handoff requires acquire and a pinned current listing master"
                )
            if args.source == "alpaca-us-daily":
                from baibai_jobs.integration.us_daily_handoff import acquire_us_daily_from_env

                us_report = acquire_us_daily_from_env(
                    listing_master=args.current_listing_master,
                    directory=directory,
                    expected_session=args.asof,
                )
                expected_status = "complete"
            else:
                from baibai_jobs.integration.us_daily_plan import parse_technical_sample
                from baibai_jobs.integration.us_technical_handoff import (
                    acquire_us_technical_from_env,
                )

                sample = parse_technical_sample(args.technical_sample)
                us_report = acquire_us_technical_from_env(
                    listing_master=args.current_listing_master,
                    directory=directory,
                    expected_session=args.asof,
                    sample=sample,
                    closed_session_pin=args.closed_session_pin,
                )
                expected_status = "complete" if sample is None else "trial_complete"
            print(json.dumps(us_report, sort_keys=True))
            return int(us_report["status"] != expected_status)
        if args.source == "jquants-price":
            from baibai_engine.primitives.jquants_calendar import cash_equity_close_at

            if args.command != "acquire" or args.asof is None:
                print("jquants-price requires acquire with explicit --asof", file=sys.stderr)
                return 1
            evaluated_at = datetime.now(UTC)
            if evaluated_at < cash_equity_close_at(args.asof):
                print("jquants-price requires a day after its scheduled close", file=sys.stderr)
                return 1
            ok = _acquire_missing_price_l1(args.asof, directory, evaluated_at=evaluated_at)
            _workflow_output("stage_ready=false", "native_l1=true")
            return int(not ok)
        if args.source in NATIVE_JQUANTS_MARKET_SOURCES and args.command != "acquire":
            raise ValueError("J-Quants sources publish directly to native L1")
        if args.source == "tradingview" and args.command != "download":
            raise ValueError("individual TradingView is archived; only a fixed download remains")
        database = args.database or MARKET_DB_PATH
        if args.command == "replay-copy":
            replay = _replay(args.source, database, directory)
            print(json.dumps(replay.report, sort_keys=True))
            return int(not replay.complete)
        if args.command in {"stage", "download"}:
            if args.stage_id is None:
                raise ValueError("--stage-id is required")
            if args.command == "stage" and args.source in _JPX_COLLECTION:
                report = json.loads((directory / "result.json").read_text(encoding="utf-8"))
                if not _jpx_bundle_ids(report):
                    raise ValueError("JPX handoff requires an original bundle")
            with closing(
                Boto3R2Store(bucket=os.environ.get("R2_STORES_BUCKET") or "baibai-stores")
            ) as store:
                if args.command == "stage":
                    save_handoff(
                        store,
                        args.stage_id,
                        directory,
                        market=True,
                        expected_market_source=args.source,
                    )
                    _workflow_output(f"handoff={args.stage_id}")
                else:
                    load_handoff(
                        store,
                        args.stage_id,
                        directory,
                        market=True,
                        expected_market_source=args.source,
                    )
        elif args.command in {"acquire", "export"}:
            if args.asof is None or (args.command == "export" and args.since is None):
                raise ValueError("--asof and export --since are required")
            if args.command == "acquire" and args.source in _EDINET_SOURCES:
                ok = (
                    _acquire_edinet_lists(args.asof, directory)
                    if args.source == "edinet-list"
                    else _acquire_edinet_archives(args.source, args.asof, directory)
                )
                _workflow_output("stage_ready=false", "native_l1=true")
                return int(not ok)
            if args.command == "acquire" and args.source in NATIVE_JQUANTS_MARKET_SOURCES:
                acquire = (
                    _acquire_financial_l1
                    if args.source == "jquants-financial"
                    else _acquire_market_l1
                )
                ok = acquire(args.asof, directory)
                _workflow_output("stage_ready=false", "native_l1=true")
                return int(not ok)
            if args.command == "acquire" and args.source in {"jpx-earnings", "jpx-regulations"}:
                from baibai_engine.data_collection.providers.jpx.http import JPXHTTP
                from baibai_jobs.acquisition.jpx_native import acquire as acquire_jpx

                with closing(JPXHTTP()) as client:
                    ok = acquire_jpx(
                        args.source,
                        args.asof,
                        directory,
                        client,
                        prior_loader=lambda asof, started: _prior_jpx_regulation_receipts(
                            asof, started, directory
                        ),
                    )
                _workflow_output("stage_ready=true")
                return int(not ok)
            if args.command == "acquire":
                raise ValueError(
                    "Use the source's explicit original receipt import; no live client here"
                )
            stage_ready = _export(args.source, args.asof, args.since, database, directory)
            _workflow_output(f"stage_ready={str(stage_ready).lower()}")
            return 0
    except Exception as error:
        # Raw provider payload and credentials must not enter cross-job output.
        print(f"source handoff failed: {type(error).__name__}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
