// Generated from the Python serving models by web/backend/src/baibai_web/contracts_export.py.
// Run `uv run python -m baibai_web.contracts_export` after changing those models;
// `tools/quality/drift/check_readmodel_contract.py` refuses a stale copy.

export type Cohort = 'both' | 'baseline_only' | 'proposal_only' | 'neither' | 'unknown'

export interface ComparisonCounts {
  both: number
  baseline_only: number
  proposal_only: number
  neither: number
  unknown: number
}

export interface ComparisonCoverage {
  total: number
  usual_bound: number
  recession_bound: number
  paired_decidable: number
}

export interface ComparisonRow {
  assessment_id: string
  ticker: string
  company_name: string | null
  share_class: string
  conclusion: Conclusion
  quote_price: string
  usual_label: string | null
  recession_label: string | null
  usual_terminal_value: string | null
  recession_terminal_value: string | null
  usual_return: string | null
  recession_return: string | null
  recession_unavailable_reason: string | null
  baseline_status: RuleStatus
  proposal_status: RuleStatus
  cohort: Cohort
}

export type Conclusion = 'supported' | 'undetermined' | 'not_supported'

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

export type Market = 'JP' | 'US'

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
  /**
   * 同じ基準価格と期末価格の配当抜き累計収益率（現地通貨、税・売買費用前）。
   */
  price_return_fraction: string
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

export interface ReferenceCounts {
  supported: number
  undetermined: number
  not_supported: number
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

export type RuleStatus = 'meets' | 'not_meet' | 'unavailable'

export interface StrategyComparison {
  source: StrategyScope
  cost: StrategyCost
  baseline: StrategyPolicy
  proposal: StrategyPolicy
  change_reason: string
  reference: ReferenceCounts
  counts: ComparisonCounts
  coverage: ComparisonCoverage
  rows: ComparisonRow[]
  input_sha256: string
}

/**
 * Illustrative proportional cost per side, not a recorded execution.
 */
export interface StrategyCost {
  buy_fraction: string
  sell_fraction: string
}

export interface StrategyPolicy {
  label: string
  usual_minimum_return: string
  recession_minimum_return: string | null
}

/**
 * One comparable recorded slice, not the whole market or historical backtest.
 */
export interface StrategyScope {
  market: Market
  as_of: string
  quote_date: string
  horizon_end: string
  collection_sha256: string
  report_count: number
}

/**
 * Evidence of a fixed reviewed collection and its serving readback.
 *
 * The publication timestamp is for the collection, not first publication of
 * each assessment. Both byte digests are kept because these are distinct
 * artifacts produced by the existing opportunity owners.
 */
export interface StrategySourceReceipt {
  schema_version?: 1
  market: Market
  published_generation: string
  reviewed_collection_sha256: string
  public_collection_sha256: string
  published_at: string
  serving_last_modified_at: string
  public_report_count: number
  selected_report_count: number
}

/**
 * An investment decision stage, not an automated order or workflow step.
 */
export interface StrategyStage {
  id: 'market' | 'discovery' | 'valuation' | 'entry' | 'hold' | 'exit'
  label: string
  summary: string
  status: 'implemented' | 'manual' | 'planned'
  details: string[]
}

/**
 * The current authenticated view, without the private reduced input.
 */
export interface StrategyView {
  schema_version: 1
  map_revision: string
  objective: string
  map: StrategyStage[]
  source_receipt: StrategySourceReceipt | null
  input_seed_sha256: string | null
  experiment: StrategyComparison | null
  generation: string
  published_at: string
}

export interface WarningView {
  code: string
  scope: string
  key: string
  actual_pct: number
  warning_pct: number
  overridden: boolean
}
