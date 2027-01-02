"""Internal operational entrypoint for production batch jobs."""

from __future__ import annotations

import argparse
import sys
from collections.abc import Callable, Sequence
from importlib import import_module

from baibai_engine.storage.paths import StoreLayoutError, reject_noncanonical_store_paths

Command = Callable[[list[str] | None], int]

# Resolve after selection; listing/help never opens unrelated stores or providers.
_COMMANDS = {
    "publish-opportunities": "baibai_jobs.publication.opportunities",
    "publish-strategy": "baibai_jobs.publication.strategy",
    "publish-funds": "baibai_jobs.publication.funds",
    "world-view": "baibai_jobs.publication.world",
    "snapshots": "baibai_jobs.publication.snapshot_cli",
    "mirror-native-inputs": "baibai_jobs.maintenance.native_input_mirror",
    "model-integration": "baibai_jobs.integration.models",
    "external-assessment": "baibai_jobs.acquisition.external_assessments.cli",
    "rakuten-universe-check": "baibai_jobs.acquisition.rakuten_universe_check",
    "tradingview-source": "baibai_jobs.acquisition.tradingview.cli",
    "edinet-list-native": "baibai_jobs.maintenance.edinet_list_native",
    "edinet-archives-native": "baibai_jobs.maintenance.edinet_archive_native",
    "rebuild-edinet-metrics": "baibai_jobs.integration.edinet_metric_rebuild",
    "jquants-financial-native": "baibai_jobs.acquisition.jquants_financial_native",
    "rebuild-calendar-native": "baibai_jobs.integration.calendar_native",
    "jquants-calendar-native": "baibai_jobs.acquisition.jquants_calendar_native",
    "jquants-master-native": "baibai_jobs.acquisition.jquants_master_native",
    "jquants-price-native": "baibai_jobs.acquisition.jquants_price_native",
    "jquants-observe-close": "baibai_jobs.acquisition.jquants_observe_close",
    "jquants-margin-alerts-native": "baibai_jobs.acquisition.jquants_margin_alerts_native",
    "jquants-short-sale-reports-native": (
        "baibai_jobs.acquisition.jquants_short_sale_reports_native"
    ),
    "rebuild-margin-alerts-native": "baibai_jobs.integration.margin_alerts_native",
    "rebuild-short-sale-reports-native": "baibai_jobs.integration.short_sale_reports_native",
    "jquants-margin-interest-native": "baibai_jobs.acquisition.jquants_margin_interest_native",
    "rebuild-margin-interest-native": "baibai_jobs.integration.margin_interest_native",
    "rebuild-price-native": "baibai_jobs.integration.price_native",
    "rebuild-financial-native": "baibai_jobs.integration.financial_native",
    "financial-pdf-source": "baibai_jobs.acquisition.financial_pdfs",
    "us-history-boundary": "baibai_jobs.acquisition.us_history_boundaries",
    "market-evidence": "baibai_jobs.acquisition.market_context",
    "article-evidence": "baibai_jobs.acquisition.article_evidence",
    "acquire-economic": "baibai_jobs.acquisition.economic_cli",
    "maintain-market": "baibai_jobs.maintenance.market.cli",
    "validate-market-context-stores": "baibai_jobs.observability.source_stores",
}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="baibai-jobs")
    parser.add_argument("command", choices=tuple(_COMMANDS))
    parser.add_argument("arguments", nargs=argparse.REMAINDER)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    catalog_read = args.command == "acquire-economic" and args.arguments[:1] in (
        ["list"],
        ["groups"],
    )
    if not catalog_read and not {"-h", "--help"}.intersection(args.arguments):
        try:
            reject_noncanonical_store_paths()
        except StoreLayoutError as error:
            print(f"error: {error}", file=sys.stderr)
            return 2
    command: Command = import_module(_COMMANDS[args.command]).main
    return command(args.arguments)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
