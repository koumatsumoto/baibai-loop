"""Read reported US issuer cash evidence without candidate selection or valuation."""

from datetime import date

from pydantic import JsonValue, TypeAdapter, ValidationError

from baibai_engine.machine_analysis.observations.financials.sec_companyfacts import (
    SEC_SUPPLEMENTAL_CASH_CONCEPTS,
    SecIssuerUsdObservation,
    SecReportedBalanceFacts,
    SecReportedDuration,
    SecRevenueConcept,
    SecStatementComparison,
)
from baibai_engine.machine_analysis.observations.financials.sec_fiscal_observations import (
    SecIssuerFinancialObservations,
)

ISSUER_OBSERVATIONS_ADAPTER = TypeAdapter(SecIssuerFinancialObservations)
_BALANCE = TypeAdapter(SecReportedBalanceFacts)
_CASH_COMPARISONS = TypeAdapter(tuple[SecStatementComparison, ...])
_REVENUE_CONCEPT: TypeAdapter[SecRevenueConcept] = TypeAdapter(SecRevenueConcept)


CASH_PAYMENT_ROLES = (
    (
        "ppe",
        "us-gaap:PaymentsToAcquirePropertyPlantAndEquipment",
        (
            "発行体全体の営業CFから、有形固定資産の取得として報告された科目を控除。"
            "内訳は発行体の開示に従う。"
            "単独四半期への変換・年率換算はせず、FCFや分配余力を表さない。"
        ),
    ),
    (
        "productive_assets",
        "us-gaap:PaymentsToAcquireProductiveAssets",
        (
            "発行体全体の営業CFから、生産関連資産の取得として報告された一科目を控除。"
            "有形固定資産・その他の生産関連資産・ソフトウエア開発の支出と重複し得るため、"
            "原表で内訳を確認し、合算しない。"
            "総設備投資・FCF・分配余力や年率換算を表さない。"
        ),
    ),
    (
        "other_productive_assets",
        "us-gaap:PaymentsToAcquireOtherProductiveAssets",
        (
            "発行体全体の営業CFから、その他の生産関連資産の取得として報告された科目を控除。"
            "内訳と別掲科目との重複の有無は発行体のCF原表で確認する。"
            "総設備投資・FCF・分配余力や年率換算を表さない。"
        ),
    ),
)


def _same_companyfacts_capture(
    left: SecIssuerUsdObservation, right: SecIssuerUsdObservation
) -> bool:
    return (
        left.companyfacts_receipt_id == right.companyfacts_receipt_id
        and left.companyfacts_body_sha256 == right.companyfacts_body_sha256
        and left.companyfacts_received_at == right.companyfacts_received_at
    )


def _reported_cash_fact_amount(
    fact: object,
    period: SecReportedDuration,
    *,
    source: SecIssuerUsdObservation,
    concept: str,
) -> int | None:
    if (
        not isinstance(fact, SecIssuerUsdObservation)
        or fact.concept != concept
        or (fact.period_start, fact.period_end) != (period.start, period.end)
        or not _same_companyfacts_capture(fact, source)
        or fact.filing != source.filing
        or not fact.amount.is_finite()
        or fact.amount != fact.amount.to_integral_value()
    ):
        return None
    return int(fact.amount)


def _reported_cash_amounts(
    ocf: object,
    paid: object,
    period: SecReportedDuration,
    *,
    source: SecIssuerUsdObservation,
    kind: str,
    concept: str,
    partial: bool = False,
) -> dict[str, int | None] | None:
    operating = _reported_cash_fact_amount(
        ocf, period, source=source, concept="us-gaap:NetCashProvidedByUsedInOperatingActivities"
    )
    acquisition = _reported_cash_fact_amount(paid, period, source=source, concept=concept)
    if acquisition is not None and acquisition < 0:
        acquisition = None
    if not partial and (operating is None or acquisition is None):
        return None
    return {
        "operating_cash_flow": operating,
        f"capex_{kind}_reported": acquisition,
        f"operating_cash_flow_after_{kind}": (
            operating - acquisition if operating is not None and acquisition is not None else None
        ),
    }


def _software_development_cash_facts(
    comparisons: tuple[SecStatementComparison, ...],
    *,
    issuer_cik: str,
    accession: str,
    report_end: date,
) -> dict[str, object] | None:
    """Keep the directly reported investing outlay, not a third partial FCF subtotal."""
    rows = [r for r in comparisons if r.metric == "software_development_cash_paid"]
    if len(rows) != 1:
        return None
    row = rows[0]
    if row.current_period.end != report_end:
        return None
    concept = "us-gaap:PaymentsToDevelopSoftware"
    source: SecIssuerUsdObservation | None = None
    facts: dict[str, object] = {}
    for label, fact, period in (
        ("current", row.current, row.current_period),
        ("prior", row.prior, row.prior_period),
    ):
        if (
            not isinstance(fact, SecIssuerUsdObservation)
            or not fact.companyfacts_receipt_id
            or (fact.filing.issuer_cik, fact.filing.accession) != (issuer_cik, accession)
            or row.basis != ("annual" if fact.filing.form == "10-K" else "year_to_date")
            or (label == "prior" and period.end >= row.current_period.start)
        ):
            continue
        amount = _reported_cash_fact_amount(fact, period, source=source or fact, concept=concept)
        if amount is None or amount < 0:
            continue
        source = source or fact
        facts[label] = {
            "period_start": period.start.isoformat(),
            "period_end": period.end.isoformat(),
            "amount_usd": amount,
            "fact_paths": list(fact.fact_paths),
        }
    if source is None:
        return None
    return {
        "source_doc_id": accession,
        "issuer_cik": issuer_cik,
        "period_kind": row.basis,
        "scope": source.scope,
        "amount_unit": source.unit,
        "source_concept": concept,
        "companyfacts_receipt_id": source.companyfacts_receipt_id,
        "companyfacts_body_sha256": source.companyfacts_body_sha256,
        "companyfacts_received_at": source.companyfacts_received_at.isoformat(),
        **facts,
        "interpretation": (
            "明示されたソフトウエア開発の現金支出。設備取得・その他の生産関連資産との"
            "重複、維持投資・成長投資の区別は原表で確認する。資産計上額や株式報酬を"
            "現金支出にせず、他科目との合算・FCF・分配余力は推定しない。"
        ),
    }


def reported_cash_issuer(
    payload: dict[str, JsonValue],
) -> SecIssuerFinancialObservations | None:
    if payload.get("source") != "sec_edgar" or payload.get("market") != "US":
        return None
    try:
        issuer = ISSUER_OBSERVATIONS_ADAPTER.validate_python(payload.get("issuer_observations"))
    except ValidationError:
        # 補足を作れなくても、固定済みの観測自体は読めるようにする。
        return None
    return issuer if issuer.issuer_cik == payload.get("issuer_cik") else None


def reported_issuer_cash_notes(payload: dict[str, JsonValue]) -> dict[str, object]:
    """同じSEC原表の通期・期首累計で報告科目を補足する。合算しない。"""
    issuer = reported_cash_issuer(payload)
    return _reported_issuer_cash_notes(issuer) if issuer is not None else {}


def reported_cash_payment_note(
    comparisons: tuple[SecStatementComparison, ...],
    *,
    issuer_cik: str,
    accession: str,
    report_end: date,
    kind: str,
    concept: str,
    interpretation: str,
    partial: bool = False,
    source: SecIssuerUsdObservation | None = None,
) -> dict[str, object] | None:
    """Reuse a single filing/period binding for selected, preceding, and partial cash notes."""
    flows = [
        row for row in comparisons if row.metric in ("operating_cash_flow", f"{kind}_cash_paid")
    ]
    if len(flows) != 2:
        return None
    rows: dict[str, SecStatementComparison] = {row.metric: row for row in flows}
    cash, paid = rows.get("operating_cash_flow"), rows.get(f"{kind}_cash_paid")
    if cash is None or paid is None or cash.basis != paid.basis:
        return None
    period = cash.current_period
    if source is None and isinstance(cash.current, SecIssuerUsdObservation):
        source = cash.current
    if (
        paid.current_period != period
        or period.end != report_end
        or source is None
        or not source.companyfacts_receipt_id
        or (source.filing.issuer_cik, source.filing.accession) != (issuer_cik, accession)
        or cash.basis != ("annual" if source.filing.form == "10-K" else "year_to_date")
    ):
        return None
    current = _reported_cash_amounts(
        cash.current,
        paid.current,
        period,
        source=source,
        kind=kind,
        concept=concept,
        partial=partial,
    )
    if current is None:
        return None
    result: dict[str, object] = {
        "source_doc_id": accession,
        "issuer_cik": issuer_cik,
        "period_kind": cash.basis,
        "period_start": period.start.isoformat(),
        "period_end": period.end.isoformat(),
        "scope": source.scope,
        "amount_unit": source.unit,
        **current,
        "interpretation": interpretation,
    }
    prior_period = cash.prior_period
    prior: dict[str, int | None] | None = None
    if prior_period == paid.prior_period and prior_period.end < period.start:
        prior = _reported_cash_amounts(
            cash.prior,
            paid.prior,
            prior_period,
            source=source,
            kind=kind,
            concept=concept,
            partial=partial,
        )
        if prior is not None:
            result["prior"] = {
                "period_start": prior_period.start.isoformat(),
                "period_end": prior_period.end.isoformat(),
                **prior,
            }
    continuing_rows = [
        row for row in comparisons if row.metric == "operating_cash_flow_continuing_operations"
    ]
    if len(continuing_rows) == 1:
        (continuing,) = continuing_rows
        if (continuing.basis, continuing.current_period, continuing.prior_period) == (
            cash.basis,
            cash.current_period,
            cash.prior_period,
        ):
            different = []
            for label, reported, fact, span in (
                ("当期", current, continuing.current, period),
                ("比較期", prior, continuing.prior, prior_period),
            ):
                total = reported["operating_cash_flow"] if reported is not None else None
                amount = _reported_cash_fact_amount(
                    fact,
                    span,
                    source=source,
                    concept="us-gaap:NetCashProvidedByUsedInOperatingActivitiesContinuingOperations",
                )
                if total is not None and amount is not None and total != amount:
                    different.append(label)
            if different:
                result["interpretation"] = (
                    interpretation
                    + f"{'・'.join(different)}の発行体全体の営業CFと継続事業の営業CFは"
                    "報告額が異なる。"
                    "設備取得・売上と継続事業の範囲の一致は未確認であり、"
                    "継続事業の設備取得後CFや対売上比とみなさない。"
                )
    return result


def _reported_period_cash_notes(
    comparisons: tuple[SecStatementComparison, ...],
    *,
    issuer_cik: str,
    accession: str,
    report_end: date,
) -> dict[str, object]:
    """One reported duration's cash facts, never mixed with another filing."""
    notes: dict[str, object] = {}
    for kind, concept, interpretation in CASH_PAYMENT_ROLES:
        if data := reported_cash_payment_note(
            comparisons,
            issuer_cik=issuer_cik,
            accession=accession,
            report_end=report_end,
            kind=kind,
            concept=concept,
            interpretation=interpretation,
        ):
            notes[f"reported_cash_after_{kind}"] = data
    if software := _software_development_cash_facts(
        comparisons, issuer_cik=issuer_cik, accession=accession, report_end=report_end
    ):
        notes["reported_software_development_cash_facts"] = software
    return notes


def reported_balance_facts(issuer: SecIssuerFinancialObservations) -> dict[str, object] | None:
    """Expose the same pinned report-end evidence, not a debt or cash calculation."""
    balance = issuer.reported_balance_facts
    if (
        balance is None
        or balance.measurement_date != issuer.periodic_period_end
        or (balance.filing.issuer_cik, balance.filing.accession)
        != (issuer.issuer_cik, issuer.periodic_accession)
        or (
            balance.publicly_observed_by.issuer_cik,
            balance.publicly_observed_by.accession,
            balance.publicly_observed_by.report_end,
        )
        != (issuer.issuer_cik, issuer.periodic_accession, issuer.periodic_period_end)
        or not balance.companyfacts_receipt_id
        or len({row.concept for row in balance.facts}) != len(balance.facts)
        or not balance.facts
        or any(not row.amount_is_valid or not row.fact_paths for row in balance.facts)
    ):
        return None
    return {
        **_BALANCE.dump_python(balance, mode="json"),
        "interpretation": (
            "同じ提出書・報告日の発行体全体の原値だけ。未確認はゼロではない。"
            "流動区分の債務・CP・長期債務の流動部・リースの包含関係、"
            "その他の短期資金、担保・資金使途・満期は原表で確認。"
            "償還可能な非支配持分の帳簿額は債務や契約上の清算額と同一視しない。"
            "総債務、純現金、利用可能現金、普通株主への分配余力は推定しない。"
            + (
                "流動区分の売却可能債券は満期が1年超の場合もあり、現金や余剰資金とはみなさない。"
                if any(
                    row.concept == "us-gaap:AvailableForSaleSecuritiesDebtSecuritiesCurrent"
                    for row in balance.facts
                )
                else ""
            )
            + (
                "非流動の支払債務（notes payable）は流動分を含まない。"
                "額面・転換条件と他の債務との重複を原表で確認。"
                if any(row.concept == "us-gaap:LongTermNotesPayable" for row in balance.facts)
                else ""
            )
            + (
                "通常の非支配持分が報告されているため、帰属先と資金移動制約の確認までは"
                "連結CFと現預金を普通株主に全額帰属させない。"
                "非支配株主への配当実支払は帰属割合ではない。"
                if any(
                    row.concept == "us-gaap:MinorityInterest" and row.amount != 0
                    for row in balance.facts
                )
                else ""
            )
        ),
    }


def _latest_quarter_source(
    issuer: SecIssuerFinancialObservations,
) -> SecIssuerUsdObservation | None:
    if not isinstance(issuer.periodic, tuple):
        return None
    return next(
        (
            row.current
            for row in issuer.periodic
            if isinstance(row.current, SecIssuerUsdObservation)
            and row.current.filing.form in {"10-Q", "10-Q/A"}
            and (
                row.current.filing.issuer_cik,
                row.current.filing.accession,
                row.current.period_end,
            )
            == (issuer.issuer_cik, issuer.periodic_accession, issuer.periodic_period_end)
            and (row.current.period_start, row.current.period_end)
            == (row.current_period.start, row.current_period.end)
            and row.current.companyfacts_receipt_id
        ),
        None,
    )


def preceding_annual_scope(
    issuer: SecIssuerFinancialObservations,
) -> tuple[tuple[SecStatementComparison, ...], str, date] | None:
    annual = issuer.preceding_annual_cash
    if not annual or not isinstance(issuer.periodic, tuple):
        return None
    ytd = {
        row.current_period
        for row in issuer.periodic
        if row.basis == "year_to_date" and row.current_period.end == issuer.periodic_period_end
    }
    if len(ytd) != 1:
        return None
    (latest_ytd,) = ytd
    report_end = annual[0].current_period.end
    if (latest_ytd.start - report_end).days != 1:
        return None

    source: SecIssuerUsdObservation | None = None
    for row in annual:
        if row.basis != "annual" or row.current_period.end != report_end:
            return None
        for fact, period in ((row.current, row.current_period), (row.prior, row.prior_period)):
            if not isinstance(fact, SecIssuerUsdObservation):
                continue
            witness = fact.publicly_observed_by
            if (
                fact.filing.issuer_cik != issuer.issuer_cik
                or fact.filing.form != "10-K"
                or fact.filing.accession == issuer.periodic_accession
                or (fact.period_start, fact.period_end) != (period.start, period.end)
                or not fact.companyfacts_receipt_id
                or witness is None
                or (witness.issuer_cik, witness.accession, witness.report_end)
                != (issuer.issuer_cik, fact.filing.accession, report_end)
                or (
                    source is not None
                    and (
                        source.filing != fact.filing or not _same_companyfacts_capture(fact, source)
                    )
                )
            ):
                return None
            source = source or fact
    latest_source = _latest_quarter_source(issuer)
    if source is None or (
        latest_source is not None and not _same_companyfacts_capture(source, latest_source)
    ):
        return None
    return annual, source.filing.accession, report_end


def _reported_issuer_cash_notes(issuer: SecIssuerFinancialObservations) -> dict[str, object]:
    if (
        not isinstance(issuer.periodic, tuple)
        or not issuer.periodic_accession
        or issuer.periodic_period_end is None
    ):
        return {}
    notes = _reported_period_cash_notes(
        issuer.periodic,
        issuer_cik=issuer.issuer_cik,
        accession=issuer.periodic_accession,
        report_end=issuer.periodic_period_end,
    )
    if balance := reported_balance_facts(issuer):
        notes["reported_balance_facts"] = balance
    if preceding := preceding_annual_scope(issuer):
        annual, accession, report_end = preceding
        earlier = _reported_period_cash_notes(
            annual, issuer_cik=issuer.issuer_cik, accession=accession, report_end=report_end
        )
        if earlier:
            notes["reported_preceding_annual_cash"] = earlier
    return notes


def reported_cash_source(source: SecIssuerUsdObservation) -> dict[str, object]:
    return {
        "companyfacts_receipt_id": source.companyfacts_receipt_id,
        "companyfacts_body_sha256": source.companyfacts_body_sha256,
        "companyfacts_received_at": source.companyfacts_received_at.isoformat(),
        "filing_accepted_at": source.filing.accepted_at.isoformat(),
        **(
            {
                "public_index_observed_at": source.publicly_observed_by.observed_at.isoformat(),
                "public_index_receipt_id": source.publicly_observed_by.receipt_id,
            }
            if source.publicly_observed_by is not None
            else {}
        ),
    }


def reported_latest_ytd(issuer: SecIssuerFinancialObservations) -> dict[str, object] | None:
    """Current cumulative raw facts, independent of preceding annual cash generation."""
    if (
        not isinstance(issuer.periodic, tuple)
        or issuer.periodic_period_end is None
        or (source := _latest_quarter_source(issuer)) is None
    ):
        return None
    kind, concept, interpretation = CASH_PAYMENT_ROLES[0]
    note = reported_cash_payment_note(
        issuer.periodic,
        issuer_cik=issuer.issuer_cik,
        accession=source.filing.accession,
        report_end=issuer.periodic_period_end,
        kind=kind,
        concept=concept,
        interpretation=interpretation,
        partial=True,
        source=source,
    )
    if note is None:
        return None
    cash = next(row for row in issuer.periodic if row.metric == "operating_cash_flow")
    supplemental = reported_supplemental_cash_facts(
        issuer.periodic, cash=cash, source=source, role="selected_year_to_date"
    )
    return {
        **note,
        **reported_cash_source(source),
        **({"reported_supplemental_cash_facts": supplemental} if supplemental is not None else {}),
    }


def reported_revenue(
    fact: object, period: SecReportedDuration, *, source: SecIssuerUsdObservation
) -> dict[str, object] | None:
    if not isinstance(fact, SecIssuerUsdObservation):
        return None
    try:
        concept = _REVENUE_CONCEPT.validate_python(fact.concept)
    except ValidationError:
        return None
    amount = _reported_cash_fact_amount(fact, period, source=source, concept=concept)
    if amount is None:
        return None
    return {"revenue_usd": amount, "revenue_concept": concept}


def reported_supplemental_cash_facts(
    comparisons: tuple[SecStatementComparison, ...],
    *,
    cash: SecStatementComparison,
    source: SecIssuerUsdObservation,
    role: str,
) -> dict[str, object] | None:
    """Show the already reported same-period typed rows without further arithmetic."""
    selected = []
    for metric, concept in SEC_SUPPLEMENTAL_CASH_CONCEPTS:
        rows = [row for row in comparisons if row.metric == metric]
        if len(rows) != 1:
            continue
        (row,) = rows
        if (row.basis, row.current_period, row.prior_period) != (
            cash.basis,
            cash.current_period,
            cash.prior_period,
        ):
            continue
        confirmed = [
            (fact, period)
            for fact, period in ((row.current, row.current_period), (row.prior, row.prior_period))
            if isinstance(fact, SecIssuerUsdObservation)
        ]
        if not confirmed or any(
            fact.concept != concept
            or (fact.period_start, fact.period_end) != (period.start, period.end)
            or fact.filing != source.filing
            or not _same_companyfacts_capture(fact, source)
            or not fact.amount.is_finite()
            for fact, period in confirmed
        ):
            continue
        selected.append(row)
    if not selected:
        return None
    return {
        "source_role": role,
        "rows": _CASH_COMPARISONS.dump_python(tuple(selected), mode="json"),
    }
