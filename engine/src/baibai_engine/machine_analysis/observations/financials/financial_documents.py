"""Financial disclosure decoding and as-of forecasts from retained inputs; no I/O."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import date, time
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from baibai_engine.machine_analysis.observations.financials.jquants_models import (
    JQuantsFinancialSummary,
)
from baibai_engine.machine_analysis.observations.jquants_decode import (
    JQuantsProviderError,
    has_period_slot,
    parse_date,
    parse_jquants_code_parts,
    parse_optional_date,
    provider_record_payload,
    to_float,
    to_period,
)

if TYPE_CHECKING:
    from baibai_engine.machine_analysis.observations.financials.forecast_pdf import (
        ForecastPdfEvidence,
    )

AccountingPeriodKey = tuple[date, int, date, date, int]

_EARNINGS_FIELDS = ("forecast_eps", "forecast_profit", "forecast_ordinary_profit")
_FISCAL_PERIOD_ORDER = {"1Q": 1, "2Q": 2, "3Q": 3, "FY": 4}
_NON_REPORTING_DOC_TYPES = frozenset(
    {
        "EarnForecastRevision",
        "DividendForecastRevision",
        "REITEarnForecastRevision",
        "REITDividendForecastRevision",
    }
)


def accounting_period_identity(
    summary: JQuantsFinancialSummary,
) -> AccountingPeriodKey:
    """Period-first order for actual facts and capital state.

    A delayed correction may be disclosed after the current quarter while describing
    an older period.  A valid completed-period end therefore precedes accounting labels
    and source revision order in this key.  A future reported period uses only its
    period-start lower bound; an inverted period has no chronology authority.  This
    preserves a lone future-labelled actual observation, prevents a malformed Q1 from
    replacing a valid Q2, and lets a completed short fiscal year outrank an earlier
    quarter whose nominal fiscal-year end happens to be later.
    """

    reported_end = summary.period_end or summary.fiscal_year_end
    completed = (
        reported_end
        if reported_end is not None
        and reported_end <= summary.disclosed_at
        and (summary.period_start is None or summary.period_start <= reported_end)
        else None
    )
    chronology = completed or (
        summary.period_start
        if reported_end is not None
        and reported_end > summary.disclosed_at
        and summary.period_start is not None
        else date.min
    )
    period_order = _FISCAL_PERIOD_ORDER.get(summary.fiscal_period or "", 0)
    return (
        chronology,
        int(completed is not None),
        summary.fiscal_year_end or date.min,
        summary.period_start or date.min,
        period_order,
    )


def normalize_financial_summary(record: Mapping[str, Any]) -> JQuantsFinancialSummary | None:
    """Decode stored provider fields without changing historical observation semantics."""
    ticker, common_code = parse_jquants_code_parts(record.get("Code"))
    if not common_code:
        return None
    return _decode_summary(record, ticker=ticker, disclosed_at=parse_date(record.get("DiscDate")))


def read_canonical_financial_summary(
    payload: str, *, ticker: str, disclosed_at: str, disclosure_number: str
) -> JQuantsFinancialSummary:
    """Use the identity already established by the native day normalizer."""
    return _decode_summary(
        json.loads(payload),
        ticker=ticker,
        disclosed_at=date.fromisoformat(disclosed_at),
        disclosure_number=disclosure_number,
        canonical_payload=payload,
    )


def _decode_summary(
    record: Mapping[str, Any],
    *,
    ticker: str,
    disclosed_at: date,
    disclosure_number: str | None = None,
    canonical_payload: str | None = None,
) -> JQuantsFinancialSummary:
    return JQuantsFinancialSummary(
        ticker=ticker,
        disclosed_at=disclosed_at,
        cumulative_eps=to_float(record.get("EPS")),
        bps=to_float(record.get("BPS")),
        shares_outstanding=to_float(record.get("ShOutFY")),
        sales=to_float(record.get("Sales")),
        cfo=to_float(record.get("CFO")),
        cash_eq=to_float(record.get("CashEq")),
        total_assets=to_float(record.get("TA")),
        equity=to_float(record.get("Eq")),
        operating_profit=to_float(record.get("OP")),
        ordinary_profit=to_float(record.get("OdP")),
        profit=to_float(record.get("NP")),
        fiscal_period=to_period(record.get("CurPerType")),
        fiscal_year_end=parse_optional_date(record.get("CurFYEn")),
        period_start=parse_optional_date(record.get("CurPerSt")),
        period_end=parse_optional_date(record.get("CurPerEn")),
        dps_actual_annual=to_float(record.get("DivAnn")),
        treasury_shares=to_float(record.get("TrShFY")),
        equity_to_asset_ratio=to_float(record.get("EqAR")),
        dividend_q1=to_float(record.get("Div1Q")),
        dividend_interim=to_float(record.get("Div2Q")),
        dividend_q3=to_float(record.get("Div3Q")),
        dividend_year_end=to_float(record.get("DivFY")),
        dividend_total_annual=to_float(record.get("DivTotalAnn")),
        average_shares=to_float(record.get("AvgSh")),
        disclosure_number=(
            required_disclosure_number(record) if disclosure_number is None else disclosure_number
        ),
        disclosed_time=_disclosed_time(record.get("DiscTime")),
        document_type=_text(record.get("DocType")),
        document_payload=(
            provider_record_payload(record) if canonical_payload is None else canonical_payload
        ),
    )


def _text(value: Any) -> str | None:
    text = str(value).strip() if value is not None else ""
    return None if text in {"", "nan", "NaN", "NaT", "<NA>"} else text


def _disclosed_time(value: Any) -> str | None:
    text = _text(value)
    if text is None:
        return None
    try:
        parsed = time.fromisoformat(text)
    except ValueError:
        return None
    return parsed.isoformat() if parsed.tzinfo is None else None


def required_disclosure_number(record: Mapping[str, Any]) -> str:
    """Use the native disclosure identity; a content digest is not a disclosure number."""
    number = _text(record.get("DiscNo"))
    if number is None:
        raise JQuantsProviderError("financial source record has no native DiscNo")
    return number


def disclosure_revision(row: JQuantsFinancialSummary) -> tuple[date, str]:
    """Presentation key only. Unknown times never establish revision precedence."""
    return row.disclosed_at, row.disclosed_time or ""


def certainly_disclosed_by(row: JQuantsFinancialSummary, cutoff: JQuantsFinancialSummary) -> bool:
    """Earlier dates or ordered known same-day times; an unknown time proves no order."""
    if row.disclosed_at != cutoff.disclosed_at:
        return row.disclosed_at < cutoff.disclosed_at
    return bool(
        row.disclosed_time and cutoff.disclosed_time and row.disclosed_time <= cutoff.disclosed_time
    )


def latest_disclosure_candidates(
    rows: Sequence[JQuantsFinancialSummary],
) -> list[JQuantsFinancialSummary]:
    """Keep same-day unknown times alongside the latest known-time candidates."""
    if not rows:
        return []
    day = max(row.disclosed_at for row in rows)
    same_day = [row for row in rows if row.disclosed_at == day]
    known_time = max((row.disclosed_time for row in same_day if row.disclosed_time), default=None)
    return [row for row in same_day if not row.disclosed_time or row.disclosed_time == known_time]


def statement_basis(row: JQuantsFinancialSummary) -> str:
    kind = row.document_type or ""
    if "NonConsolidated" in kind:
        return "nonconsolidated"
    if "_Consolidated_" in kind:
        return "consolidated"
    return "primary_unknown"


def is_financial_statement(row: JQuantsFinancialSummary) -> bool:
    return "FinancialStatements" in (row.document_type or "")


def accounting_standard(row: JQuantsFinancialSummary) -> str | None:
    """Resolve the standard only from an official financial statement DocType.

    Foreign and REIT describe a document category, not a specific accounting
    standard. Forecast and dividend revisions do not establish one either.
    """
    kind = row.document_type or ""
    if "FinancialStatements_" not in kind:
        return None
    suffix = kind.rsplit("_", 1)[-1]
    return suffix if suffix in {"JP", "US", "JMIS", "IFRS"} else None


def comparable_reporting_basis(rows: Sequence[JQuantsFinancialSummary]) -> bool:
    """Amounts from selected periods can be combined only with a known common basis."""
    if not rows:
        return False
    basis = statement_basis(rows[0])
    standard = accounting_standard(rows[0])
    return (
        basis in {"consolidated", "nonconsolidated"}
        and standard is not None
        and all(
            statement_basis(row) == basis and accounting_standard(row) == standard for row in rows
        )
    )


def reporting_basis_rows(
    rows: Sequence[JQuantsFinancialSummary],
) -> list[JQuantsFinancialSummary]:
    """Forecast and dividend notices do not revise the actual statement basis."""
    return [row for row in rows if row.document_type not in _NON_REPORTING_DOC_TYPES]


def latest_reporting_basis_matches(
    period_rows: Sequence[JQuantsFinancialSummary], selected: JQuantsFinancialSummary
) -> bool:
    """An older field value cannot outlive a newer standard or scope revision."""
    basis_rows = reporting_basis_rows(period_rows)
    if not basis_rows:
        return False
    return {
        (statement_basis(row), accounting_standard(row))
        for row in latest_disclosure_candidates(basis_rows)
    } == {(statement_basis(selected), accounting_standard(selected))}


def _statement_basis_state(rows: Sequence[JQuantsFinancialSummary]) -> str:
    if not rows:
        return "primary_unknown"
    period = max(map(accounting_period_identity, rows))
    candidates = latest_disclosure_candidates(
        [row for row in rows if accounting_period_identity(row) == period]
    )
    bases = {statement_basis(row) for row in candidates}
    return next(iter(bases)) if len(bases) == 1 else "basis_unresolved"


def _primary_source_basis(
    row: JQuantsFinancialSummary,
    statements: Sequence[JQuantsFinancialSummary],
) -> str:
    if is_financial_statement(row):
        return statement_basis(row)
    previous = [s for s in statements if s.disclosed_at < row.disclosed_at]
    same_day = [s for s in statements if s.disclosed_at == row.disclosed_at]
    certain = [s for s in same_day if certainly_disclosed_by(s, row)]
    uncertain = [s for s in same_day if not s.disclosed_time or not row.disclosed_time]
    basis = _statement_basis_state([*previous, *certain])
    alternatives = {basis, *(statement_basis(s) for s in uncertain)}
    return basis if len(alternatives) == 1 else "primary_unknown"


def _payload(row: JQuantsFinancialSummary) -> dict[str, Any]:
    return json.loads(row.document_payload) if row.document_payload else {}


def _period(record: Mapping[str, Any], slot: str) -> tuple[date, date] | None:
    prefix = "Cur" if slot == "current" else "Nxt"
    start = parse_optional_date(record.get(f"{prefix}FYSt"))
    end = parse_optional_date(record.get(f"{prefix}FYEn"))
    return (start, end) if start is not None and end is not None and start <= end else None


def _annual_earnings_keys(keys: tuple[str, ...]) -> tuple[str, ...]:
    prefix = keys[0].removesuffix("EPS")
    return (*keys, f"{prefix}Sales", f"{prefix}OP")


def _annual_earnings_revision(
    record: Mapping[str, Any], keys: tuple[str, ...], *, slot: str, basis: str
) -> bool:
    """An explicit revision with no usable annual value must not revive old guidance.

    Half-year-only revisions leave annual guidance untouched. Empty annual revisions
    may mean an undecided forecast or a range, not necessarily a withdrawal.
    """
    if record.get("DocType") != "EarnForecastRevision":
        return False
    annual_keys = _annual_earnings_keys(keys)
    if slot == "next":
        # An old-year revision with empty Nx fields says nothing about next year.
        # Supplemental NC scope cannot withdraw consolidated guidance.
        if basis == "nonconsolidated":
            annual_keys = (*annual_keys, "NxFNCSales", "NxFNCOP")
        return any(has_period_slot(record, key) for key in annual_keys)
    half_year_keys = (
        "FSales2Q",
        "FOP2Q",
        "FOdP2Q",
        "FNP2Q",
        "FEPS2Q",
        "FNCSales2Q",
        "FNCOP2Q",
        "FNCOdP2Q",
        "FNCNP2Q",
        "FNCEPS2Q",
    )
    return any(has_period_slot(record, key) for key in annual_keys) or not any(
        has_period_slot(record, key) for key in half_year_keys
    )


def _ambiguous_short_period_revision(
    record: Mapping[str, Any], keys: tuple[str, ...], *, slot: str
) -> bool:
    # Some Q1/Q3 revisions put their short-period values in annual-named F*.
    # The same disclosure can also revise FY guidance omitted from that record;
    # ignoring it would silently retain stale FY guidance. Q statements and
    # mixed half-year/FY revisions have legitimate annual fields and are distinct.
    if (
        slot != "current"
        or record.get("DocType") != "EarnForecastRevision"
        or record.get("CurPerType") not in {"1Q", "3Q"}
        or not any(to_float(record.get(key)) is not None for key in keys)
    ):
        return False
    fiscal = _period(record, "current")
    start = parse_optional_date(record.get("CurPerSt"))
    end = parse_optional_date(record.get("CurPerEn"))
    return bool(
        fiscal is not None
        and start is not None
        and end is not None
        and fiscal[0] <= start <= end <= fiscal[1]
        and (start, end) != fiscal
    )


def _forecast_pdf_matches(
    row: JQuantsFinancialSummary,
    item: ForecastPdfEvidence,
    target: tuple[date, date] | None,
) -> bool:
    if (
        target is None
        or item.ticker != row.ticker
        or item.disclosure_number != row.disclosure_number
        or item.published_on != row.disclosed_at
        or (item.kind is None and item.dividend_split_basis is None)
    ):
        return False
    if item.kind in {"reaffirmed", "supplemental"}:
        return (
            row.document_type == "DividendForecastRevision"
            if item.kind == "reaffirmed"
            else row.document_type == "EarnForecastRevision"
        )
    if item.kind == "short_result":
        # APIのFY表示より、同一原本の速報対象期間を優先する。別年度には作用させない。
        return bool(
            row.document_type == "EarnForecastRevision"
            and item.period_start == target[0]
            and item.period_end is not None
            and target[0] <= item.period_end < target[1]
        )
    if (item.period_start, item.period_end) != target:
        return False
    if item.kind == "scope_transition":
        return (
            row.document_type == "EarnForecastRevision"
            and item.statement_basis == "nonconsolidated"
        )
    if item.kind == "scope_reference":
        return (
            is_financial_statement(row)
            and statement_basis(row) == "consolidated"
            and accounting_standard(row) == item.accounting_standard
        )
    return (
        is_financial_statement(row)
        and statement_basis(row) == item.statement_basis
        and accounting_standard(row) == item.accounting_standard
    )


def _forecast_pdf_sources(
    rows: Sequence[JQuantsFinancialSummary],
    records: Sequence[dict[str, Any]],
    evidence: Sequence[ForecastPdfEvidence],
    target: tuple[date, date] | None,
) -> dict[int, tuple[ForecastPdfEvidence, ...]]:
    if target is None or not evidence:
        return {}
    result = {}
    for index, row in enumerate(rows):
        # 同一対象期に結び付くnative開示が存在する明示PDFだけが予想状態を変更できる。
        if not any(_period(records[index], slot) == target for slot in ("current", "next")):
            continue
        matched = {
            item.source_sha256: item
            for item in evidence
            if _forecast_pdf_matches(row, item, target)
        }
        if matched:
            result[index] = tuple(matched.values())
    return result


def _forecast_scope_change(
    evidence: dict[int, tuple[ForecastPdfEvidence, ...]],
    rows: Sequence[JQuantsFinancialSummary],
) -> date | None:
    # 普通の個別予想修正を連結予想の終了根拠にしない。
    scopes = [
        item
        for items in evidence.values()
        if len(items) == 1
        for item in items
        if item.kind in {"scope_transition", "scope_reference"}
    ]
    days = [item.published_on for item in scopes if item.published_on]
    if not days:
        return None
    latest_day = max(days)
    latest = [item for item in scopes if item.published_on == latest_day]
    refs = {
        item.reference_on if item.kind == "scope_reference" else item.published_on
        for item in latest
    }
    start = next(iter(refs)) if len(refs) == 1 else None
    if start is None:
        return None
    # 移行後の新しい連結実績期と明示された同通期連結予想がそろえば、旧移行を固定しない。
    # 旧連結実績期の後着訂正で切り替えない。
    if any(
        item.kind in {"point", "range", "withdrawn", "not_disclosed"}
        and item.statement_basis == "consolidated"
        and item.published_on is not None
        and item.published_on > latest_day
        and (period_end := rows[index].period_end) is not None
        and period_end >= latest_day
        for index, items in evidence.items()
        if len(items) == 1
        for item in items
    ):
        return None
    return start


def _point_from_pdf(
    item: ForecastPdfEvidence,
    native: tuple[float | None, float | None, float | None],
) -> tuple[tuple[float | None, float | None, float | None], bool]:
    values = {str(bound.metric): bound for bound in item.bounds}
    merged: list[float | None] = []
    conflict = False
    for metric, original in zip(("eps", "profit", "ordinary_profit"), native, strict=True):
        bound = values.get(metric)
        if bound is None or bound.lower != bound.upper:
            merged.append(None)
            # PDFで対象表にない値を別スコープから継がない。
            continue
        unit = 1 if metric == "eps" else 1_000_000
        shown = bound.lower * unit
        if original is None:
            merged.append(shown)
            continue
        if (
            metric == "eps"
            and item.eps_split_basis is not None
            and shown == item.eps_split_basis.after_eps_yen
            and original == item.eps_split_basis.before_eps_yen
        ):
            # Both values are explicit in this one forecast; keep the table unit here.
            merged.append(shown)
            continue
        # 表示の精度を保ち、矛盾しない精密原値だけを優先する。
        # Compare decimal display boundaries without changing the native numeric value.
        displayed = Decimal(str(bound.lower)) * unit
        reported = Decimal(str(original))
        display_unit = Decimal("0.01") if metric == "eps" else Decimal(unit)
        margin = (
            display_unit / 2
            if item.rounding == "round_to_unit"
            else display_unit
            if item.rounding == "truncate_below_unit"
            else Decimal(0)
        )
        matches = (
            abs(reported - displayed) <= margin
            if item.rounding != "truncate_below_unit"
            else reported == displayed
            or (displayed >= 0 and displayed <= reported < displayed + margin)
            or (displayed < 0 and displayed - margin < reported <= displayed)
        )
        merged.append(original if matches else None)
        conflict |= not matches
    return (merged[0], merged[1], merged[2]), conflict


def _pdf_scope_reference_available(
    records: Sequence[dict[str, Any]],
    rows: Sequence[JQuantsFinancialSummary],
    item: ForecastPdfEvidence,
    target: tuple[date, date] | None,
) -> bool:
    # 参照日と通期が明示された個別予想のみ。過去の個別参考値を拾って確定しない。
    matching = [
        record
        for record, row in zip(records, rows, strict=True)
        if row.disclosed_at == item.reference_on
        and row.document_type == "EarnForecastRevision"
        and _period(record, "current") == target
        and any(to_float(record.get(key)) is not None for key in ("FNCEPS", "FNCNP", "FNCOdP"))
    ]
    return len(matching) == 1


class FinancialDocumentsAt:
    """A generation-local projection; it cannot be reused at a different disclosure cutoff."""

    def __init__(
        self,
        documents: Sequence[JQuantsFinancialSummary],
        as_of: date,
        *,
        forecast_pdfs: Sequence[ForecastPdfEvidence] = (),
    ) -> None:
        self._as_of = as_of
        self._rows = tuple(
            project_financial_documents(documents, as_of, forecast_pdfs=forecast_pdfs)
        )

    @staticmethod
    def rows_for(
        documents: Sequence[JQuantsFinancialSummary] | FinancialDocumentsAt, as_of: date
    ) -> Sequence[JQuantsFinancialSummary]:
        if isinstance(documents, FinancialDocumentsAt):
            if documents._as_of != as_of:
                raise ValueError("financial document projection has a different as-of date")
            return documents._rows
        return project_financial_documents(documents, as_of)


def project_financial_documents(
    summaries: Sequence[JQuantsFinancialSummary],
    asof_date: date,
    *,
    forecast_pdfs: Sequence[ForecastPdfEvidence] = (),
) -> list[JQuantsFinancialSummary]:
    """Project each issuer's applicable period without changing actual facts.

    Choose fiscal-period state before looking for numeric guidance. An empty new
    period cannot revive an older period's forecast. Earnings and DPS are independent
    document streams; the three earnings fields stay in one slot and one basis.
    Raw decoding never substitutes a forecast from another period when metadata is
    absent or invalid. Actual observations remain available independently of guidance.
    """
    by_ticker: dict[str, list[JQuantsFinancialSummary]] = {}
    for row in summaries:
        if row.disclosed_at <= asof_date:
            by_ticker.setdefault(row.ticker, []).append(row)
    projected: list[JQuantsFinancialSummary] = []
    for rows in by_ticker.values():
        records = [_payload(row) for row in rows]
        known = [i for i, record in enumerate(records) if _period(record, "current")]
        if not known:
            projected.extend(rows)
            continue
        # A later revision of an old accounting period is not a new fiscal state.
        states: list[tuple[int, tuple[date, date]]] = []
        for i in known:
            for slot in ("current", "next"):
                period = _period(records[i], slot)
                if period is not None and period[0] <= asof_date:
                    states.append((i, period))
        latest_start = max((period[0] for _, period in states), default=None)
        state_rows = latest_disclosure_candidates(
            [rows[i] for i, period in states if period[0] == latest_start]
        )
        targets = {
            period for i, period in states if period[0] == latest_start and rows[i] in state_rows
        }
        target = next(iter(targets)) if len(targets) == 1 else None
        if target is not None and target[1] < asof_date:
            target = None
        statements = [row for row in rows if is_financial_statement(row)]
        target_basis = _statement_basis_state(statements)
        matched_pdfs = _forecast_pdf_sources(rows, records, forecast_pdfs, target)
        scope_start = _forecast_scope_change(matched_pdfs, rows)
        if scope_start is not None:
            target_basis = "nonconsolidated"
        for i, row in enumerate(rows):
            record = records[i]
            selected_slot = next(
                (
                    slot
                    for slot in ("current", "next")
                    if target is not None and _period(record, slot) == target
                ),
                None,
            )
            field_sources: list[tuple[str, tuple[str, ...]]] = []
            scope_conflict_sources: tuple[str, ...] = ()
            source_basis = _primary_source_basis(row, statements)
            eps = profit = ordinary = dps = None
            earnings_status = dividend_status = "not_applicable"
            if selected_slot is not None:
                prefix = "F" if selected_slot == "current" else "NxF"
                primary_keys = (
                    f"{prefix}EPS",
                    "FNP" if selected_slot == "current" else "NxFNp",
                    f"{prefix}OdP",
                )
                nc_keys = (f"{prefix}NCEPS", f"{prefix}NCNP", f"{prefix}NCOdP")
                # 連結の年間修正に個別EPSが併記されても、旧連結予想を復活させない。
                scope_keys = (
                    _annual_earnings_keys(primary_keys)
                    if row.document_type == "EarnForecastRevision"
                    and target_basis == "consolidated"
                    else primary_keys
                )
                has_primary = any(has_period_slot(record, key) for key in scope_keys)
                has_nc = any(has_period_slot(record, key) for key in nc_keys)
                use_nc = has_nc and (target_basis == "nonconsolidated" or not has_primary)
                keys = nc_keys if use_nc else primary_keys
                source_basis = "nonconsolidated" if use_nc else source_basis
                # Unlike a standalone statement, an earnings revision's primary
                # fields explicitly describe the consolidated forecast.
                consolidated_revision = (
                    row.document_type == "EarnForecastRevision" and has_primary and not use_nc
                )
                if consolidated_revision and target_basis in {"consolidated", "nonconsolidated"}:
                    source_basis = "consolidated"
                if source_basis != target_basis or target_basis == "basis_unresolved":
                    # A change to consolidated guidance cannot confirm (or revive)
                    # an earlier standalone forecast. Keep the latest disclosure.
                    if consolidated_revision and target_basis == "nonconsolidated":
                        earnings_status = "unresolved"
                        if row.disclosure_number:
                            field_sources.extend(
                                (field, (row.disclosure_number,)) for field in _EARNINGS_FIELDS
                            )
                    else:
                        earnings_status = "basis_mismatch"
                else:
                    scope_conflict = _ambiguous_short_period_revision(
                        record, keys, slot=selected_slot
                    )
                    earnings_status = (
                        "confirmed"
                        if any(has_period_slot(record, key) for key in keys)
                        else "missing"
                    )
                    unresolved_revision = scope_conflict or (
                        earnings_status == "missing"
                        and _annual_earnings_revision(
                            record, keys, slot=selected_slot, basis=target_basis
                        )
                    )
                    if unresolved_revision:
                        earnings_status = "unresolved"
                    if scope_conflict:
                        scope_conflict_sources = (
                            (row.disclosure_number,) if row.disclosure_number else ()
                        )
                    else:
                        eps, profit, ordinary = (to_float(record.get(key)) for key in keys)
                    for field, key in zip(
                        _EARNINGS_FIELDS,
                        keys,
                        strict=True,
                    ):
                        if (
                            has_period_slot(record, key) or unresolved_revision
                        ) and row.disclosure_number:
                            field_sources.append((field, (row.disclosure_number,)))
                dps_key = f"{prefix}DivAnn"
                dividend_status = "confirmed" if has_period_slot(record, dps_key) else "missing"
                unresolved_dividend_revision = (
                    dividend_status == "missing"
                    and row.document_type == "DividendForecastRevision"
                    and (
                        selected_slot == "current"
                        # A previous-year revision alone cannot withdraw next-year
                        # guidance. Next-year payment slots establish that scope;
                        # they do not establish a usable annual sum.
                        or any(
                            has_period_slot(record, f"NxFDiv{period}")
                            for period in ("1Q", "2Q", "3Q", "FY")
                        )
                    )
                )
                if unresolved_dividend_revision:
                    dividend_status = "unresolved"
                dps = to_float(record.get(dps_key))
                if (
                    has_period_slot(record, dps_key) or unresolved_dividend_revision
                ) and row.disclosure_number:
                    field_sources.append(("dps_forecast_annual", (row.disclosure_number,)))
            pdf_items = tuple(
                item
                for item in matched_pdfs.get(i, ())
                if item.kind is not None
                and (
                    item.kind not in {"point", "range", "withdrawn", "not_disclosed"}
                    or (
                        item.statement_basis == target_basis
                        and (scope_start is None or row.disclosed_at >= scope_start)
                    )
                )
            )
            pdf_sha = pdf_kind = None
            pdf_conflict = False
            bounds: tuple[tuple[str, float, float], ...] = ()
            if (
                scope_start is not None
                and source_basis == "nonconsolidated"
                and row.disclosed_at < scope_start
            ):
                eps = profit = ordinary = None
                earnings_status = "basis_mismatch"
            if len(pdf_items) > 1:
                # 同じDiscNoで別PDF本文の競合。順序を作らず、会社予想だけを未解決にする。
                eps = profit = ordinary = None
                pdf_conflict = True
                earnings_status = "unresolved"
            elif pdf_items:
                item = pdf_items[0]
                pdf_sha, pdf_kind = item.source_sha256, item.kind
                if item.kind in {"short_result", "reaffirmed"}:
                    eps = profit = ordinary = None
                    earnings_status = "missing"
                elif item.kind in {"withdrawn", "not_disclosed", "range"}:
                    source_basis = item.statement_basis or source_basis
                    eps = profit = ordinary = None
                    earnings_status = item.kind
                    bounds = tuple(
                        (bound.metric, bound.lower, bound.upper) for bound in item.bounds
                    )
                elif item.kind in {"point", "scope_transition"}:
                    (eps, profit, ordinary), pdf_conflict = _point_from_pdf(
                        item,
                        (eps, profit, ordinary)
                        if item.statement_basis == source_basis
                        else (None, None, None),
                    )
                    source_basis = item.statement_basis or source_basis
                    if item.kind == "scope_transition":
                        source_basis = "nonconsolidated"
                    earnings_status = "unresolved" if pdf_conflict else "confirmed"
                    if pdf_conflict:
                        eps = profit = ordinary = None
                elif item.kind == "scope_reference":
                    eps = profit = ordinary = None
                    source_basis = "nonconsolidated"
                    earnings_status = (
                        "missing"
                        if _pdf_scope_reference_available(records, rows, item, target)
                        else "unresolved"
                    )
                # 配当のみの再確認、別範囲の数値転記訂正は既存の予想解決を変えない。
            if pdf_items and any(item.kind != "supplemental" for item in pdf_items):
                field_sources = [
                    (name, keys) for name, keys in field_sources if name not in _EARNINGS_FIELDS
                ]
                scope_conflict_sources = ()
                if earnings_status not in {"missing", "basis_mismatch"} and row.disclosure_number:
                    field_sources.extend(
                        (field, (row.disclosure_number,))
                        for field in _EARNINGS_FIELDS
                        if earnings_status != "confirmed"
                        or dict(zip(_EARNINGS_FIELDS, (eps, profit, ordinary), strict=True))[field]
                        is not None
                    )
            # 配当の根拠は会社業績の採否と別。同じ期間・原本で明記された分割前年額だけを採る。
            dividend_pdfs = tuple(
                item for item in matched_pdfs.get(i, ()) if item.dividend_split_basis is not None
            )
            dividend_pdf_sha = dividend_split_basis = None
            if dividend_pdfs:
                if len(matched_pdfs.get(i, ())) != 1:
                    dps = None
                    dividend_status = "unresolved"
                else:
                    item = dividend_pdfs[0]
                    dividend_pdf_sha, dividend_split_basis = (
                        item.source_sha256,
                        item.dividend_split_basis,
                    )
                    assert dividend_split_basis is not None
                    annual = dividend_split_basis.annual_before_split_yen
                    if asof_date >= dividend_split_basis.effective_on or (
                        dps is not None and dps != annual
                    ):
                        dps = None
                        dividend_status = "unresolved"
                    else:
                        dps = annual
                        dividend_status = "confirmed"
                field_sources = [
                    (field, keys) for field, keys in field_sources if field != "dps_forecast_annual"
                ]
                if row.disclosure_number:
                    field_sources.append(("dps_forecast_annual", (row.disclosure_number,)))
            projected.append(
                replace(
                    row,
                    forecast_eps=eps,
                    forecast_profit=profit,
                    forecast_ordinary_profit=ordinary,
                    dps_forecast_annual=dps,
                    forecast_period_start=target[0] if target else None,
                    forecast_period_end=target[1] if target else None,
                    forecast_basis=source_basis,
                    forecast_target_basis=target_basis,
                    forecast_field_sources=tuple(field_sources),
                    forecast_scope_conflict_sources=scope_conflict_sources,
                    forecast_pdf_sha256=pdf_sha,
                    forecast_pdf_kind=pdf_kind,
                    forecast_eps_split_basis=(
                        pdf_items[0].eps_split_basis
                        if len(pdf_items) == 1
                        and pdf_kind == "point"
                        and earnings_status == "confirmed"
                        and eps is not None
                        else None
                    ),
                    forecast_pdf_conflict=pdf_conflict,
                    forecast_bounds=bounds,
                    forecast_status=earnings_status,
                    dividend_forecast_status=dividend_status,
                    dividend_forecast_split_basis=dividend_split_basis,
                    dividend_forecast_pdf_sha256=dividend_pdf_sha,
                )
            )
    return sorted(projected, key=disclosure_revision)


def _is_reprinted_next_forecast(
    row: JQuantsFinancialSummary,
    rows: Sequence[JQuantsFinancialSummary],
    fields: tuple[str, ...],
    status_field: str,
) -> bool:
    """An unchanged prior annual forecast on a republished FY is not a new forecast."""
    target_start = row.forecast_period_start
    if (
        row.fiscal_period != "FY"
        or not is_financial_statement(row)
        or accounting_standard(row) is None
        or row.period_start is None
        or row.period_end is None
        or row.period_end != row.fiscal_year_end
        or target_start is None
        or (target_start - row.period_end).days != 1
        or getattr(row, status_field) != "confirmed"
    ):
        return False

    def target_key(candidate: JQuantsFinancialSummary) -> tuple[object, ...]:
        return (
            candidate.ticker,
            candidate.forecast_period_start,
            candidate.forecast_period_end,
            candidate.forecast_basis,
            candidate.forecast_target_basis,
        )

    def values(candidate: JQuantsFinancialSummary) -> tuple[object, ...]:
        return tuple(getattr(candidate, field) for field in fields)

    target = target_key(row)
    forecast_period = (target_start, row.forecast_period_end)
    record = _payload(row)
    if _period(record, "next") != forecast_period or _period(record, "current") == forecast_period:
        return False
    annual_period = accounting_period_identity(row)
    previous = [
        earlier
        for earlier in rows
        if earlier.disclosed_at < row.disclosed_at
        and earlier.document_type == row.document_type
        and accounting_period_identity(earlier) == annual_period
        and target_key(earlier) == target
        and _period(_payload(earlier), "next") == forecast_period
    ]
    repeated = values(row)
    if (
        not previous
        or all(value is None for value in repeated)
        or any(
            getattr(earlier, status_field) != "confirmed" or values(earlier) != repeated
            for earlier in previous
        )
    ):
        return False
    original_day = min(earlier.disclosed_at for earlier in previous)
    # Same-day ordering alone cannot identify a republication. Require a separate
    # current-year forecast made between the original FY disclosure and its copy.
    return any(
        original_day < intervening.disclosed_at < row.disclosed_at
        and intervening.period_start == target_start
        and target_key(intervening) == target
        and _period(_payload(intervening), "current") == forecast_period
        and (
            (
                getattr(intervening, status_field) == "confirmed"
                and any(value is not None for value in values(intervening))
            )
            or (
                status_field == "forecast_status"
                and intervening.forecast_status in {"range", "withdrawn", "not_disclosed"}
            )
        )
        for intervening in rows
    )


def latest_forecast_source(
    rows: Sequence[JQuantsFinancialSummary], *, dividend: bool = False
) -> JQuantsFinancialSummary | None:
    """Resolve revision ties by value agreement, never by DocNo or input order."""
    status_field = "dividend_forecast_status" if dividend else "forecast_status"
    active = (
        {"confirmed", "unresolved"}
        if dividend
        else {"confirmed", "unresolved", "range", "withdrawn", "not_disclosed"}
    )
    candidates = [row for row in rows if getattr(row, status_field) in active]
    if not candidates:
        candidates = [row for row in rows if getattr(row, status_field) == "missing"]
    if not candidates:
        return None
    fields = ("dps_forecast_annual",) if dividend else _EARNINGS_FIELDS
    eligible = [
        row
        for row in candidates
        if not _is_reprinted_next_forecast(row, rows, fields, status_field)
    ]
    latest = latest_disclosure_candidates(eligible)
    if not dividend:
        # At the same known time, the actual standalone disclosure answers the
        # question. With unknown order the consolidated-only barrier still counts.
        if all(row.disclosed_time for row in latest):
            in_scope = [row for row in latest if row.forecast_basis == row.forecast_target_basis]
            latest = in_scope or latest
        # A simultaneous, explicit FY revision resolves the scope of a separate
        # Q速報. Unknown times cannot establish this relationship, and genuine FY
        # conflicts/withdrawals must still participate in value reconciliation.
        annual_keys = {
            (
                row.ticker,
                row.disclosed_at,
                row.disclosed_time,
                row.forecast_period_start,
                row.forecast_period_end,
                row.forecast_basis,
            )
            for row in latest
            if row.disclosed_time is not None
            and row.document_type == "EarnForecastRevision"
            and row.fiscal_period == "FY"
            and row.forecast_status == "confirmed"
            and not row.forecast_scope_conflict_sources
            and row.period_start == row.forecast_period_start
            and row.period_end == row.forecast_period_end
        }
        latest = [
            row
            for row in latest
            if not row.forecast_scope_conflict_sources
            or (
                row.ticker,
                row.disclosed_at,
                row.disclosed_time,
                row.forecast_period_start,
                row.forecast_period_end,
                row.forecast_basis,
            )
            not in annual_keys
        ]
    authoritative_states = {"range", "withdrawn", "not_disclosed"}
    if not dividend and any(row.forecast_status in authoritative_states for row in latest):
        # 同一の確定済み範囲/撤回はそのまま、別の同時点予想と矛盾すれば点も幅も確定しない。
        if len(latest) == 1:
            return latest[0]
        state_keys = {
            (row.forecast_status, row.forecast_bounds, row.forecast_basis) for row in latest
        }
        same = len(state_keys) == 1
        anchor = latest[0]
        return replace(
            anchor,
            disclosure_number=None,
            document_payload=None,
            disclosed_time=anchor.disclosed_time
            if all(row.disclosed_time == anchor.disclosed_time for row in latest)
            else None,
            forecast_source_documents=tuple(
                sorted({row.disclosure_number for row in latest if row.disclosure_number})
            ),
            forecast_pdf_sha256=None,
            forecast_eps_split_basis=None,
            forecast_eps=None,
            forecast_profit=None,
            forecast_ordinary_profit=None,
            forecast_status=anchor.forecast_status if same else "unresolved",
            forecast_pdf_kind=anchor.forecast_pdf_kind if same else None,
            forecast_bounds=anchor.forecast_bounds if same else (),
            forecast_pdf_conflict=not same,
            forecast_field_sources=(),
        )
    source = max(
        latest,
        key=lambda row: (
            sum(getattr(row, field) is not None for field in fields),
            tuple(getattr(row, field) is not None for field in fields),
            not dividend and row.forecast_basis == row.forecast_target_basis,
        ),
    )
    if len(latest) > 1:
        kinds = {row.document_type for row in latest}
        source = replace(
            source,
            disclosure_number=None,
            document_type=next(iter(kinds)) if len(kinds) == 1 else None,
            disclosed_time=source.disclosed_time
            if all(row.disclosed_time == source.disclosed_time for row in latest)
            else None,
            forecast_source_documents=tuple(
                sorted({row.disclosure_number for row in latest if row.disclosure_number})
            ),
        )
    agreed: dict[str, float | None] = {}
    conflicts = set()
    field_sources = []
    for field in fields:
        observed = [row for row in latest if getattr(row, field) is not None]
        values = {getattr(row, field) for row in observed}
        unknown = [
            row
            for row in latest
            if getattr(row, field) is None
            and any(name == field and records for name, records in row.forecast_field_sources)
        ]
        agreed[field] = next(iter(values)) if len(values) == 1 and not unknown else None
        if len(values) > 1 or unknown:
            conflicts.add(field)
        records = {
            key
            for row in latest
            for name, keys in row.forecast_field_sources
            if name == field
            for key in keys
        }
        records.update(row.disclosure_number for row in observed if row.disclosure_number)
        field_sources.append((field, tuple(sorted(records))))
    if len(latest) > 1:
        source = replace(
            source,
            document_payload=None,
            forecast_field_sources=tuple(field_sources),
            forecast_scope_conflict_sources=tuple(
                sorted({key for row in latest for key in row.forecast_scope_conflict_sources})
            ),
        )
    if dividend:
        proofs = {
            (row.dividend_forecast_pdf_sha256, row.dividend_forecast_split_basis)
            for row in latest
            if row.dividend_forecast_split_basis is not None
        }
        dividend_bases = {basis for _, basis in proofs}
        if len(dividend_bases) > 1:
            agreed["dps_forecast_annual"] = None
            conflicts.add("dps_forecast_annual")
        source = replace(
            source,
            dps_forecast_annual=agreed["dps_forecast_annual"],
            dividend_forecast_split_basis=next(iter(dividend_bases))
            if len(dividend_bases) == 1
            else None,
            dividend_forecast_pdf_sha256=next(iter(proofs))[0] if len(proofs) == 1 else None,
        )
        if conflicts:
            return replace(source, dividend_forecast_status="unresolved")
    else:
        if len(latest) > 1:
            earnings_proofs = {
                (row.forecast_pdf_kind, row.forecast_pdf_sha256)
                for row in latest
                if row.forecast_pdf_kind is not None
            }
            pdf_kinds = {kind for kind, _ in earnings_proofs}
            source = replace(
                source,
                forecast_pdf_kind=next(iter(pdf_kinds)) if len(pdf_kinds) == 1 else None,
                forecast_pdf_sha256=next(iter(earnings_proofs))[1]
                if len(earnings_proofs) == 1
                else None,
                forecast_pdf_conflict=any(row.forecast_pdf_conflict for row in latest),
            )
        # Equal reported EPS does not resolve conflicting share units from simultaneous filings.
        eps_bases = {
            row.forecast_eps_split_basis
            for row in latest
            if row.forecast_eps is not None or row.forecast_eps_split_basis is not None
        }
        if len(eps_bases) > 1:
            agreed["forecast_eps"] = None
            conflicts.add("forecast_eps")
        source = replace(
            source,
            forecast_eps_split_basis=next(iter(eps_bases)) if len(eps_bases) == 1 else None,
            forecast_eps=agreed["forecast_eps"],
            forecast_profit=agreed["forecast_profit"],
            forecast_ordinary_profit=agreed["forecast_ordinary_profit"],
        )
        if conflicts:
            return replace(
                source,
                forecast_status="partially_unresolved"
                if any(value is not None for value in agreed.values())
                else "unresolved",
            )
    if getattr(source, status_field) == "confirmed" and all(
        getattr(source, field) is None for field in fields
    ):
        return (
            replace(source, dividend_forecast_status="unresolved")
            if dividend
            else replace(source, forecast_status="unresolved")
        )
    return source


def forecast_source_trace(
    row: JQuantsFinancialSummary | None, *, dividend: bool = False
) -> dict[str, str | None] | None:
    if row is None:
        return None
    trace = {
        "status": row.dividend_forecast_status if dividend else row.forecast_status,
        "disclosure_number": row.disclosure_number,
        "disclosed_at": row.disclosed_at.isoformat(),
        "disclosed_time": row.disclosed_time,
        "document_type": row.document_type,
        "period_start": row.forecast_period_start.isoformat()
        if row.forecast_period_start
        else None,
        "period_end": row.forecast_period_end.isoformat() if row.forecast_period_end else None,
        "basis": "issuer_dividend" if dividend else row.forecast_basis,
        "target_basis": "issuer_dividend" if dividend else row.forecast_target_basis,
    }
    if row.forecast_source_documents:
        trace["candidate_disclosure_numbers"] = ",".join(row.forecast_source_documents)
    if dividend and row.dividend_forecast_split_basis is not None:
        trace["pdf_evidence_kind"] = "explicit_annual_dividend_before_split"
        trace["pdf_source_sha256"] = row.dividend_forecast_pdf_sha256
        trace["dps_share_basis"] = "issuer_before_split_unit"
        trace["split_effective_on"] = row.dividend_forecast_split_basis.effective_on.isoformat()
    if not dividend and row.forecast_pdf_kind:
        trace["pdf_evidence_kind"] = row.forecast_pdf_kind
        trace["pdf_source_sha256"] = row.forecast_pdf_sha256
    if not dividend and row.forecast_pdf_conflict:
        trace["reason"] = "forecast_pdf_source_conflict"
    if not dividend and row.forecast_scope_conflict_sources:
        trace["reason"] = "ambiguous_short_period_revision"
        trace["scope_conflict_source_records"] = ",".join(row.forecast_scope_conflict_sources)
        if row.document_payload is not None:
            trace["reported_period_type"] = row.fiscal_period
            trace["reported_period_start"] = (
                row.period_start.isoformat() if row.period_start else None
            )
            trace["reported_period_end"] = row.period_end.isoformat() if row.period_end else None
    for field, records in row.forecast_field_sources:
        if (field == "dps_forecast_annual") != dividend:
            continue
        trace[f"{field}_source_records"] = ",".join(records) or None
    return trace
