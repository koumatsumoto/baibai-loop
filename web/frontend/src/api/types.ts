// Generated from the Python serving models by web/backend/src/baibai_web/contracts_export.py.
// Run `uv run python -m baibai_web.contracts_export` after changing those models;
// `tools/quality/drift/check_readmodel_contract.py` refuses a stale copy.

export interface DashboardView {
  generated_at: string
  ledger_exists: boolean
  ledger_error: string | null
  ledger_as_of: string | null
  /**
   * 市場評価の読取失敗。台帳事実は保持し、株価等の欠測だけの場合はnull。
   */
  valuation_error: string | null
  /**
   * 保有中の株数変更を照合できず、全売却報告から残高を確定できない。
   */
  holding_quantity_unresolved: boolean
  valuation_as_of: string | null
  total_capital_yen: number | null
  /**
   * 台帳上の未予約現金。売却代金は約定時にgrossで計上し、受渡済み資金や証券会社の発注可能額は表さない。
   */
  available_cash_yen: number | null
  reserved_cash_yen: number | null
  holdings_market_value_yen: number | null
  deployed_cost_yen: number | null
  unrealized_pnl_yen: number | null
  unrealized_pnl_pct: number | null
  realized_gross_pnl_yen: number | null
  cash_pct: number | null
  reserved_pct: number | null
  deployed_pct: number | null
  holdings: HoldingView[]
  reservations: ReservationView[]
  warnings: WarningView[]
  executions: ExecutionView[]
}

export interface ExecutionView {
  ticker: string
  company_name: string | null
  side: 'buy' | 'sell'
  occurred_on: string
  quantity: number
  price_yen: string
  gross_pnl_yen: number | null
  purchase_lots: PurchaseLotView[]
}

export interface HoldingView {
  ticker: string
  company_name: string | null
  sector: string
  quantity: number
  deployed_cost_yen: number
  market_price_yen: string | null
  market_price_as_of: string | null
  market_value_yen: number | null
  unrealized_pnl_yen: number | null
  unrealized_pnl_pct: number | null
}

export interface OpportunityEvidence {
  label: string
  public_url?: string | null
}

export interface OpportunityItem {
  assessment_id: string
  market: 'JP' | 'US'
  ticker: string
  company_name?: string | null
  sector?: string | null
  share_class: string
  primary_mic?: PrimaryUSVenue | null
  currency: 'JPY' | 'USD'
  as_of: string
  quote_date: string
  quote_price: string
  horizon_end: string
  conclusion: 'supported' | 'not_supported' | 'undetermined'
  report_context?: OpportunityReportContext | null
  rationale: string
  countercase: string
  revisit_when: string
  evidence: OpportunityEvidence[]
  gi_effect?: string | null
  model_assessments?: OpportunityModelAssessment[]
  scenarios: OpportunityScenario[]
  probability_kind?: 'subjective' | 'observed' | null
  probability_basis?: string | null
  expected_profit_per_share?: string | null
  expected_return?: string | null
  probability_of_gain?: string | null
  current_value_per_share?: string | null
  comparison_quote_price?: string | null
  value_discount?: string | null
  value_upside: string | null
}

export interface OpportunityModelAssessment {
  model_id: 'company_financials' | 'company_growth' | 'market_context' | 'external_assessment' | 'technical_analysis' | 'industry_trends' | 'social_trends'
  strength: -2 | -1 | 0 | 1 | 2
  confidence: 'low' | 'medium' | 'high'
  summary: string
}

export interface OpportunityReportContext {
  company_overview: string
  company_background?: string | null
  finance_and_growth: string
}

export interface OpportunityScenario {
  label: string
  terminal_value: string
  distributions: string
  probability?: string | null
  profit_per_share: string
  return_fraction: string
}

export interface OpportunityView {
  schema_version: 1
  market: 'JP' | 'US'
  status: 'ready' | 'empty'
  generation: string
  published_at: string
  items: OpportunityItem[]
}

export type PrimaryUSVenue = 'XNAS' | 'XNYS' | 'XASE' | 'ARCX' | 'BATS' | 'TXSE'

export interface PurchaseLotView {
  occurred_on: string
  price_yen: string
  quantity: string
  cost_yen: number
  converted: boolean
}

export interface ReservationView {
  reservation_id: string
  side: 'buy' | 'sell'
  ticker: string
  sector: string
  remaining_quantity: number
  price_guard_yen: string
  reserved_yen: number
  expires_at: string | null
  expiry_label: string | null
  route_label: string | null
}

export interface WarningView {
  code: string
  scope: string
  key: string
  actual_pct: number
  warning_pct: number
  overridden: boolean
}
