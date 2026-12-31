"""Exact source-qualified currency witnesses shared by the JP financial and growth models."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime
from typing import Literal

from baibai_engine.machine_analysis.models.company_financials.metrics.periods import (
    _latest_complete_row,
)
from baibai_engine.machine_analysis.observations.financials.edinet_models import (
    EdinetCashCurrencyContrast,
    EdinetMetricRecord,
)
from baibai_engine.machine_analysis.observations.financials.financial_documents import (
    accounting_standard,
    statement_basis,
)
from baibai_engine.machine_analysis.observations.financials.jquants_models import (
    JQuantsFinancialSummary,
)

type CashUnit = Literal["USD", "JPY"]
type CashField = Literal["cfo", "cash_eq"]


@dataclass(frozen=True, slots=True)
class CashCurrencyBasis:
    record: EdinetMetricRecord
    contrast: EdinetCashCurrencyContrast
    interim: JQuantsFinancialSummary | None
    prior: JQuantsFinancialSummary | None
    interim_unit: CashUnit | None
    prior_unit: CashUnit | None

    @staticmethod
    def _same_source(row: JQuantsFinancialSummary, witness: JQuantsFinancialSummary | None) -> bool:
        return witness is not None and (
            row.ticker,
            row.disclosure_number,
            row.disclosed_at,
            row.disclosed_time,
            row.document_type,
            row.period_start,
            row.period_end,
            row.fiscal_year_end,
        ) == (
            witness.ticker,
            witness.disclosure_number,
            witness.disclosed_at,
            witness.disclosed_time,
            witness.document_type,
            witness.period_start,
            witness.period_end,
            witness.fiscal_year_end,
        )

    def known_unit(self, row: JQuantsFinancialSummary, field: CashField) -> CashUnit | None:
        for witness, unit in ((self.interim, self.interim_unit), (self.prior, self.prior_unit)):
            if (
                witness is not None
                and self._same_source(row, witness)
                and getattr(row, field) == getattr(witness, field)
            ):
                return unit
        return None

    def not_proven_yen(self, row: JQuantsFinancialSummary | None, field: CashField = "cfo") -> bool:
        if row is None or getattr(row, field) is None:
            return False
        unit = self.known_unit(row, field)
        if unit is not None:
            return unit != "JPY"
        # A missing witness in the other fiscal year cannot undo this year's evidence.
        # Exact JPY observations remain usable; unwitnessed periods are not classified.
        fiscal_year = (row.period_start, row.fiscal_year_end)
        return bool(
            row.ticker == self.record.ticker
            and accounting_standard(row) == "IFRS"
            and statement_basis(row) == "consolidated"
            and (
                (
                    self.interim_unit is not None
                    and fiscal_year
                    == (self.record.source_period_start, self.record.source_period_end)
                )
                or (
                    self.prior_unit is not None
                    and fiscal_year
                    == (self.contrast.prior_fiscal_start, self.contrast.prior_fiscal_end)
                )
            )
            and row.period_start is not None
            and row.period_end is not None
            and row.fiscal_year_end is not None
            and row.period_start <= row.period_end <= min(row.fiscal_year_end, row.disclosed_at)
        )

    def unqualified_cfo_unit(
        self, row: JQuantsFinancialSummary
    ) -> Literal["USD", "unconfirmed"] | None:
        if not self.not_proven_yen(row):
            return None
        return "USD" if self.known_unit(row, "cfo") == "USD" else "unconfirmed"


def select_cash_currency_basis(
    summaries: Sequence[JQuantsFinancialSummary],
    edinet: EdinetMetricRecord | None,
) -> CashCurrencyBasis | None:
    """Resolve effective exact JQ amounts against retained two-currency EDINET cells."""
    if (
        edinet is None
        or edinet.reported_cash_currency_contrast is None
        or edinet.source_period_start is None
        or edinet.source_period_end is None
        or edinet.source_submit_datetime is None
    ):
        return None
    contrast = edinet.reported_cash_currency_contrast
    start, end = edinet.source_period_start, edinet.source_period_end
    submitted = datetime.fromisoformat(edinet.source_submit_datetime).date()

    def same_reporting_basis(row: JQuantsFinancialSummary) -> bool:
        return (
            row.ticker == edinet.ticker
            and accounting_standard(row) == "IFRS"
            and statement_basis(row) == "consolidated"
        )

    def selected_pair(
        period_start: date, period_end: date, fy_end: date
    ) -> JQuantsFinancialSummary | None:
        row = _latest_complete_row(
            [
                r
                for r in summaries
                if (r.period_start, r.period_end, r.fiscal_year_end)
                == (period_start, period_end, fy_end)
            ],
            ("cfo", "cash_eq"),
        )
        return (
            row
            if (
                row is not None
                and same_reporting_basis(row)
                and row.disclosure_number is not None
                and row.disclosed_at <= submitted
            )
            else None
        )

    interim = selected_pair(start, contrast.interim_end, end)
    prior = selected_pair(
        contrast.prior_fiscal_start, contrast.prior_fiscal_end, contrast.prior_fiscal_end
    )

    def matched_unit(
        row: JQuantsFinancialSummary | None,
        period_type: str,
        usd: tuple[int, int],
        jpy: tuple[int, int],
    ) -> Literal["USD", "JPY"] | None:
        if row is None or row.fiscal_period != period_type:
            return None
        if row.cfo == usd[0] and row.cash_eq == usd[1]:
            return "USD"
        if row.cfo == jpy[0] and row.cash_eq == jpy[1]:
            return "JPY"
        return None

    interim_unit = matched_unit(
        interim,
        "2Q",
        (contrast.interim_cfo_usd, contrast.interim_cash_eq_usd),
        (contrast.interim_cfo_jpy, contrast.interim_cash_eq_jpy),
    )
    prior_unit = matched_unit(
        prior,
        "FY",
        (contrast.prior_fy_cfo_usd, contrast.prior_fy_cash_eq_usd),
        (contrast.prior_fy_cfo_jpy, contrast.prior_fy_cash_eq_jpy),
    )
    if "USD" not in (interim_unit, prior_unit):
        return None

    return CashCurrencyBasis(edinet, contrast, interim, prior, interim_unit, prior_unit)
