"""同一EDINET文書のIFRS本表に明示された当期・比較期。取得や文書間接続はしない。"""

from __future__ import annotations

import hashlib
import io
import zipfile
from collections.abc import Iterator
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import TYPE_CHECKING

from pydantic import JsonValue, ValidationError

from baibai_engine.machine_analysis.observations.financials.edinet_comparison_models import (
    REVISION,
    ComparativeMetric,
    ComparativeOperands,
    FilingComparisons,
    NativeAmount,
)
from baibai_engine.machine_analysis.observations.financials.edinet_facts.models import (
    filing_identity,
)
from baibai_engine.machine_analysis.observations.financials.edinet_facts.xbrl import (
    MAX_BUNDLE_BYTES,
    XLINK,
    XSI,
    Context,
    Instance,
    SourceFormatError,
    local_name,
    read_instance,
    read_xml_member,
)
from baibai_engine.machine_analysis.observations.financials.financial_periods import (
    prior_year_dates_match,
)

if TYPE_CHECKING:
    from xml.etree.ElementTree import Element  # nosec B405 -- type only

_PL_NAMESPACE = "{http://disclosure.edinet-fsa.go.jp/taxonomy/jpigp/"

_ROLES = {
    ("annual", False): ("rol_StatementOfProfitOrLossIFRS",),
    ("annual", True): (
        "rol_ConsolidatedStatementOfProfitOrLossIFRS",
        # EDINET 520010 includes P/L; 522010 is the separate OCI statement.
        "rol_ConsolidatedStatementOfComprehensiveIncomeSingleStatementIFRS",
    ),
    ("interim", True): (
        "rol_CondensedSemiAnnualConsolidatedStatementOfProfitOrLossIFRS",
        # EDINET 520020 includes P/L; 522020 is the separate OCI statement.
        "rol_CondensedSemiAnnualConsolidatedStatementOfComprehensiveIncomeSingleStatementIFRS",
    ),
}
COMPARISON_PERIOD_BY_DOC_TYPE = {
    "120": "annual",
    "130": "annual",
    "160": "interim",
    "170": "interim",
}
CONFIRMED_NON_IFRS = "comparison_accounting_standard_non_ifrs"
_NON_IFRS_SEED_REVISIONS = (
    "edinet-ifrs-statement-comparisons-v6-annual-single-statement",
    "edinet-ifrs-statement-comparisons-v7-interim-single-statement",
)


def _statement_metrics(
    *, consolidated: bool
) -> Iterator[tuple[ComparativeMetric, tuple[str, ...]]]:
    yield "sales", ("RevenueIFRS", "NetSalesIFRS")
    yield "operating_profit", ("OperatingProfitLossIFRS",)
    if consolidated:
        yield "parent_profit", ("ProfitLossAttributableToOwnersOfParentIFRS",)


def _parse_finite_amount(value: str) -> Decimal | None:
    try:
        amount = Decimal(value)
    except InvalidOperation:
        return None
    return amount if amount.is_finite() else None


def _prior_period_matches(
    prior_start: date, prior_end: date, current_start: date, current_end: date
) -> bool:
    return prior_year_dates_match(
        prior_start,
        prior_end,
        current_start,
        current_end,
        length_tolerance_ratio=0.1,
        end_tolerance_days=7,
    )


def reusable_comparison_seed(value: dict[str, JsonValue]) -> FilingComparisons | None:
    """成功または既知の非IFRSだけ。不完全形式や未確定の失敗を補わない。"""
    revision = value.get("extractor_revision")
    reason = value.get("reason")
    # 非IFRS確定は本表の読み取りより前。旧版のIFRS比較は同じ原本から読み直す。
    unchanged_exclusion = revision in _NON_IFRS_SEED_REVISIONS and reason == CONFIRMED_NON_IFRS
    if reason not in (None, CONFIRMED_NON_IFRS) or (
        revision != REVISION and not unchanged_exclusion
    ):
        return None
    try:
        seed = FilingComparisons.model_validate(value)
    except ValidationError:
        return None
    if seed.model_dump(mode="json") != value or seed.source_sha256 is None:
        return None
    if seed.reason == CONFIRMED_NON_IFRS:
        if (
            seed.accounting_standard is not None
            or seed.statement_basis is not None
            or seed.current_period_start is not None
            or seed.current_period_end is not None
            or seed.pairs
        ):
            return None
        return (
            seed.model_copy(update={"extractor_revision": REVISION})
            if unchanged_exclusion
            else seed
        )
    if (
        seed.accounting_standard != "IFRS"
        or seed.statement_basis is None
        or seed.current_period_start is None
        or seed.current_period_end is None
        or seed.current_period_start > seed.current_period_end
        or seed.current_period_end > seed.source_submit_datetime.date()
        or tuple(pair.metric for pair in seed.pairs)
        != tuple(
            metric
            for metric, _ in _statement_metrics(consolidated=seed.statement_basis == "consolidated")
        )
    ):
        return None
    for pair in seed.pairs:
        complete = (
            pair.current is not None
            and pair.comparative is not None
            and pair.current.amount is not None
            and pair.comparative.amount is not None
        )
        if (pair.reason is None) != complete:
            return None
        for amount in (pair.current, pair.comparative):
            if amount is not None and (
                not amount.locators
                or (amount.amount is not None and _parse_finite_amount(amount.amount) is None)
                or amount.period_start > amount.period_end
                or amount.period_end > seed.source_submit_datetime.date()
            ):
                return None
        if pair.current is not None and (
            pair.current.period_start != seed.current_period_start
            or pair.current.period_end != seed.current_period_end
        ):
            return None
        if pair.comparative is not None and not _prior_period_matches(
            pair.comparative.period_start,
            pair.comparative.period_end,
            seed.current_period_start,
            seed.current_period_end,
        ):
            return None
        if (
            pair.current is not None
            and pair.comparative is not None
            and pair.current.issuer_id != pair.comparative.issuer_id
        ):
            return None
    return seed


def _dei(instance: Instance, name: str) -> str:
    values = {
        (element.text or "").strip()
        for element in instance.root
        if element.tag.startswith("{http://disclosure.edinet-fsa.go.jp/taxonomy/jpdei/")
        and local_name(element.tag) == name
    }
    if len(values) != 1:
        raise SourceFormatError("comparison_dei_unknown")
    return values.pop()


def _presentation(content: bytes, kind: str, *, consolidated: bool) -> tuple[str, str, set[str]]:
    roles = _ROLES.get((kind, consolidated))
    if roles is None:
        raise SourceFormatError("comparison_main_statement_unknown")
    expected = {"http://disclosure.edinet-fsa.go.jp/role/jpigp/" + role for role in roles}
    links: list[tuple[str, str, set[str]]] = []
    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        files = [
            f
            for f in archive.infolist()
            if "/PublicDoc/" in f.filename and f.filename.endswith("_pre.xml")
        ]
        if sum(f.file_size for f in files) > MAX_BUNDLE_BYTES:
            raise SourceFormatError("zip_size_limit")
        for file in files:
            root, _ = read_xml_member(archive, file)
            for link in root:
                role = link.get(f"{{{XLINK}}}role", "")
                if role not in expected:
                    continue
                concepts = {
                    loc.get(f"{{{XLINK}}}href", "").partition("#")[2]
                    for loc in link
                    if local_name(loc.tag) == "loc"
                }
                links.append((file.filename, role, concepts))
    if len(links) != 1:
        raise SourceFormatError("comparison_main_statement_unknown")
    return links[0]


def _context(instance: Instance, name: str, consolidated: bool) -> Context:
    suffix = "" if consolidated else "_NonConsolidatedMember"
    context = instance.contexts.get(name + suffix)
    if context is None or context.period_start is None:
        raise SourceFormatError("comparison_duration_missing")
    dimensions = tuple((local_name(a), local_name(m)) for a, m in context.dimensions)
    expected = (
        () if consolidated else (("ConsolidatedOrNonConsolidatedAxis", "NonConsolidatedMember"),)
    )
    if dimensions != expected:
        raise SourceFormatError("comparison_scope_unsupported")
    return context


def _comparison_facts(
    instance: Instance, context_ids: frozenset[str], concepts: set[str]
) -> dict[str, list[tuple[int, str, Element]]]:
    """Filter the two presentation contexts once, preserving source child indices."""
    by_context: dict[str, list[tuple[int, str, Element]]] = {
        context_id: [] for context_id in context_ids
    }
    for index, element in enumerate(instance.root):
        context_id = element.get("contextRef", "")
        if context_id not in by_context or not element.tag.startswith(_PL_NAMESPACE):
            continue
        name = local_name(element.tag)
        if "jpigp_cor_" + name in concepts:
            by_context[context_id].append((index, name, element))
    return by_context


def _amount(
    instance: Instance,
    context: Context,
    names: tuple[str, ...],
    presentation: tuple[str, str, set[str]],
    candidates: list[tuple[int, str, Element]],
) -> NativeAmount | None:
    entry, role, _ = presentation
    # Keep duplicate occurrences' locators; never choose between contradictory facts.
    matched = [(index, element) for index, name, element in candidates if name in names]
    if not matched:
        return None
    values: dict[tuple[str, Decimal | None, str | None, str], str | None] = {}
    for _, element in matched:
        unit = element.get("unitRef", "")
        if instance.units.get(unit) != "JPY":
            raise SourceFormatError("comparison_currency_unsupported")
        nil = element.get(f"{{{XSI}}}nil") in {"true", "1"}
        amount = None if nil else (element.text or "").strip()
        number = _parse_finite_amount(amount) if amount is not None else None
        if amount is not None and number is None:
            raise SourceFormatError("comparison_amount_invalid")
        # Compare amounts numerically, but keep a real source spelling and each locator.
        values.setdefault((element.tag, number, element.get("decimals"), unit), amount)
    if len(values) != 1:
        raise SourceFormatError("comparison_fact_conflict")
    (concept, _, decimals, unit), amount = values.popitem()
    assert context.period_start is not None
    return NativeAmount(
        amount=amount,
        decimals=decimals,
        concept=concept,
        context_id=context.context_id,
        issuer_id=context.issuer_id,
        period_start=date.fromisoformat(context.period_start),
        period_end=date.fromisoformat(context.period_end),
        unit_ref=unit,
        instance_entry=instance.filename,
        presentation_entry=entry,
        presentation_role=role,
        locators=tuple(f"{instance.filename}#child[{index}]" for index, _ in matched),
    )


def extract_comparisons(
    *, content: bytes, ticker: str, doc_id: str, submitted: str, document_type: str
) -> FilingComparisons:
    """Only the demonstrated annual/interim IFRS source contract; no CSV date inference."""
    identity = filing_identity(ticker, doc_id, submitted)
    base = FilingComparisons(
        ticker=ticker,
        source_doc_id=doc_id,
        source_submit_datetime=datetime.fromisoformat(identity.source_submit_datetime),
        document_type=document_type,
        source_sha256=hashlib.sha256(content).hexdigest(),
    )
    try:
        kind = COMPARISON_PERIOD_BY_DOC_TYPE.get(document_type)
        if kind is None:
            raise SourceFormatError("comparison_document_type_unsupported")
        instance = read_instance(content, include_labels=False)
        if _dei(instance, "SecurityCodeDEI") != ticker + "0":
            raise SourceFormatError("comparison_security_mismatch")
        standard = _dei(instance, "AccountingStandardsDEI")
        if standard in {"Japan GAAP", "US GAAP"}:
            raise SourceFormatError(CONFIRMED_NON_IFRS)
        if standard != "IFRS":
            raise SourceFormatError("comparison_accounting_standard_unsupported")
        scope = _dei(instance, "WhetherConsolidatedFinancialStatementsArePreparedDEI")
        if scope not in {"true", "false"}:
            raise SourceFormatError("comparison_scope_unknown")
        consolidated = scope == "true"
        base = base.model_copy(
            update={
                "accounting_standard": "IFRS",
                "statement_basis": "consolidated" if consolidated else "nonconsolidated",
            }
        )
        current = _context(
            instance, "CurrentYearDuration" if kind == "annual" else "InterimDuration", consolidated
        )
        prior = _context(
            instance,
            "Prior1YearDuration" if kind == "annual" else "Prior1InterimDuration",
            consolidated,
        )
        assert current.period_start is not None
        assert prior.period_start is not None
        if (
            current.issuer_id != prior.issuer_id
            or not _prior_period_matches(
                date.fromisoformat(prior.period_start),
                date.fromisoformat(prior.period_end),
                date.fromisoformat(current.period_start),
                date.fromisoformat(current.period_end),
            )
            or date.fromisoformat(current.period_end) > base.source_submit_datetime.date()
        ):
            raise SourceFormatError("comparison_periods_incomparable")
        presentation = _presentation(content, kind, consolidated=consolidated)
        base = base.model_copy(
            update={
                "current_period_start": date.fromisoformat(current.period_start),
                "current_period_end": date.fromisoformat(current.period_end),
            }
        )

        facts = _comparison_facts(
            instance, frozenset((current.context_id, prior.context_id)), presentation[2]
        )

        def observe(
            context: Context, names: tuple[str, ...]
        ) -> tuple[NativeAmount | None, str | None]:
            try:
                return _amount(
                    instance, context, names, presentation, facts[context.context_id]
                ), None
            except SourceFormatError as exc:
                return None, str(exc)

        pairs: list[ComparativeOperands] = []
        for metric, names in _statement_metrics(consolidated=consolidated):
            after, after_reason = observe(current, names)
            before, before_reason = observe(prior, names)
            reason = after_reason or before_reason
            if (
                metric == "sales"
                and kind == "annual"
                and consolidated
                and presentation[1].endswith("/rol_ConsolidatedStatementOfProfitOrLossIFRS")
                and "jpigp_cor_Revenue2IFRS" in presentation[2]
                and after is None
                and before is None
                and reason is None
            ):
                # The alternative top line is authoritative only as its own pair.
                after, after_reason = observe(current, ("Revenue2IFRS",))
                before, before_reason = observe(prior, ("Revenue2IFRS",))
                reason = after_reason or before_reason
            if reason is None and (
                after is None or before is None or after.amount is None or before.amount is None
            ):
                reason = "comparison_operand_not_observed"
            pairs.append(
                ComparativeOperands(metric=metric, current=after, comparative=before, reason=reason)
            )
        return base.model_copy(update={"pairs": tuple(pairs)})
    except (SourceFormatError, zipfile.BadZipFile) as exc:
        return base.model_copy(update={"reason": str(exc)})
