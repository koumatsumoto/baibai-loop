"""Source-bound cash-tax and financing-income facts, not adjusted cash flow."""

from typing import Literal

from pydantic import ConfigDict, field_validator
from pydantic.dataclasses import dataclass

from baibai_engine.machine_analysis.observations.scalars import ObservedFloat

CashFlowRole = Literal[
    "operating", "investing", "financing", "operating_or_investing", "operating_or_financing"
]
CashFlowKind = Literal[
    "income_taxes_paid",
    "income_taxes_refund",
    "income_taxes_net",
    "interest_paid",
    "interest_received",
    "dividends_received",
    "interest_and_dividends_received",
    "equity_method_dividends_received",
]
CashFlowContext = Literal[
    "CurrentYearDuration",
    "CurrentYearDuration_NonConsolidatedMember",
    "InterimDuration",
    "InterimDuration_NonConsolidatedMember",
]

# Exact standard concepts observed in saved native filings. The shared JGAAP
# cash-receipt/payment concepts do not establish the statement subsection.
# Accruals, P&L adjustments and issuer extensions are deliberately not aliases.
_CONCEPTS: dict[str, tuple[CashFlowKind, CashFlowRole]] = {
    "jppfs_cor:IncomeTaxesPaidOpeCF": ("income_taxes_paid", "operating"),
    "jppfs_cor:IncomeTaxesRefundOpeCF": ("income_taxes_refund", "operating"),
    "jppfs_cor:IncomeTaxesPaidRefundOpeCF": ("income_taxes_net", "operating"),
    "jppfs_cor:InterestIncomeReceivedOpeCF": ("interest_received", "operating"),
    "jppfs_cor:InterestAndDividendsIncomeReceivedOpeCFInvCF": (
        "interest_and_dividends_received",
        "operating_or_investing",
    ),
    "jppfs_cor:InterestExpensesPaidOpeCFFinCF": ("interest_paid", "operating_or_financing"),
    "jppfs_cor:ProceedsFromDividendsIncomeFromEquityMethodAffiliateOpeCF": (
        "equity_method_dividends_received",
        "operating",
    ),
    "jpigp_cor:IncomeTaxesPaidOpeCFIFRS": ("income_taxes_paid", "operating"),
    "jpigp_cor:IncomeTaxesRefundPaidOpeCFIFRS": ("income_taxes_net", "operating"),
    "jpigp_cor:InterestReceivedOpeCFIFRS": ("interest_received", "operating"),
    "jpigp_cor:DividendsReceivedOpeCFIFRS": ("dividends_received", "operating"),
    "jpigp_cor:InterestAndDividendsReceivedOpeCFIFRS": (
        "interest_and_dividends_received",
        "operating",
    ),
    "jpigp_cor:InterestAndDividendsReceivedInvCFIFRS": (
        "interest_and_dividends_received",
        "investing",
    ),
    "jpigp_cor:InterestPaidOpeCFIFRS": ("interest_paid", "operating"),
    "jpigp_cor:InterestPaidFinCFIFRS": ("interest_paid", "financing"),
}


@dataclass(frozen=True, slots=True, config=ConfigDict(strict=True, extra="forbid"))
class EdinetReportedCashFact:
    """One source line and exact current context; amount retains the reported sign."""

    source_concept: str
    source_context: CashFlowContext
    amount_jpy: ObservedFloat

    @field_validator("source_concept")
    @classmethod
    def _standard_concept(cls, concept: str) -> str:
        if concept not in _CONCEPTS:
            raise ValueError("unsupported EDINET cash-flow source concept")
        return concept

    @property
    def role(self) -> CashFlowRole:
        return reported_cash_semantics(self.source_concept)[1]

    @property
    def kind(self) -> CashFlowKind:
        return reported_cash_semantics(self.source_concept)[0]

    def evidence_payload(self) -> dict[str, object]:
        # Role and meaning are derived from the source concept, so they cannot
        # contradict an independently persisted enum or imply additive totals.
        return {
            "source_concept": self.source_concept,
            "source_context": self.source_context,
            "amount_jpy": self.amount_jpy,
            "role": self.role,
            "kind": self.kind,
        }


def reported_cash_semantics(concept: str) -> tuple[CashFlowKind, CashFlowRole]:
    """One exact source concept owns the economic meaning in both observation and research."""
    return _CONCEPTS[concept]


def reported_cash_concepts(accounting_standard: str) -> tuple[str, ...]:
    prefix = {"Japan GAAP": "jppfs_cor:", "IFRS": "jpigp_cor:"}.get(accounting_standard)
    return tuple(concept for concept in _CONCEPTS if prefix and concept.startswith(prefix))


def canonical_cash_evidence(
    facts: tuple[EdinetReportedCashFact, ...],
) -> tuple[EdinetReportedCashFact, ...] | None:
    """One selected scope, one fact per concept; stable serialization and digest."""
    if not facts:
        return None
    if len({fact.source_context for fact in facts}) != 1 or len(
        {fact.source_concept for fact in facts}
    ) != len(facts):
        raise ValueError("EDINET cash evidence contains multiple scopes or duplicate concepts")
    if len({fact.source_concept.split(":")[0] for fact in facts}) != 1:
        raise ValueError("EDINET cash evidence contains mixed accounting standards")
    return tuple(sorted(facts, key=lambda fact: fact.source_concept))


def reported_cash_context(doc_type: str | None, basis: str | None) -> CashFlowContext | None:
    """Only current annual/interim scope already selected by the statement owner."""
    if basis not in {"consolidated", "non_consolidated"}:
        return None
    if doc_type in {"120", "130"}:
        return (
            "CurrentYearDuration"
            if basis == "consolidated"
            else "CurrentYearDuration_NonConsolidatedMember"
        )
    if doc_type in {"160", "170"}:
        return (
            "InterimDuration"
            if basis == "consolidated"
            else "InterimDuration_NonConsolidatedMember"
        )
    return None
