"""A late Common can retain the current publication only on equivalent fixed inputs."""

from __future__ import annotations

import sys
from collections.abc import Mapping
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

from baibai_engine.machine_analysis.generation.contracts import GenerationMetadata, InputSnapshot
from baibai_engine.machine_analysis.generation.economic_inputs import (
    EconomicModelInput,
    same_economic_selection,
)
from baibai_engine.machine_analysis.generation.edinet_inputs import same_edinet_membership
from baibai_engine.machine_analysis.generation.inputs import (
    PinnedGenerationMaster,
    us_industry_input,
)
from baibai_engine.machine_analysis.generation.query import read_model_inputs
from baibai_engine.machine_analysis.models.market_context.us_industry import (
    USIndustryMarketObservation,
)
from baibai_engine.machine_analysis.observations.prices.sessions import latest_eligible_close_date
from baibai_engine.primitives.json import normalize_json_object
from baibai_engine.primitives.time import JST
from baibai_engine.storage.objects.r2 import LakePublishError, ObjectStore, R2Error
from baibai_engine.storage.snapshots.models import DatasetManifest, PartitionManifest
from baibai_engine.storage.sqlite.source_cache.read import connect_read_only
from baibai_jobs.publication.snapshot_publication import PreparedMarketLake


def _dataset_equal(previous: DatasetManifest, current: DatasetManifest) -> bool:
    # A new execution seal/build clock is not new market data. The caller has
    # already established producer recipe equivalence; full Git commit records
    # remain provenance. Retain coverage, contracts, object bytes and native lineage.
    # SQLite-only lineage names a disposable capture of these same verified rows.
    fields = {"build_id", "created_at", "partitions", "producer_git_commit"}
    if previous.model_dump(exclude=fields) != current.model_dump(exclude=fields):
        return False
    if len(previous.partitions) != len(current.partitions):
        return False

    def lineage(partition: PartitionManifest) -> tuple[object, ...]:
        return tuple(
            (source.kind, source.schema_version) if source.kind == "sqlite_snapshot" else source
            for source in partition.sources
        )

    return all(
        old.values == new.values and old.objects == new.objects and lineage(old) == lineage(new)
        for old, new in zip(previous.partitions, current.partitions, strict=True)
    )


def _same_market(
    previous: Mapping[str, DatasetManifest] | None, prepared: PreparedMarketLake
) -> bool:
    current = prepared.export.datasets
    return (
        previous is not None
        and previous.keys() == current.keys()
        and all(_dataset_equal(old, current[name].manifest) for name, old in previous.items())
    )


def _newly_visible_market_receipts(path: Path, *, after: datetime, through: datetime) -> bool:
    # The two equal Lake contents may still have different admissible receipt
    # populations if a saved receipt lies between the earlier and later cutoff.
    # Only these model readers use a receipt clock on the SQLite projections;
    # native EDINET/financial/price owners already bind their visible scopes.
    bounds = tuple(
        item.astimezone(UTC).isoformat(timespec="microseconds") for item in (after, through)
    )
    with closing(connect_read_only(path)) as connection:
        connection.execute("BEGIN")
        return any(
            connection.execute(
                f"SELECT 1 FROM {table} WHERE {clock}>? AND {clock}<=? LIMIT 1",  # nosec B608
                bounds,
            ).fetchone()
            is not None
            for table, clock in (
                ("jpx_source_responses", "received_at_utc"),
                ("equity_web_source_responses", "received_at_utc"),
                ("external_assessment_model_valuation_observations", "fetched_at_utc"),
                ("external_assessment_quants_score_observations", "fetched_at_utc"),
            )
        )


def _fixed_membership(name: str, value: InputSnapshot | None) -> object:
    if value is not None and name in {"calendar", "margin_alerts", "short_sale_reports"}:
        descriptor = value.descriptor or {}
        summary = descriptor.get("summary")
        if value.kind == "native_l1" and isinstance(summary, dict):
            # The full-day owners retain an immutable selection digest, head,
            # as-of and projection revision; only the re-verification clock varies.
            return {
                **descriptor,
                "summary": {k: v for k, v in summary.items() if k != "evaluated_at"},
            }
    return value


def _regenerate(reason: str) -> bool:
    print(f"late common: regenerate reason={reason}", file=sys.stderr, flush=True)
    return False


def can_retain_current(
    *,
    store: ObjectStore,
    previous: GenerationMetadata,
    prepared: PreparedMarketLake,
    runs: Path,
    evaluation_time: datetime,
    financial: InputSnapshot,
    economic: EconomicModelInput,
    master: PinnedGenerationMaster | None,
    industry: USIndustryMarketObservation | None,
    producer_recipe_sha256: str,
) -> bool:
    """Use the prior current pair, not equal row counts, as the comparison baseline."""
    if (
        previous.producer_recipe_sha256 is None
        or previous.producer_recipe_sha256 != producer_recipe_sha256
    ):
        return _regenerate("producer_recipe")
    old = previous.inputs
    if (
        previous.as_of != economic.as_of
        or evaluation_time < previous.evaluation_time
        or previous.evaluation_time.astimezone(JST).date() != evaluation_time.astimezone(JST).date()
        or latest_eligible_close_date(previous.evaluation_time)
        != latest_eligible_close_date(evaluation_time)
        or not _same_market(prepared.previous_datasets, prepared)
    ):
        return _regenerate("date_or_market")

    fixed = {
        "financial": financial,
        **{
            name: identity
            for name, identity in (
                ("price", prepared.price_identity),
                ("calendar", prepared.calendar_identity),
                ("margin_alerts", prepared.margin_alerts_identity),
                ("short_sale_reports", prepared.short_sale_reports_identity),
                ("master", master.input_identity() if master is not None else None),
                ("us_industry", us_industry_input(industry.to_dict()) if industry else None),
            )
            if identity is not None
        },
    }
    previous_fixed = {
        key: value
        for key, value in old.items()
        if key not in {"market", "market_snapshot", "economic", "edinet"}
    }
    changed = sorted(
        key
        for key in fixed.keys() | previous_fixed.keys()
        if _fixed_membership(key, fixed.get(key)) != _fixed_membership(key, previous_fixed.get(key))
    )
    if changed:
        return _regenerate("fixed_input_changed:" + ",".join(changed))
    if (
        "economic" not in old
        or "edinet" not in old
        or prepared.edinet_input is None
        or _newly_visible_market_receipts(
            prepared.source_snapshot.path,
            after=previous.evaluation_time,
            through=evaluation_time,
        )
    ):
        return _regenerate("cutoff_or_missing")

    try:
        if not same_edinet_membership(store, old["edinet"], prepared.edinet_input):
            return _regenerate("edinet_membership")
        if not same_economic_selection(store, old["economic"], economic.identity):
            return _regenerate("economic_membership")
    except R2Error:
        raise
    except (ValueError, LakePublishError):
        # Missing old evidence cannot establish equivalence; the normal current
        # preparation above remains valid, so generate instead of claiming no change.
        return _regenerate("prior_fixed_evidence")

    if previous.subject_plan is None:
        return _regenerate("prior_model_plan")
    # A prior explicit growth window is not equivalent to this daily run's full
    # window. Generation applies one requested_start to every stock.
    stock = next(
        (subject for subject, plan in previous.subject_plan.items() if plan.scope == "stock"), None
    )
    prior = read_model_inputs(
        previous.generation_id, path=runs, subjects=("market", stock) if stock else ("market",)
    )
    if prior is None:
        return _regenerate("missing_shared_model")
    if stock is not None and not any(
        model.model_id == "company_growth"
        and "requested_start" in model.payload
        and model.payload["requested_start"] is None
        for model in prior.models
        if model.subject == stock
    ):
        return _regenerate("prior_growth_window")
    shared = next(
        (
            model.payload
            for model in prior.models
            if model.model_id == "market_context" and model.subject == "market"
        ),
        None,
    )
    context = normalize_json_object(economic.context)
    # known_at is the TradingView interpretation clock, already bounded by
    # the identical receipt membership above. Keep real values/receipt clocks.
    if shared is None or not context.keys() <= shared.keys():
        return _regenerate("missing_shared_model")
    old_context = {key: shared.get(key) for key in context}
    for value in (old_context, context):
        if isinstance(market := value.get("tradingview_market"), dict):
            value["tradingview_market"] = {k: v for k, v in market.items() if k != "known_at"}
    return old_context == context or _regenerate("economic_context")
