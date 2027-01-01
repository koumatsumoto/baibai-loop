"""株数・資本のbasisを揃え、会計entityの比較可否を判定する。"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime
from enum import Enum
from math import exp, isclose, log, ulp

from pydantic import JsonValue

from baibai_engine.machine_analysis.models.company_financials.metrics.periods import (
    _accounting_observation_key,
    _AccountingObservationKey,
    _actual_rows,
    _latest_complete_row,
    _latest_non_null_row,
)
from baibai_engine.machine_analysis.observations.financials.capital_action_pdf import (
    CapitalAction,
    CompletedCapitalAction,
    CompletedStockExchange,
    EdinetCompletedOrdinaryIssueAction,
)
from baibai_engine.machine_analysis.observations.financials.edinet_models import (
    EDINET_POST_PERIOD_ISSUE_ELEMENT,
    EdinetCompletedOrdinaryIssueTotalReport,
    EdinetCompletedOrdinaryPairReport,
    EdinetMetricRecord,
    EdinetOrdinaryShareBasis,
    EdinetPaidPairCorrectionBarrier,
)
from baibai_engine.machine_analysis.observations.financials.financial_documents import (
    accounting_period_identity,
    accounting_standard,
    comparable_reporting_basis,
    latest_disclosure_candidates,
    reporting_basis_rows,
    statement_basis,
)
from baibai_engine.machine_analysis.observations.financials.financial_periods import (
    resolve_actual_conflicts,
)
from baibai_engine.machine_analysis.observations.financials.jquants_models import (
    JQuantsFinancialSummary,
)
from baibai_engine.machine_analysis.observations.prices.price_basis import (
    cumulative_share_unit_factor_after,
    share_unit_basis_factors_after,
    share_unit_factor,
)
from baibai_engine.machine_analysis.observations.prices.price_models import (
    JQuantsAdjustmentFactorEvent,
    JQuantsDailyBar,
)


@dataclass(frozen=True, slots=True)
class _CapitalBasisResolution:
    """時価総額に使える、同じ資本状態に属する発行済・自己株式数。"""

    issued: float | None
    treasury: float | None
    shares_ex_treasury: float | None
    failure_reason: str | None
    source: dict[str, JsonValue] | None = None


@dataclass(frozen=True, slots=True)
class _NormalizedSummaryResult:
    """As-of-basis rows plus the newest point across which share facts cannot carry."""

    summaries: Sequence[JQuantsFinancialSummary]
    capital_basis_barrier: _AccountingObservationKey | None
    basis_adjustments: tuple[dict[str, JsonValue], ...] = ()
    # Only capital consumers need to distinguish a reported count of unknown unit from omission.
    capital_unit_gaps: tuple[JQuantsFinancialSummary, ...] = ()

    def historical_capital_rows(self) -> Sequence[JQuantsFinancialSummary]:
        return (
            (*self.summaries, *self.capital_unit_gaps) if self.capital_unit_gaps else self.summaries
        )


class _ShareBasis(Enum):
    """開示行が申告している株式基準。

    期末と開示日の間に権利落ちがある行は、提出者によって期末基準のままのものと分割を
    遡及適用したものに割れる。どちらかで換算の要否が逆になるので、行ごとに決める。
    """

    AS_OF_PERIOD_END = "as_of_period_end"
    AS_OF_DISCLOSURE = "as_of_disclosure"
    INDETERMINATE = "indeterminate"


def _closer_share_basis(ratio: float, interim: float) -> _ShareBasis:
    """株数比を、分割前基準と分割後基準のどちらに寄せるか。

    2 つの仮説は `1/interim` 倍 (実データで 1.3〜10 倍) 離れており、その間に乗るのは
    実際の増減資である。増減資は普通この間隔よりずっと小さいので、**対数空間で近い方の
    極へ寄せ、どちらの極からも幾何中点より遠いときだけ答えない**。固定幅の帯は極の間隔を
    無視するため、分割と同時に数 % の増資があった行 (7066 は比 2.048 / 期待 2.0) を
    分けられなくなる。
    """

    if ratio <= 0 or interim <= 0:
        return _ShareBasis.INDETERMINATE
    separation = abs(log(1.0 / interim))
    if separation == 0.0:
        return _ShareBasis.INDETERMINATE
    to_period_end = abs(log(ratio))
    to_disclosure = abs(log(ratio * interim))
    nearest = min(to_period_end, to_disclosure)
    # 幾何中点より遠い比は、どちらの極から見ても説明が付かない。分割が小さいほど極が
    # 近いので、この条件だけが効く場面がある (1.3 倍の分割では残差 14% で中点に届く)。
    if nearest > separation / 2.0:
        return _ShareBasis.INDETERMINATE
    # 極に寄せたあとに残る株数変化。実データではここが 12.4% までと 29.3% からに分かれ、
    # 間の 17pt は空である。空白の中央で切り、残差の大きい行は答えない — 分割と同時に
    # 大きな増減資があった行は、どちらの仮説を採っても株数が数倍ずれうる (6628 は
    # 1:5 併合と増資が重なり、比 0.51 が対数上は分割前基準に近く見える)。
    if abs(exp(-nearest) - 1.0) > _SPLIT_RESIDUAL_SHARE_CHANGE_LIMIT:
        return _ShareBasis.INDETERMINATE
    return (
        _ShareBasis.AS_OF_PERIOD_END
        if to_period_end <= to_disclosure
        else _ShareBasis.AS_OF_DISCLOSURE
    )


# 極へ寄せたあとに残ってよい株数変化。実測の空白 (12.4% / 29.3%) の中央に置く。
_SPLIT_RESIDUAL_SHARE_CHANGE_LIMIT = 0.20


def _interim_split_basis(
    summaries: Sequence[JQuantsFinancialSummary],
    index: int,
    ticker_bars: Sequence[JQuantsAdjustmentFactorEvent | JQuantsDailyBar],
) -> tuple[float, _ShareBasis]:
    """期末と開示日の間の権利落ちの累積と、その行が申告している株式基準。

    権利落ちが無ければ換算は 1.0 で、基準を問う必要も無い。あるときは **権利落ち日以前に
    開示された最新行** の as-reported 株数と比べる。その行は分割より前に公表されているので
    必ず分割前基準にある。比が 1 ならこの行も分割前基準 (=期末基準) のまま公表されており、
    `1/factor` なら提出者が分割を遡及適用している。

    参照を「直前の行」にすると、訂正開示のように同じ値を持つ行が並んだ場合に基準の未確定な
    行と比べることになり、比 1.0 が「前行と同じ」ではなく「基準が同じ」と読めてしまう。
    """

    summary = summaries[index]
    period_end = summary.period_end
    if period_end is None:
        return 1.0, _ShareBasis.AS_OF_DISCLOSURE
    interim = 1.0
    first_ex: date | None = None
    for bar in ticker_bars:
        if not (period_end < bar.traded_at < summary.disclosed_at):
            continue
        adjustment = share_unit_factor(bar)
        if adjustment is None:
            return 1.0, _ShareBasis.INDETERMINATE
        if adjustment == 1.0:
            continue
        interim *= adjustment
        if first_ex is None or bar.traded_at < first_ex:
            first_ex = bar.traded_at
    if interim in (0.0, 1.0) or first_ex is None:
        return 1.0, _ShareBasis.AS_OF_DISCLOSURE

    def classify(field_name: str) -> _ShareBasis:
        current = getattr(summary, field_name)
        previous_row = _latest_non_null_row(
            [
                row
                for row in summaries
                if row.disclosed_at < first_ex
                and (
                    field_name in row.unresolved_actual_fields
                    or (getattr(row, field_name) is not None and getattr(row, field_name) > 0)
                )
            ],
            field_name,
        )
        if current is None or current <= 0 or previous_row is None:
            return _ShareBasis.INDETERMINATE
        previous = getattr(previous_row, field_name)
        assert previous is not None
        # 比較元の開示後から現在行の期末までに別の corporate action がある場合、生の株数は
        # 現在行の期末基準ではない。先に同じ基準へ移さないと、連続した分割・併合をすべて
        # 今回の interim action の差と誤認する。開示日当日の権利落ちは開示行の正規化と同じ
        # 契約で数える。
        previous_to_period_end = cumulative_share_unit_factor_after(
            ticker_bars,
            previous_row.disclosed_at,
            period_end,
            include_boundary_day=True,
        )
        if previous_to_period_end is None or previous_to_period_end <= 0:
            return _ShareBasis.INDETERMINATE
        previous_on_period_end_basis = previous / previous_to_period_end
        return _closer_share_basis(current / previous_on_period_end_basis, interim)

    issued_basis = classify("shares_outstanding")
    if issued_basis is not _ShareBasis.INDETERMINATE:
        return interim, issued_basis
    # AvgSh は期中平均でありgross issuedの値としては使えないが、同じ開示のper-share値と
    # どちらのsplit basisを共有するかを判定する独立anchorにはなる。確定できる場合だけ
    # classifierを補い、正規化後のcapital値は引き続きShOutFY/TrShFYから作る。
    return interim, classify("average_shares")


def _without_share_basis(summary: JQuantsFinancialSummary) -> JQuantsFinancialSummary:
    """株式基準を決められなかった行から、基準に依存する量を落とす。

    円の総額 (総資産・売上・利益) は基準に依存しないので残す。株数と per-share は
    どちらの基準か分からないまま価格と組むと時価総額が分割比だけずれるので答えない。
    時価総額依存の指標は欠測にするが、個社のモデル生成対象から銘柄を消さない。
    実績 DPS は配当側が独立に判断するため残す。
    """

    return replace(
        summary,
        cumulative_eps=None,
        forecast_eps=None,
        bps=None,
        unresolved_actual_fields=tuple(
            sorted(
                set(summary.unresolved_actual_fields)
                | ({"bps"} if summary.bps is not None else set())
            )
        ),
        dps_forecast_annual=(0.0 if summary.dps_forecast_annual == 0 else None),
        shares_outstanding=None,
        average_shares=None,
        treasury_shares=None,
    )


def _normalize_summaries_with_status(
    summaries: Sequence[JQuantsFinancialSummary],
    ticker_bars: Sequence[JQuantsAdjustmentFactorEvent | JQuantsDailyBar],
    asof_date: date,
) -> _NormalizedSummaryResult:
    """Normalize rows while preserving an explicit fail-close capital carry barrier."""

    summaries = resolve_actual_conflicts(summaries)
    has_adjustment = any(
        share_unit_factor(bar) != 1.0 for bar in ticker_bars if bar.traded_at <= asof_date
    )
    if not has_adjustment:
        return _NormalizedSummaryResult(summaries=summaries, capital_basis_barrier=None)
    normalized: list[JQuantsFinancialSummary] = []
    capital_unit_gaps: list[JQuantsFinancialSummary] = []
    basis_adjustments: list[dict[str, JsonValue]] = []
    capital_basis_barrier: _AccountingObservationKey | None = None
    for index, summary in enumerate(summaries):
        original = summary
        summary = _correct_period_end_share_basis(summary, summaries, ticker_bars, asof_date)
        if summary.shares_outstanding != original.shares_outstanding:
            basis_adjustments.append(
                {
                    "disclosure_number": original.disclosure_number,
                    "disclosed_at": original.disclosed_at.isoformat(),
                    "period_end": original.period_end.isoformat() if original.period_end else None,
                    "method": "share_count_and_per_share_basis_crosschecked",
                    "reported_issued": original.shares_outstanding,
                    "normalized_issued": summary.shares_outstanding,
                    "reported_treasury": original.treasury_shares,
                    "normalized_treasury": summary.treasury_shares,
                    "share_unit_factor": original.shares_outstanding / summary.shares_outstanding
                    if original.shares_outstanding and summary.shares_outstanding
                    else None,
                    "reported_bps": original.bps,
                    "reported_eps": original.cumulative_eps,
                    "reported_profit": original.profit,
                    "reported_average_shares": original.average_shares,
                    "reported_total_assets": original.total_assets,
                    "reported_equity_ratio": original.equity_to_asset_ratio,
                }
            )
        factors = share_unit_basis_factors_after(
            ticker_bars, summary.disclosed_at, asof_date, include_boundary_day=True
        )
        _, basis = _interim_split_basis(summaries, index, ticker_bars)
        if basis is _ShareBasis.AS_OF_PERIOD_END:
            assert summary.period_end is not None
            factors = share_unit_basis_factors_after(ticker_bars, summary.period_end, asof_date)
        if factors is None or basis is _ShareBasis.INDETERMINATE:
            masked = _without_share_basis(summary)
            normalized.append(masked)
            missing_units = tuple(
                key
                for key in ("shares_outstanding", "treasury_shares")
                if getattr(summary, key) is not None
            )
            if missing_units:
                capital_unit_gaps.append(replace(masked, unresolved_actual_fields=missing_units))
                observation_key = _accounting_observation_key(summary)
                if capital_basis_barrier is None or observation_key > capital_basis_barrier:
                    capital_basis_barrier = observation_key
            continue
        factor = factors[-1]
        if len(factors) == 1:
            normalized.append(summary)
            continue
        # Issuers may retrospectively adjust per-share amounts for an announced
        # split while still reporting the actual period-end share counts. Check
        # each per-share field against its own independent amount before using
        # the normal factor; never infer an EPS basis from BPS alone.
        issued = summary.shares_outstanding
        treasury = summary.treasury_shares
        raw_shares = issued - treasury if issued is not None and treasury is not None else None
        equity = (
            summary.total_assets * summary.equity_to_asset_ratio
            if summary.total_assets is not None and summary.equity_to_asset_ratio is not None
            else None
        )
        bps_factor = _per_share_conversion_factor(summary.bps, raw_shares, equity, factors)
        eps_factor = _per_share_conversion_factor(
            summary.cumulative_eps, summary.average_shares, summary.profit, factors
        )
        forecast_factor = _per_share_conversion_factor(
            summary.forecast_eps, raw_shares, summary.forecast_profit, factors
        )
        bps_already_adjusted = bps_factor is not None and bps_factor != factor
        eps_already_adjusted = eps_factor is not None and eps_factor != factor
        forecast_already_adjusted = forecast_factor is not None and forecast_factor != factor
        unresolved = {
            field
            for field, conversion in (("bps", bps_factor), ("cumulative_eps", eps_factor))
            if conversion is None
        }
        if (
            bps_already_adjusted
            or eps_already_adjusted
            or forecast_already_adjusted
            or None in (bps_factor, eps_factor, forecast_factor)
        ):
            basis_adjustments.append(
                {
                    "disclosure_number": summary.disclosure_number,
                    "disclosed_at": summary.disclosed_at.isoformat(),
                    "period_end": summary.period_end.isoformat() if summary.period_end else None,
                    "method": "already_adjusted_per_share_crosschecked",
                    "bps_already_adjusted": bps_already_adjusted,
                    "eps_already_adjusted": eps_already_adjusted,
                    "forecast_eps_already_adjusted": forecast_already_adjusted,
                    "bps_conversion_factor": bps_factor,
                    "eps_conversion_factor": eps_factor,
                    "forecast_eps_conversion_factor": forecast_factor,
                }
            )
        normalized.append(
            replace(
                summary,
                unresolved_actual_fields=tuple(
                    sorted(set(summary.unresolved_actual_fields) | unresolved)
                ),
                cumulative_eps=summary.cumulative_eps * eps_factor
                if summary.cumulative_eps is not None and eps_factor is not None
                else None,
                forecast_eps=summary.forecast_eps * forecast_factor
                if summary.forecast_eps is not None
                and forecast_factor is not None
                and (forecast_already_adjusted or factor == 1.0)
                else None,
                # 実績 DPS は原本のまま配当 resolver へ渡す。予想の明示 0 は残す。
                dps_forecast_annual=summary.dps_forecast_annual
                if factor == 1.0
                else (0.0 if summary.dps_forecast_annual == 0 else None),
                bps=summary.bps * bps_factor
                if summary.bps is not None and bps_factor is not None
                else None,
                shares_outstanding=(
                    summary.shares_outstanding / factor
                    if summary.shares_outstanding is not None
                    else None
                ),
                # 期中平均株式数も同じ株数単位へ換算する。
                average_shares=(
                    summary.average_shares / factor if summary.average_shares is not None else None
                ),
                # 自己株式数は発行済と同じ株数なので同じ換算を掛ける。片方だけ換算すると
                # 差である自己株控除後株式数が分割のたびに壊れる。`equity_to_asset_ratio`
                # は比率なので分割で動かず、そのまま持ち越される。
                treasury_shares=(
                    summary.treasury_shares / factor
                    if summary.treasury_shares is not None
                    else None
                ),
            )
        )
    return _NormalizedSummaryResult(
        summaries=normalized,
        capital_basis_barrier=capital_basis_barrier,
        basis_adjustments=tuple(basis_adjustments),
        capital_unit_gaps=tuple(capital_unit_gaps),
    )


def _per_share_conversion_factor(
    per_share: float | None,
    shares: float | None,
    amount: float | None,
    factors: tuple[float, ...],
) -> float | None:
    """Exclude only independently corroborated, already-reflected unit changes.

    Match known chronological share bases, not an arbitrary amount/share ratio.
    Overlapping precision bands cannot establish which basis the filing used.
    Without evidence of pre-adjustment, keep the ordinary reported-basis rule.
    """
    supported: list[float] = []
    for candidate in factors:
        if _post_split_field_is_consistent(per_share, shares, amount, candidate) and not any(
            # Cancelling actions can return to the same basis with machine rounding.
            isclose(candidate, known, rel_tol=1e-12)
            for known in supported
        ):
            supported.append(candidate)
    if len(supported) > 1:
        return None
    return factors[-1] / supported[0] if supported else factors[-1]


def _post_split_field_is_consistent(
    per_share: float | None, shares: float | None, amount: float | None, factor: float
) -> bool:
    if per_share is None or shares is None or amount is None or shares <= 0 or factor <= 0:
        return False
    return not isclose(per_share * shares, amount, rel_tol=0.10, abs_tol=1.0) and isclose(
        per_share * shares / factor, amount, rel_tol=0.02, abs_tol=1.0
    )


def _correct_period_end_share_basis(
    row: JQuantsFinancialSummary,
    summaries: Sequence[JQuantsFinancialSummary],
    bars: Sequence[JQuantsAdjustmentFactorEvent | JQuantsDailyBar],
    asof_date: date,
) -> JQuantsFinancialSummary:
    """Recognize a narrowly evidenced split between last filing and period end.

    A filing can report period-end shares before the legal effective date while
    reporting BPS on the split-adjusted basis. Require both an independent prior
    share count and an accounting-equity cross-check; no inference from a split
    date or rounded market capitalization alone.
    """
    if (
        row.period_end is None
        or row.shares_outstanding is None
        or row.treasury_shares is None
        or row.bps is None
        or row.total_assets is None
        or row.equity_to_asset_ratio is None
    ):
        return row
    earlier = [
        item
        for item in _actual_rows(summaries)
        if item.period_end is not None
        and item.period_end < row.period_end
        and item.disclosed_at < row.disclosed_at
        and item.shares_outstanding is not None
        and item.shares_outstanding > 0
    ]
    if not earlier:
        return row
    prior = max(earlier, key=_accounting_observation_key)
    actions = [
        share_unit_factor(bar)
        for bar in bars
        if prior.disclosed_at < bar.traded_at <= min(row.period_end, asof_date)
    ]
    if None in actions:
        return row
    actions = [action for action in actions if action != 1.0]
    if len(actions) != 1 or actions[0] is None:
        return row
    factor = actions[0]
    assert prior.shares_outstanding is not None
    if not isclose(row.shares_outstanding / prior.shares_outstanding, 1.0, rel_tol=0.10):
        return row
    shares = row.shares_outstanding - row.treasury_shares
    equity = row.total_assets * row.equity_to_asset_ratio
    if shares <= 0 or equity <= 0:
        return row
    raw_equity = row.bps * shares
    corrected_equity = row.bps * shares / factor
    if isclose(raw_equity, equity, rel_tol=0.10) or not isclose(
        corrected_equity, equity, rel_tol=0.02
    ):
        return row
    # The same independent split basis must also be supported by the issuer's
    # period profit, average share count, and reported EPS. Equity/BPS alone can
    # disagree for other reasons, including non-common capital claims.
    if not _post_split_field_is_consistent(
        row.cumulative_eps, row.average_shares, row.profit, factor
    ):
        return row
    average = row.average_shares / factor if row.average_shares is not None else None
    eps = row.cumulative_eps
    if eps is not None and not (
        average is not None
        and row.profit is not None
        and isclose(eps * average, row.profit, rel_tol=0.02, abs_tol=1.0)
    ):
        eps = None
    forecast_eps = row.forecast_eps
    if forecast_eps is not None and not (
        row.forecast_profit is not None
        and isclose(forecast_eps * shares / factor, row.forecast_profit, rel_tol=0.02, abs_tol=1.0)
    ):
        forecast_eps = None
    return replace(
        row,
        shares_outstanding=row.shares_outstanding / factor,
        treasury_shares=row.treasury_shares / factor,
        average_shares=average,
        cumulative_eps=eps,
        forecast_eps=forecast_eps,
    )


@dataclass(frozen=True, slots=True)
class _CapitalActionUnits:
    source: CompletedCapitalAction
    factor_to_effective_units: float | None

    def supersedes(self, period_end: date | None, issued_on_model_basis: float | None) -> bool:
        effective = self.source.effective_date
        if isinstance(
            self.source, (EdinetCompletedOrdinaryPairReport, EdinetPaidPairCorrectionBarrier)
        ):
            return period_end is None or effective >= period_end
        if (
            not isinstance(self.source, (CapitalAction, EdinetCompletedOrdinaryIssueTotalReport))
            or period_end != effective
        ):
            return period_end is None or effective > period_end
        if issued_on_model_basis is None or self.factor_to_effective_units is None:
            return True
        # Compare on the source's effective-date unit; never rescale the stored fact.
        issued = issued_on_model_basis * self.factor_to_effective_units
        # Undoing floating-point division may leave a few ULPs, not a missing share.
        return not isclose(
            issued, self.source.issued_shares, rel_tol=0.0, abs_tol=min(2 * ulp(issued), 0.25)
        )


POST_COMBINATION_SCOPE_UNOBSERVED = "post_combination_scope_unobserved"
POST_EXCHANGE_SCOPE_UNCONFIRMED = "post_exchange_consolidation_scope_unconfirmed"
POST_EXCHANGE_ATTRIBUTION_UNOBSERVED = "post_exchange_ordinary_attribution_unobserved"


def stock_exchange_boundaries(
    actions: Sequence[CompletedCapitalAction], summaries: Sequence[JQuantsFinancialSummary]
) -> tuple[date | None, date | None, str | None]:
    """Legal ordinary attribution and operating-scope evidence are distinct."""
    exchanges = tuple(a for a in actions if isinstance(a, CompletedStockExchange))
    ordinary = max((a.effective_date for a in exchanges), default=None)
    if ordinary is None:
        return None, None, None

    boundaries: list[tuple[date, str]] = []
    for identity in sorted({a.legal_event_identity for a in exchanges}):
        effective = identity[0]
        witnesses = {a.new_consolidation for a in exchanges if a.legal_event_identity == identity}
        if True in witnesses:
            boundaries.append((effective, POST_COMBINATION_SCOPE_UNOBSERVED))
            continue
        if False in witnesses:
            continue
        # A same-period actual filing can establish that the group's scope
        # changed, but not that this exchange caused it or its exact day.
        # Require post-interval observations; never infer a larger group from
        # the legal form or an unconfirmed/absent flag.
        flagged_ends = []
        for row in _actual_rows(summaries):
            if (
                row.period_start is None
                or row.period_end is None
                or not row.period_start <= effective <= row.period_end
                or statement_basis(row) != "consolidated"
                or row.document_payload is None
            ):
                continue
            payload = json.loads(row.document_payload)
            flags = [payload.get(name) for name in ("SigChgInC", "MatChgSub")]
            if any(flag is True or flag == "true" for flag in flags):
                flagged_ends.append(row.period_end)
        if flagged_ends:
            boundaries.append((min(flagged_ends), POST_COMBINATION_SCOPE_UNOBSERVED))
        else:
            boundaries.append((effective, POST_EXCHANGE_SCOPE_UNCONFIRMED))
    if not boundaries:
        return ordinary, None, None
    scope, reason = max(
        boundaries, key=lambda item: (item[0], item[1] == POST_COMBINATION_SCOPE_UNOBSERVED)
    )
    return ordinary, scope, reason


def _capital_action_units(
    actions: Sequence[CompletedCapitalAction],
    adjustment_events: Sequence[JQuantsAdjustmentFactorEvent | JQuantsDailyBar],
    as_of: date,
) -> tuple[_CapitalActionUnits, ...]:
    return tuple(
        _CapitalActionUnits(
            action,
            None
            if not isinstance(action, (CapitalAction, EdinetCompletedOrdinaryIssueTotalReport))
            else cumulative_share_unit_factor_after(
                adjustment_events, action.effective_date, as_of
            ),
        )
        for action in actions
    )


def _resolve_capital_basis(
    summaries: Sequence[JQuantsFinancialSummary],
    *,
    capital_basis_barrier: _AccountingObservationKey | None = None,
    capital_actions: Sequence[_CapitalActionUnits] = (),
    edinet: EdinetMetricRecord | None = None,
    adjustment_events: Sequence[JQuantsAdjustmentFactorEvent | JQuantsDailyBar] = (),
    as_of: date | None = None,
) -> _CapitalBasisResolution:
    """発行済と自己株式を、両方が成立する資本状態でだけ組み合わせる。

    新しい発行済株式の観測が自己株式を欠く場合、過去の自己株式数を現在値と
    組み合わせない。過去の明示0も現在の0を証明せず、取得・処分・消却などによる
    変化を欠測から判別できない。両方を再観測するまで控除後株数を答えない。
    株数をどちらも観測しない行では、既知の組をそのまま持ち越せる。

    `AvgSh` は EPS の期中平均株式数であり、発行済株式総数の代替には使わない。
    数値の一致や過去の株数との恒等式だけでは誤転記を証明できないため、報告された
    `ShOutFY`をそのまま発行済株式総数として扱う。
    """

    actual_rows = _actual_rows(summaries)
    capital_rows = (
        [row for row in actual_rows if _accounting_observation_key(row) > capital_basis_barrier]
        if capital_basis_barrier is not None
        else actual_rows
    )
    issued_row = _latest_non_null_row(capital_rows, "shares_outstanding")
    treasury_row = _latest_non_null_row(capital_rows, "treasury_shares")
    issued = issued_row.shares_outstanding if issued_row is not None else None
    treasury = treasury_row.treasury_shares if treasury_row is not None else None
    # A completed later conversion or issue invalidates a stale pair, but
    # a delta is not a new gross total and neither establishes treasury on that date.
    basis_end = issued_row.period_end if issued_row is not None else None
    later_actions = [
        action.source
        for action in capital_actions
        if action.supersedes(basis_end, issued)
        or (
            isinstance(
                action.source, (EdinetCompletedOrdinaryPairReport, EdinetPaidPairCorrectionBarrier)
            )
            and (
                treasury_row is None
                or treasury_row.period_end is None
                or action.source.effective_date >= treasury_row.period_end
            )
        )
    ]
    if later_actions:
        latest_day = max(action.effective_date for action in later_actions)
        totals = {
            a.issued_shares
            for a in later_actions
            if isinstance(a, (CapitalAction, EdinetCompletedOrdinaryIssueTotalReport))
            and a.effective_date == latest_day
        }
        issues = [a for a in later_actions if isinstance(a, EdinetCompletedOrdinaryIssueAction)]
        source: dict[str, JsonValue] | None = None
        if len(issues) == 1:
            action = issues[0]
            issue = action.issue
            source = {
                "method": issue.method,
                "source_doc_id": action.source_doc_id,
                "source_submit_datetime": action.source_submit_datetime,
                "source_archive_sha256": issue.archive_sha256,
                "source_archive_received_at_utc": issue.archive_received_at_utc.isoformat(),
                "source_element": EDINET_POST_PERIOD_ISSUE_ELEMENT,
                "source_context": issue.source_context,
                "period_start": issue.period_start.isoformat(),
                "period_end": issue.period_end.isoformat(),
                "filing_date": issue.filed_on.isoformat(),
                "paid_on": issue.paid_on.isoformat(),
                "reported_period_end_ordinary_shares": issue.period_end_ordinary_shares,
                "reported_filing_date_ordinary_shares": issue.filing_date_ordinary_shares,
                "issued_shares_delta": issue.issued_shares_delta,
                "issue_price_yen": issue.issue_price_yen,
                "gross_proceeds_yen": issue.gross_proceeds_yen,
                "reported_period_end_treasury_shares": issue.period_end_treasury_shares,
                "treasury_measurement_date": issue.period_end.isoformat()
                if issue.period_end_treasury_shares is not None
                else None,
                "read_semantics": "reported_dated_gross_and_old_treasury_not_current_net_shares",
            }
            # These are direct filing-date facts, never a sum of action deltas.
            # Do not treat their difference as a current pair in a different unit
            # or across another independent observed capital change. The dated
            # gross remains in the source, not the period-end shares field used
            # by the year-on-year share change calculation.
            no_other_action = len(later_actions) == 1
            no_share_unit_change = as_of is not None and not any(
                issue.period_end < event.traded_at <= as_of
                and (share_unit_factor(event) != 1.0 or event.ex_right_type == "3")
                for event in adjustment_events
            )
            if (
                no_other_action
                and no_share_unit_change
                and issue.period_end_treasury_shares is not None
                and issued_row is not None
                and issued_row.period_end == issue.period_end
                and issued_row.period_start == issue.period_start
                and statement_basis(issued_row) == "consolidated"
                and accounting_standard(issued_row) == "JP"
                and issued == issue.period_end_ordinary_shares
                and not any(
                    row.period_end == issue.period_end
                    and (
                        "treasury_shares" in row.unresolved_actual_fields
                        or "shares_outstanding" in row.unresolved_actual_fields
                    )
                    for row in actual_rows
                )
                and (
                    treasury_row is None
                    or (
                        treasury_row.period_end == issue.period_end
                        and treasury == issue.period_end_treasury_shares
                    )
                )
            ):
                source["shares_ex_treasury_estimate_if_unchanged"] = (
                    issue.filing_date_ordinary_shares - issue.period_end_treasury_shares
                )
        gross_reports = [
            a
            for a in later_actions
            if isinstance(a, EdinetCompletedOrdinaryIssueTotalReport)
            and a.effective_date == latest_day
        ]
        if gross_reports:
            source = {
                "method": "edinet_completed_ordinary_issue_total_dated_not_current",
                "gross_reports": [report.model_dump(mode="json") for report in gross_reports],
            }
        paid_pairs = [
            a
            for a in later_actions
            if isinstance(a, EdinetCompletedOrdinaryPairReport) and a.effective_date == latest_day
        ]
        if paid_pairs:
            totals.update(a.after_reported_allocation.issued_shares for a in paid_pairs)
            if len(paid_pairs) == 1:
                source = {
                    "method": "edinet_completed_ordinary_paid_pair_dated_not_current",
                    **paid_pairs[0].model_dump(mode="json"),
                }
        correction_barriers = [
            a
            for a in later_actions
            if isinstance(a, EdinetPaidPairCorrectionBarrier) and a.effective_date == latest_day
        ]
        if correction_barriers:
            source = {
                "method": "edinet_paid_pair_correction_unresolved",
                "correction_evidence": [
                    barrier.model_dump(mode="json") for barrier in correction_barriers
                ],
            }
        if (
            len(totals) > 1
            or len({a.after_reported_allocation.treasury_shares for a in paid_pairs}) > 1
        ):
            return _CapitalBasisResolution(
                None, treasury, None, "conflicting_capital_actions", source
            )
        return _CapitalBasisResolution(
            None,
            None if source is not None else treasury,
            None,
            "indeterminate_treasury_after_capital_action",
            source,
        )
    if issued_row is not None:
        source = _edinet_missing_treasury_source(
            edinet, issued_row, summaries, adjustment_events, as_of
        )
        if source is not None:
            return _CapitalBasisResolution(issued, 0.0, issued, None, source)
    if issued is None or treasury is None:
        return _CapitalBasisResolution(
            issued=issued,
            treasury=treasury,
            shares_ex_treasury=None,
            failure_reason=(
                "indeterminate_share_basis" if capital_basis_barrier is not None else None
            ),
        )
    if issued <= 0 or treasury < 0 or issued <= treasury:
        return _CapitalBasisResolution(
            issued=issued,
            treasury=treasury,
            shares_ex_treasury=None,
            failure_reason="invalid_issued_or_treasury_shares",
        )

    if issued_row is not None and treasury_row is not None:
        same_period_day = (
            accounting_period_identity(issued_row) == accounting_period_identity(treasury_row)
            and issued_row.disclosed_at == treasury_row.disclosed_at
        )
        if same_period_day and issued_row is not treasury_row:
            # An unknown clock can join the latest known-time cohort, but it
            # does not revive a complete pair superseded by a known correction.
            # A common witness must belong to *both* effective field cohorts.
            day_rows = [
                row
                for row in capital_rows
                if accounting_period_identity(row) == accounting_period_identity(issued_row)
                and row.disclosed_at == issued_row.disclosed_at
            ]

            def cohort(field: str) -> list[JQuantsFinancialSummary]:
                return latest_disclosure_candidates(
                    [
                        row
                        for row in day_rows
                        if getattr(row, field) is not None or field in row.unresolved_actual_fields
                    ]
                )

            issued_cohort = cohort("shares_outstanding")
            treasury_cohort = cohort("treasury_shares")
            treasury_witnesses = {id(row) for row in treasury_cohort}
            complete = [
                row
                for row in issued_cohort
                if id(row) in treasury_witnesses
                and row.shares_outstanding == issued
                and row.treasury_shares == treasury
            ]
            treasury_time = treasury_row.disclosed_time
            if complete:
                issued_row = treasury_row = complete[0]
            elif (
                treasury_time
                and all(row.disclosed_time for row in treasury_cohort)
                and any(
                    row.disclosed_time and row.disclosed_time > treasury_time
                    for row in issued_cohort
                )
            ):
                # Keep the established later-issued reason even when the
                # availability representative has an unknown clock.
                return _CapitalBasisResolution(
                    issued, treasury, None, "indeterminate_treasury_after_later_issued_observation"
                )
            elif (
                any(not row.disclosed_time for row in (*issued_cohort, *treasury_cohort))
                or issued_row.disclosed_time == treasury_time
            ):
                return _CapitalBasisResolution(
                    issued, treasury, None, "conflicting_capital_document_sources"
                )
        issued_source_key = _accounting_observation_key(issued_row)
        treasury_source_key = _accounting_observation_key(treasury_row)
        if issued_source_key != treasury_source_key:
            issued_at_treasury = treasury_row.shares_outstanding
            if issued_at_treasury is None:
                return _CapitalBasisResolution(
                    issued=issued,
                    treasury=treasury,
                    shares_ex_treasury=None,
                    failure_reason="treasury_observation_without_issued_basis",
                )
            if issued_at_treasury <= 0 or issued_at_treasury <= treasury:
                return _CapitalBasisResolution(
                    issued=issued,
                    treasury=treasury,
                    shares_ex_treasury=None,
                    failure_reason="invalid_treasury_source_capital_basis",
                )
            if _accounting_observation_key(issued_row) > _accounting_observation_key(treasury_row):
                return _CapitalBasisResolution(
                    issued=issued,
                    treasury=treasury,
                    shares_ex_treasury=None,
                    failure_reason=("indeterminate_treasury_after_later_issued_observation"),
                )

    return _CapitalBasisResolution(
        issued=issued,
        treasury=treasury,
        shares_ex_treasury=_shares_excluding_treasury(issued, treasury),
        failure_reason=None,
    )


def _edinet_missing_treasury_source(
    edinet: EdinetMetricRecord | None,
    issued_row: JQuantsFinancialSummary,
    summaries: Sequence[JQuantsFinancialSummary],
    adjustment_events: Sequence[JQuantsAdjustmentFactorEvent | JQuantsDailyBar],
    as_of: date | None,
) -> dict[str, JsonValue] | None:
    """Complete only a missing same-period issuer pair from the legal note.

    This is independent evidence at the reporting period, not a new JQ row
    or a count of today's outstanding shares. Historical book/EPS inputs do
    not use this fallback.
    """
    if (
        edinet is None
        or not isinstance(edinet.reported_ordinary_share_basis, EdinetOrdinaryShareBasis)
        or as_of is None
    ):
        return None
    basis = edinet.reported_ordinary_share_basis
    period = edinet.source_period_end
    if (
        period is None
        or not edinet.source_doc_id
        or edinet.source_period_start is None
        or edinet.source_submit_datetime is None
        or edinet.ticker != issued_row.ticker
        or edinet.document_type not in {"120", "130"}
        or issued_row.period_end != period
        or issued_row.period_start != edinet.source_period_start
        or issued_row.fiscal_period != "FY"
        or issued_row.shares_outstanding != basis.issued_shares
    ):
        return None
    try:
        filed_on = datetime.fromisoformat(edinet.source_submit_datetime).date()
    except ValueError:
        return None
    if not period <= filed_on <= as_of or issued_row.disclosed_at > as_of:
        return None
    source_period = accounting_period_identity(issued_row)
    actual_rows = _actual_rows(summaries)
    if any(
        accounting_period_identity(row) > source_period
        or (
            accounting_period_identity(row) == source_period
            and (
                row.treasury_shares is not None
                or "treasury_shares" in row.unresolved_actual_fields
                or "shares_outstanding" in row.unresolved_actual_fields
            )
        )
        for row in actual_rows
    ):
        return None
    latest_scope = latest_disclosure_candidates(
        reporting_basis_rows(
            [row for row in actual_rows if accounting_period_identity(row) == source_period]
        )
    )
    if any(
        statement_basis(row) != "nonconsolidated" or accounting_standard(row) != "JP"
        for row in latest_scope
    ):
        return None
    # A period-end count cannot be mechanically compared to a different
    # normalized share unit. Keep already-established capital action semantics
    # and do not resolve a missing later-unit observation.
    if any(
        period < item.traded_at <= as_of and share_unit_factor(item) != 1.0
        for item in adjustment_events
    ):
        return None
    # Numeric selection can choose any representative of equally ranked
    # agreeing gross counts. The raw omission and its document identity must
    # instead be established on the full effective capital cohort, including
    # nonempty raw capital fields that did not decode to numbers.
    capital_payloads: dict[int, dict[str, JsonValue] | None] = {}
    capital_candidates = []
    for row in summaries:
        if accounting_period_identity(row) != source_period:
            continue
        try:
            decoded = json.loads(row.document_payload) if row.document_payload is not None else None
        except json.JSONDecodeError:
            decoded = None
        payload = decoded if isinstance(decoded, dict) else None
        if row.shares_outstanding is not None or (
            payload is not None
            and any(payload.get(field) not in (None, "") for field in ("ShOutFY", "TrShFY"))
        ):
            capital_candidates.append(row)
            capital_payloads[id(row)] = payload
    cohort = latest_disclosure_candidates(capital_candidates)
    for row in cohort:
        payload = capital_payloads[id(row)]
        if (
            statement_basis(row) != "nonconsolidated"
            or accounting_standard(row) != "JP"
            or row.shares_outstanding != basis.issued_shares
            or row.treasury_shares is not None
            or row.disclosure_number is None
            or payload is None
            or payload.get("TrShFY") not in (None, "")
            or str(payload.get("ShOutFY")) != str(basis.issued_shares)
        ):
            return None
    if not cohort:
        return None
    # All effective candidates agree; this is a stable evidence locator, not
    # a claim that a disclosure number establishes a later revision.
    issued_row = min(
        cohort, key=lambda row: (row.disclosure_number or "", row.document_payload or "")
    )
    assert issued_row.document_payload is not None
    return {
        "method": basis.method,
        "source_doc_id": edinet.source_doc_id,
        "source_submit_datetime": edinet.source_submit_datetime,
        "source_archive_sha256": basis.archive_sha256,
        "source_context": basis.source_context,
        "source_element": (
            "jpcrp_cor:NotesRegardingIssuedSharesAndTreasurySharesTextBlock"
            if basis.method == "annual_note_no_treasury"
            else "jpcrp_cor:MajorShareholdersTextBlock"
        ),
        "period_start": edinet.source_period_start.isoformat(),
        "period_end": period.isoformat(),
        "reported_period_end_ordinary_shares": basis.issued_shares,
        "reported_filing_date_ordinary_shares": basis.reported_filing_date_shares,
        "reported_treasury_shares": basis.treasury_shares,
        "filing_date_count_basis": "reported_count_may_exclude_unreported_option_exercise",
        "jquants_disclosure_number": issued_row.disclosure_number,
        "jquants_disclosed_at": issued_row.disclosed_at.isoformat(),
        "jquants_document_payload_sha256": hashlib.sha256(
            issued_row.document_payload.encode()
        ).hexdigest(),
    }


# EDINETと短信の総資産比がこの倍率帯を外れる行は、規模差の検査で不採用にする。
# 帯内という結果だけでは同じ時点・連結範囲であるとは確定しない。
ENTITY_SCALE_TOLERANCE = 2.0

CONSOLIDATED_BASIS = "consolidated"

ENTITY_SCALE_MISMATCH = "entity_scale_mismatch"


def _edinet_passes_entity_scale_check(
    edinet: EdinetMetricRecord | None,
    total_assets: float | None,
) -> bool:
    """Apply the total-assets scale heuristic, not a proof of accounting identity.

    Positive total assets on both sides must lie within the configured ratio band.
    If either amount is unavailable, only a consolidated EDINET row is accepted.
    Passing does not establish matching dates or consolidation scope; rejection does
    not identify whether scope, timing, or another source discrepancy caused it.
    """
    if edinet is None:
        return True
    reported = edinet.total_assets
    if reported is not None and reported > 0 and total_assets is not None and total_assets > 0:
        ratio = reported / total_assets
        return 1 / ENTITY_SCALE_TOLERANCE <= ratio <= ENTITY_SCALE_TOLERANCE
    return edinet.consolidation_basis == CONSOLIDATED_BASIS


# 円経路とBPS経路を比較する許容幅。通過や不一致だけでは資本構成の原因を特定しない。
_COMMON_EQUITY_BASIS_TOLERANCE = 0.05

_EQUITY_RATIO_REPORTING_HALF_UNIT = 0.0005

_BPS_REPORTING_HALF_UNIT = 0.005


def _reported_equity_routes_overlap(
    *,
    reported_ratio: float,
    bps: float,
    shares: float,
    total_assets: float,
) -> bool:
    """Whether the EqAR and BPS routes overlap inside their published precision."""

    ratio_low = reported_ratio - _EQUITY_RATIO_REPORTING_HALF_UNIT
    ratio_high = reported_ratio + _EQUITY_RATIO_REPORTING_HALF_UNIT
    bps_ratio_low = (bps - _BPS_REPORTING_HALF_UNIT) * shares / total_assets
    bps_ratio_high = (bps + _BPS_REPORTING_HALF_UNIT) * shares / total_assets
    return max(ratio_low, bps_ratio_low) <= min(ratio_high, bps_ratio_high)


def _period_capital_basis(
    summaries: Sequence[JQuantsFinancialSummary], source: JQuantsFinancialSummary
) -> _CapitalBasisResolution:
    period = accounting_period_identity(source)
    return _resolve_capital_basis(
        [row for row in summaries if accounting_period_identity(row) == period]
    )


def _book_period_shares(
    summaries: Sequence[JQuantsFinancialSummary], row: JQuantsFinancialSummary | None
) -> float | None:
    """Use the BPS document's own ordinary-share pair unless its period contradicts it."""
    if row is None or row.period_end is None or row.period_end > row.disclosed_at:
        return None
    if row.period_start is not None and row.period_start > row.period_end:
        return None
    own = _shares_excluding_treasury(row.shares_outstanding, row.treasury_shares)
    if own is None:
        return None
    resolved = _period_capital_basis(summaries, row)
    if (
        resolved.shares_ex_treasury is None
        or resolved.issued != row.shares_outstanding
        or resolved.treasury != row.treasury_shares
    ):
        return None
    # The period check may disqualify the filing; it never supplies replacement operands.
    return own


def _reported_equity_bps_agreement(
    summaries: Sequence[JQuantsFinancialSummary], bps_row: JQuantsFinancialSummary
) -> bool | None:
    """Distinguish a valid agreement, a demonstrated difference and missing evidence."""
    period = accounting_period_identity(bps_row)
    witness = _latest_complete_row(
        [row for row in summaries if accounting_period_identity(row) == period],
        ("bps", "total_assets", "equity_to_asset_ratio", "shares_outstanding", "treasury_shares"),
    )
    if (
        witness is None
        or witness.bps is None
        or witness.total_assets is None
        or witness.total_assets <= 0
        or witness.equity_to_asset_ratio is None
        or (shares := _book_period_shares(summaries, witness)) is None
    ):
        return None
    row_yen = witness.total_assets * witness.equity_to_asset_ratio
    bps_yen = witness.bps * shares
    # The sign of the balance is separate from the evidence of ordinary/non-common
    # attribution. A negative BPS and a negative parent balance can still disagree.
    return (
        bps_yen != 0 and abs(row_yen / bps_yen - 1.0) <= _COMMON_EQUITY_BASIS_TOLERANCE
    ) or _reported_equity_routes_overlap(
        reported_ratio=witness.equity_to_asset_ratio,
        bps=witness.bps,
        shares=shares,
        total_assets=witness.total_assets,
    )


def _can_use_reported_equity(
    summaries: Sequence[JQuantsFinancialSummary],
    historical_capital: Sequence[JQuantsFinancialSummary],
    bps_row: JQuantsFinancialSummary | None,
    equity_row: JQuantsFinancialSummary,
) -> bool:
    """Prefer a valid newer independent balance; don't let older missing evidence veto it."""
    equity_period = accounting_period_identity(equity_row)
    if bps_row is None:
        return not any(
            accounting_period_identity(row) >= equity_period
            and (row.bps is not None or "bps" in row.unresolved_actual_fields)
            for row in summaries
        )
    bps_period = accounting_period_identity(bps_row)
    if equity_period < bps_period:
        return False
    if equity_period == bps_period:
        return (
            _accounting_observation_key(equity_row) >= _accounting_observation_key(bps_row)
            and bps_row.bps is not None
            and bps_row.bps > 0
            and equity_row.equity_to_asset_ratio is not None
            and equity_row.equity_to_asset_ratio > 0
            and _reported_equity_bps_agreement(historical_capital, bps_row) is True
        )
    # An actual past difference in the same reporting basis can evidence ordinary/non-common
    # attribution. Missing evidence or a different basis cannot certify OR disqualify a
    # newly reported, independently valid yen amount.
    return (
        not comparable_reporting_basis((bps_row, equity_row))
        or _reported_equity_bps_agreement(historical_capital, bps_row) is not False
    )


def _shares_excluding_treasury(
    shares_outstanding: float | None, treasury_shares: float | None
) -> float | None:
    """市場が値付けできる株式数。自己株式数が観測できない行は答えない。

    自己株式数の欠損を 0 で埋めると「自己株ゼロ」を捏造し、どれだけ過大か分からない
    時価総額が現金比率・利回り・時価総額 gate へ入る。発行済を超える自己株式数も開示の破損
    なので答えない。どちらも時価総額を null とし、時価総額依存の指標を欠測にする。
    """

    if shares_outstanding is None or shares_outstanding <= 0:
        return None
    if treasury_shares is None or treasury_shares < 0:
        return None
    remaining = shares_outstanding - treasury_shares
    return remaining if remaining > 0 else None
