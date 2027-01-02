// Generated from the Python serving models by web/backend/src/baibai_web/contracts_export.py.
// Run `uv run python -m baibai_web.contracts_export` after changing those models;
// `tools/quality/drift/check_readmodel_contract.py` refuses a stale copy.

export interface AssessmentClaim {
  summary: string
  source_ids?: string[]
}

/**
 * The currently adopted native-record gzip row, not original HTTP bytes.
 */
export interface CapitalGoodsOrderPoint {
  observed_at: string
  value: number
  received_at: string
  adopted_payload_sha256: string
  checked_at: string | null
}

/**
 * Nominal seasonally adjusted orders; each geography has a distinct scope/unit.
 */
export interface CapitalGoodsOrderSeries {
  series_id: CapitalGoodsOrderSeriesId
  source_id: CapitalGoodsOrderSourceId
  unit: CapitalGoodsOrderUnit
  latest: CapitalGoodsOrderPoint | null
  previous_month: CapitalGoodsOrderPoint | null
  previous_year: CapitalGoodsOrderPoint | null
  month_on_month_pct: number | null
  year_on_year_pct: number | null
}

export type CapitalGoodsOrderSeriesId = 'jp.machinery_orders' | 'us.core_capex_orders'

export type CapitalGoodsOrderSourceId = 'estat-machinery-orders-core' | 'fred-neworder'

export type CapitalGoodsOrderUnit = 'jpy-million' | 'usd-million'

export type Cohort = 'both' | 'baseline_only' | 'proposal_only' | 'neither' | 'unknown'

/**
 * Compare the same retained loan observation month; never subtract another month.
 */
export interface CommonLoanRates {
  unit: 'annual_percent'
  new_long_term: MarketPoint
  stock_long_term: MarketPoint
  stock_short_term: MarketPoint | null
  new_minus_stock_long_pp: number
}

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
  proposal_entry_bound: ProposalEntryBound
}

export type Conclusion = 'supported' | 'undetermined' | 'not_supported'

/**
 * Change in the same complete three calendar months versus the preceding three.
 */
export interface ConsumptionWindowChange {
  period_start: string
  period_end: string
  activity_pct: number
  household_pct: number
}

/**
 * Actual retained loan rates or survey net responses, not issuer credit costs.
 */
export interface CreditConditionSeries {
  series_id: CreditConditionSeriesId
  unit: 'annual_percent' | 'percentage_points'
  latest: MarketPoint | null
  comparison: MarketPoint | null
  comparison_months: 3 | 12
  change_pp: number | null
  collection_checked_at: string | null
  collection_sha256: string | null
}

export type CreditConditionSeriesId = 'boj-stock-short-loan-rate' | 'boj-stock-long-loan-rate' | 'boj-tankan-sme-funding-position' | 'boj-tankan-sme-lending-attitude' | 'fred-drtscilm'

/**
 * Existing bank pricing and availability observations, never an investment signal.
 */
export interface CreditConditions {
  series: CreditConditionSeries[]
  common_loan_rates: CommonLoanRates | null
}

export type Currency = 'JPY' | 'USD'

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

export type Digest = string

export interface DiscoveryMethodCaseResult {
  ticker: string
  company_name: string
  reported: ReportedAnnualCashView
  interpretation: HistoricalCashSensitivity
  prior_lane: ResearchLane
  new_lane: ResearchLane
  prior_finance_paths_absent: boolean
}

export interface DiscoveryMethodComparison {
  source: DiscoveryMethodViewScope
  counts: DiscoveryMethodCounts
  research_case: DiscoveryMethodCaseResult | null
  input_sha256: string
}

export interface DiscoveryMethodCounts {
  reported_cash_added: number
  ordinary_added: number
  nonpublic_event_overlap: number
  prior_finance_paths_absent: number
  lane_changed: number
  changed_to_research: number
  changed_to_input_review: number
}

export interface DiscoveryMethodViewScope {
  market: 'JP'
  as_of: string
  population_count: number
  before_method: 'opportunity-discovery-v3'
  after_method: 'opportunity-discovery-v4'
  before_published_at: string
  after_published_at: string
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

export type ExistingHousingSeriesId = 'national_total' | 'national_condominium_ge30' | 'south_kanto_condominium_ge30'

/**
 * One retained MLIT workbook edition, never prices or newly constructed dwellings.
 */
export interface ExistingHousingVolumeComparison {
  source_id: 'mlit-existing-housing-volume'
  unit: 'index_2010_average_100_seasonally_adjusted'
  published_on: string
  received_at: string
  source_url: string
  body_sha256: string
  landing_sha256: string
  latest_month: string
  series: ExistingHousingVolumeSeries[]
}

export type ExistingHousingVolumePeriod = MarketPoint[]

/**
 * One index's same-edition three-month mean compared with a year earlier.
 */
export interface ExistingHousingVolumeSeries {
  series_id: ExistingHousingSeriesId
  latest: ExistingHousingVolumePeriod | null
  previous_year: ExistingHousingVolumePeriod | null
  year_on_year_pct: number | null
}

export interface FundBenchmark {
  name: string
  currency: string | null
  return_basis: 'price' | 'net_total_return' | 'gross_total_return' | 'total_return_unspecified' | 'unknown'
  source_ids: SourceIds
}

export interface FundBroker {
  status: 'available' | 'unavailable' | 'unverified'
  checked_on: string
  detail: string
  source_ids: string[]
}

export interface FundComparisonResult {
  units: Units
  buy_fee: string
  entry_fx_jpy_per_currency: string
  cash_annual_fraction: string
  cash_period_return_fraction: string
  scenarios: FundScenarioResult[]
}

export interface FundFee {
  annual_fraction: string
  basis: string
  as_of: string | null
  source_ids: SourceIds
}

/**
 * The named index's valuation, not NAV or an intrinsic value of the fund.
 */
export interface FundIndexValuation {
  as_of: string
  pe: string | null
  pb: string | null
  basis: string
  source_ids: SourceIds
}

export interface FundItem {
  exposure_country: 'IN' | 'ID'
  market: 'JP' | 'US'
  ticker: string
  name: string
  mic: 'XTKS' | PrimaryUSVenue
  instrument_id: string
  listing_currency: Currency
  fund_currency: Currency | null
  underlying_currency: 'INR' | 'IDR' | null
  benchmark: FundBenchmark
  structure: 'physical' | 'futures' | 'synthetic' | 'mixed' | 'unknown'
  hedge: 'hedged_to_jpy' | 'hedged_other' | 'unhedged' | 'unknown'
  product_source_ids: SourceIds
  fee: FundFee | null
  broker: FundBroker
  quote: FundQuote | null
  nav: FundNav | null
  lot_size: Units | null
  index_valuation: FundIndexValuation | null
  as_of: string
  known_at: string
  horizon_end: string
  conclusion: 'supported' | 'not_supported' | 'undetermined'
  rationale: string
  countercase: string
  revisit_when: string
  risks: string[]
  assessment_id: Digest
  sources: FundSourcePublic[]
  comparison: FundComparisonResult | null
}

export interface FundNav {
  price: string
  currency: Currency
  date: string
  units: Units
  basis: string
  source_ids: SourceIds
}

export interface FundQuote {
  price: string
  currency: Currency
  date: string
  basis: 'unadjusted_close' | 'split_adjusted_close'
  daily_volume_units: number | null
  source_ids: SourceIds
}

export interface FundScenarioResult {
  label: string
  terminal_price: string
  distributions_per_unit: string
  sell_fee: string
  exit_fx_jpy_per_currency: string
  basis: string
  return_jpy_fraction: string
  profit_jpy: string
  cash_meets: boolean
}

/**
 * The checked citation date is not a source publication or raw receipt time.
 */
export interface FundSourcePublic {
  label: string
  public_url?: string | null
  id: string
  checked_on: string
  observed_on: string | null
  received_at: string | null
  sha256: Digest | null
}

export interface FundView {
  schema_version: 1
  status: 'ready' | 'empty'
  generation: Digest
  artifact_generation: Digest
  published_at: string
  items: FundItem[]
}

/**
 * A particular researcher's retrospective adjustment, not a recorded fact.
 */
export interface HistoricalCashSensitivity {
  cash_after_adjustments_yen: number
  prior_year_cash_after_adjustments_yen: number
  adjustment_basis: string
  decision_question: string
  research_conclusion: string
}

/**
 * Illustrative yen cash and proportional costs, not observed account returns.
 */
export interface HistoricalPriceCashAssumptions {
  cash_annual_return: string
  cost: StrategyCost
}

/**
 * A separate sensitivity of the same observed prices, without assumed fills.
 */
export interface HistoricalPriceCashComparison {
  input_sha256: string
  assumptions: HistoricalPriceCashAssumptions
  period_days: number
  cash_period_return: string
  minimum_price_return: string
  groups: HistoricalPriceCashGroup[]
}

export interface HistoricalPriceCashGroup {
  lane: HistoricalResearchLane
  median_cash_excess: string | null
  cash_meets_observed: number
  possible_cash_meets_population_max: number
}

export interface HistoricalPriceCoverage {
  population: number
  observed: number
  unresolved: number
  old_only_current: number
  current_only_excluded: number
  unresolved_reasons: HistoricalPriceReasons
}

export interface HistoricalPriceGroup {
  lane: HistoricalResearchLane
  population: number
  observed: number
  unresolved: number
  p25: string | null
  median: string | null
  p75: string | null
}

/**
 * Only aggregate factual price observations, without individual prices or IDs.
 */
export interface HistoricalPriceObservation {
  source: HistoricalPriceSource
  basis: 'raw_first_open_to_raw_last_close_no_share_or_rights_change'
  dividends_excluded: true
  groups: HistoricalPriceGroup[]
  coverage: HistoricalPriceCoverage
  input_sha256: string
}

/**
 * Overlapping counts of original subjects, never a sum of outcomes.
 */
export interface HistoricalPriceReasons {
  reported_no_trade: number
  missing_primary_row: number
  invalid_or_nontraded_ohlcv: number
  action_or_unproved_share_unit: number
  conflicting_or_invalid_primary_identity: number
}

/**
 * Public observation scope; publication and first verified availability differ.
 */
export interface HistoricalPriceSource {
  market: 'JP'
  method: 'opportunity-discovery-v3'
  as_of: string
  selection_published_at: string
  first_verified_readback_at: string
  first_session: string
  last_session: string
  session_count: number
  population_count: number
  outcome_received_through: string
}

export type HistoricalResearchLane = 'growth_research' | 'alternative_financial_research' | 'input_review' | 'no_current_hypothesis'

export interface HoldingView {
  ticker: string
  company_name: string | null
  sector: string
  quantity: number
  /**
   * 保有中の分割・併合または売却単位を照合できず、数量・取得額は台帳記録のみ。
   */
  quantity_unresolved?: boolean
  deployed_cost_yen: number
  market_price_yen: string | null
  market_price_as_of: string | null
  market_value_yen: number | null
  unrealized_pnl_yen: number | null
  unrealized_pnl_pct: number | null
}

/**
 * Real expenditure per household vs real aggregate activity; raw indices retain their bases.
 */
export interface HouseholdConsumptionComparison {
  household: MarketSeries
  common_base_month: string
  recent_change: ConsumptionWindowChange | null
}

/**
 * Nationwide raw new dwelling counts over the same three months in each year.
 */
export interface HousingStartsComparison {
  unit: 'dwellings'
  latest: HousingStartsPeriod
  previous_year: HousingStartsPeriod | null
  year_on_year_pct: number | null
}

/**
 * Three consecutive final monthly counts, retaining each original month and receipt.
 */
export interface HousingStartsPeriod {
  months: MarketPoint[]
  total_dwellings: number
}

export type Market = 'JP' | 'US'

/**
 * Fixed current economic store projection; not a point-in-time reconstruction.
 */
export interface MarketObservation {
  as_of: string
  economic_sha256: string
  series: MarketSeries[]
  household_consumption: HouseholdConsumptionComparison | null
  housing_starts: HousingStartsComparison | null
  existing_housing_volume: ExistingHousingVolumeComparison | null
  residential_price: ResidentialPriceComparison | null
  new_long_term_loan_rate: NewLongTermLoanRateComparison | null
  us_real_consumption: UsRealConsumptionComparison | null
  us_real_disposable_income?: UsRealDisposableIncomeComparison | null
  renovation_orders?: RenovationOrdersComparison | null
  us_bank_delinquency?: UsBankDelinquencyObservation | null
  credit_conditions?: CreditConditions | null
  capital_goods_orders?: CapitalGoodsOrderSeries[]
  wage_purchasing_power?: WagePurchasingPower | null
}

/**
 * One actual observation and its stored receipt clock, not first public availability.
 */
export interface MarketPoint {
  observed_at: string
  value: number
  received_at: string
}

/**
 * At most twelve calendar months, with actual observation days and no interpolation.
 */
export interface MarketSeries {
  series_id: MarketSeriesId
  unit: MarketSeriesUnit
  points: MarketPoint[]
}

export type MarketSeriesId = 'jp.real_consumption' | 'jp.policy_rate' | 'jp.10y' | 'estat-dashboard-cti-household-real-2025' | 'jp.consumer_confidence' | 'jp.real_wage_index' | 'jp.unemployment' | 'us.fed_funds.lower' | 'us.fed_funds.upper' | 'us.10y' | 'credit.us_hy_oas' | 'credit.us_ccc_oas' | 'usd_jpy'

export type MarketSeriesUnit = 'index' | 'percent' | 'pt' | 'jpy-per-usd'

/**
 * BOJ weighted average annual rate of new long-term loans, not issuer debt costs.
 */
export interface NewLongTermLoanRateComparison {
  unit: 'annual_percent'
  latest: MarketPoint
  previous_year: MarketPoint | null
  year_on_year_pp: number | null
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

/**
 * Reference buy-price ceiling for the trial at the display unit, not an order.
 */
export interface ProposalEntryBound {
  status: 'bounded' | 'below_display_unit' | 'unbounded' | 'unavailable'
  maximum_price: string | null
}

export interface PurchaseLotView {
  occurred_on: string
  price_yen: string
  quantity: string
  cost_yen: number
  converted: boolean
}

/**
 * Change between adjacent three-month means of the official real wage index.
 */
export interface RealWageWindowChange {
  period_start: string
  period_end: string
  change_pct: number
}

export interface ReferenceCounts {
  supported: number
  undetermined: number
  not_supported: number
}

/**
 * Same-quarter orders from the four retained MLIT series.
 */
export interface RenovationOrdersComparison {
  unit: 'nominal_oku_yen'
  latest_quarter: string
  series: RenovationOrdersSeries[]
}

/**
 * Quarterly nominal orders for one work and client category.
 */
export interface RenovationOrdersSeries {
  series_id: RenovationOrdersSeriesId
  latest: MarketPoint | null
  previous_year: MarketPoint | null
  year_on_year_pct: number | null
}

export type RenovationOrdersSeriesId = 'estat-renovation-orders-housing-association-remodeling' | 'estat-renovation-orders-housing-association-repair' | 'estat-renovation-orders-nonhousing-private-remodeling' | 'estat-renovation-orders-nonhousing-private-repair'

/**
 * Same-filing reported cash amounts, not ordinary-shareholder cash.
 */
export interface ReportedAnnualCashView {
  source_doc_id: string
  period_start: string
  period_end: string
  consolidation_basis: 'consolidated' | 'non_consolidated'
  operating_cash_yen: number
  capex_yen: number
  cash_after_capex_yen: number
  reported_cash_yield: string
}

export type ResearchLane = 'alternative_financial_research' | 'conditional_event_research' | 'growth_research' | 'input_review' | 'no_current_hypothesis'

export interface ReservationView {
  reservation_id: string
  side: 'buy' | 'sell'
  ticker: string
  company_name: string | null
  sector: string
  remaining_quantity: number
  price_guard_yen: string
  reserved_yen: number
  expires_at: string | null
  expiry_label: string | null
  route_label: string | null
}

/**
 * BIS nationwide nominal residential property index, not transaction volume.
 */
export interface ResidentialPriceComparison {
  unit: 'nominal_index_2010_100'
  latest: MarketPoint
  previous_year: MarketPoint | null
  year_on_year_pct: number | null
}

export type RuleStatus = 'meets' | 'not_meet' | 'unavailable'

export type SourceIds = string[]

/**
 * Only a cited source's display-safe reference, not stored private inputs.
 */
export interface StrategyAssessmentReference {
  input_id: string
  observation_as_of: string | null
  available_at: string
  status: 'ok' | 'missing' | 'failed'
  reference: string | null
}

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

/**
 * Read-only projection of a single receipted authored market judgment.
 */
export interface StrategyMarketAssessment {
  context_id: string
  as_of: string
  known_at: string
  published_at: string
  recorded_at: string
  summary: string
  changes: AssessmentClaim[]
  counter_evidence: AssessmentClaim[]
  uncertainties: AssessmentClaim[]
  implications: AssessmentClaim[]
  sources: StrategyAssessmentReference[]
}

export interface StrategyPolicy {
  label: string
  usual_minimum_return: string
  recession_minimum_return: string | null
}

/**
 * One review per result; null in a private draft before review.
 */
export interface StrategyReviews {
  policy: TrialReview | null
  discovery: TrialReview | null
  price_observation: TrialReview | null
  price_cash?: TrialReview | null
  yen_cash?: TrialReview | null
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
 * The current authenticated view, without the private reduced inputs.
 */
export interface StrategyView {
  schema_version: 8
  map_revision: string
  objective: string
  map: StrategyStage[]
  source_receipt: StrategySourceReceipt | null
  input_seed_sha256: string | null
  experiment: StrategyComparison | null
  discovery_comparison: DiscoveryMethodComparison | null
  price_observation: HistoricalPriceObservation | null
  historical_price_cash_comparison?: HistoricalPriceCashComparison | null
  yen_cash_comparison?: YenCashComparison | null
  reviews: StrategyReviews
  market_observation: MarketObservation | null
  market_assessment?: StrategyMarketAssessment | null
  generation: string
  published_at: string
}

/**
 * An authored strategy judgment. It neither chooses trades nor adopts a rule.
 */
export interface TrialReview {
  comparison_sha256: string
  conclusion: string
  reason: string
  next_action: string
}

export type Units = number

/**
 * Separate US bank business and credit card balances, not issuer or private-credit risk.
 */
export interface UsBankDelinquencyObservation {
  unit: 'percent'
  series: UsBankDelinquencySeries[]
}

/**
 * Quarter-end loan delinquency rates; year-on-year in one verified edition.
 */
export interface UsBankDelinquencySeries {
  series_id: UsBankDelinquencySeriesId
  points: MarketPoint[]
  year_on_year_pp: number | null
  collection_checked_at?: string | null
  collection_sha256?: string | null
}

export type UsBankDelinquencySeriesId = 'fred-drblacbs' | 'fred-drcclacbs'

/**
 * BEA real personal consumption, monthly chained 2017 dollar annual rate.
 */
export interface UsRealConsumptionComparison {
  unit: 'real_billions_2017_usd_saar'
  collection_checked_at: string
  collection_sha256: string
  latest: MarketPoint
  previous_year: MarketPoint | null
  year_on_year_pct: number | null
}

/**
 * BEA real disposable personal income, not median or nominal household income.
 */
export interface UsRealDisposableIncomeComparison {
  unit: 'real_billions_2017_usd_saar'
  collection_checked_at: string
  collection_sha256: string
  latest: MarketPoint
  previous_year: MarketPoint | null
  year_on_year_pct: number | null
}

/**
 * Japan's same-month official nominal and real cash earnings, not disposable income.
 */
export interface WagePurchasingPower {
  period_month: string
  nominal_latest: MarketPoint
  nominal_previous_year: MarketPoint | null
  nominal_yoy_pct: number | null
  real_latest: MarketPoint
  real_previous_year: MarketPoint | null
  real_yoy_pct: number | null
  recent_real_change: RealWageWindowChange | null
}

export interface WarningView {
  code: string
  scope: string
  key: string
  actual_pct: number
  warning_pct: number
  overridden: boolean
}

export interface WorldArea {
  area_id: string
  name: string
  kind: 'country' | 'aggregate'
  member_area_ids?: string[]
}

/**
 * Quarterly financial transactions in full currency units, never IIP stocks.
 */
export interface WorldCapitalFlow {
  area_id: string
  period_start: string
  period_end: string
  category: 'direct' | 'portfolio' | 'other'
  currency: string
  assets?: number | null
  liabilities?: number | null
  net_inflow: number | null
  reported_net?: number | null
  reported_net_basis?: 'liabilities_minus_assets' | 'assets_minus_liabilities' | null
  net_reconciliation?: 'inconsistent_reported_net' | null
  definition: string
  receipt: WorldReceipt
}

/**
 * A complete dated reference row; receipt SHA is of retained native gzip JSON.
 */
export interface WorldFxFrame {
  source_id: 'ecb-fx'
  source_url: 'https://www.ecb.europa.eu/stats/eurofxref/eurofxref-hist.zip'
  observed_at: string
  received_at: string
  checked_at: string | null
  adopted_payload_sha256: string
  jpy_per_eur: number | null
  quotes: WorldFxQuote[]
}

export interface WorldFxQuote {
  currency: string
  area_ids: string[]
  currency_per_eur: number | null
  jpy_per_currency: number | null
}

/**
 * An actual measure on its own definition. No score or national ranking.
 */
export interface WorldObservation {
  area_id: string
  metric: 'real_gdp_qoq' | 'real_gdp_yoy' | 'real_gdp_acceleration_pp' | 'real_exports_qoq' | 'real_exports_yoy' | 'real_imports_qoq' | 'real_imports_yoy' | 'real_household_consumption_qoq' | 'real_household_consumption_yoy' | 'headline_cpi_yoy' | 'policy_rate' | 'policy_rate_change_bp' | 'industrial_production_yoy' | 'manufacturing_production_yoy' | 'retail_trade_volume_yoy' | 'pmi_manufacturing' | 'pmi_services'
  period_start: string
  period_end: string
  frequency: 'quarterly' | 'monthly' | 'daily'
  unit: 'percent' | 'percentage_point' | 'basis_point' | 'index'
  value: number | null
  upper_value?: number | null
  status: 'observed' | 'missing' | 'not_supported' | 'withdrawn'
  definition: string
  receipt?: WorldReceipt | null
}

/**
 * One source's stated policy event, not an inferred implementation outcome.
 */
export interface WorldPolicyEvent {
  event_id: string
  area_id: string
  title: string
  status: 'announced' | 'effective' | 'expired' | 'implementation_reported'
  published_on: string
  effective_from?: string | null
  effective_through?: string | null
  sector: string
  scope: string
  facts?: WorldPolicyFact[]
  receipt: WorldReceipt
  next_research?: string | null
}

export interface WorldPolicyFact {
  label: string
  value: number
  unit: string
  meaning: 'upper_limit' | 'paid' | 'approved' | 'actual' | 'target' | 'statutory_rate'
}

/**
 * The exact retained original, not a reconstructed vintage or a new receipt.
 */
export interface WorldReceipt {
  source_id: string
  request_key: string
  source_url: string
  body_sha256: string
  received_at: string
  released_at?: string | null
  edition?: string | null
}

/**
 * One official monthly US TIC line, not a quarterly BOP flow or a holding.
 */
export interface WorldTicObservation {
  reporter_area_id: 'US'
  series_id: string
  source_label: string
  source_line: number
  measure: 'securities_transaction' | 'other_acquisition_adjustment' | 'adjusted_acquisition' | 'custody_liability_change' | 'bank_liability_change' | 'mixed_portfolio_inflow'
  sector: 'total' | 'private' | 'official'
  basis: 'foreign_net_us_acquisition' | 'us_net_foreign_sales' | 'net_long_term_inflow' | 'foreign_liability_increase' | 'bank_net_liability_increase' | 'net_dollar_portfolio_inflow'
  period_start: string
  period_end: string
  published_on: string
  value_usd_billion: number
  definition: string
  receipt: WorldReceipt
}

/**
 * Published monthly trade index series, not a product unit price or nominal amount.
 */
export interface WorldTradeIndex {
  reporter_area_id: 'JP'
  partner_code: 'WORLD' | 'US' | 'CN' | 'EU' | 'ASIA'
  partner_label: string
  partner_kind: 'country' | 'aggregate'
  direction: 'export' | 'import'
  period_start: string
  period_end: string
  published_on: string
  base_year: 2020
  observation_status: 'reported' | 'provisional'
  value_index: number | null
  quantity_index: number | null
  price_index: number | null
  value_yoy_percent: number | null
  quantity_yoy_percent: number | null
  price_yoy_percent: number | null
  definition: string
  receipt: WorldReceipt
}

/**
 * One official monthly principal-commodity trade observation, not company sales.
 */
export interface WorldTradeObservation {
  reporter_area_id: 'JP'
  partner_code: 'WORLD' | 'US' | 'CN' | 'KR' | 'EU' | 'ASIA' | 'ASEAN' | 'MIDDLE_EAST'
  partner_label: string
  partner_kind: 'country' | 'aggregate'
  direction: 'export' | 'import'
  commodity_id: string
  commodity_label: string
  period_start: string
  period_end: string
  published_on: string
  edition_status: 'detailed' | 'provisional' | 'fixed' | 'revised'
  value_basis: 'FOB' | 'CIF'
  value_million_jpy: number | null
  quantity: number | null
  quantity_unit: string | null
  value_yoy_percent: number | null
  quantity_yoy_percent: number | null
  definition: string
  receipt: WorldReceipt
}

export interface WorldView {
  schema_version: 1
  common_quarter: string
  capital_common_quarter: string | null
  areas: WorldArea[]
  macro: WorldObservation[]
  capital: WorldCapitalFlow[]
  policies: WorldPolicyEvent[]
  trade?: WorldTradeObservation[]
  trade_indices?: WorldTradeIndex[]
  tic?: WorldTicObservation[]
  fx?: WorldFxFrame[]
  market_observation: MarketObservation | null
  generation: string
  as_of: string
  known_at: string
  published_at: string
}

/**
 * Illustrative rates, not a forecast, observed execution or account return.
 */
export interface YenCashAssumptions {
  cost: StrategyCost
  cash_annual_return: string
  reference_jpy_per_usd: string
  fx_cost_jpy_per_usd: string
  yen_strengthening_fraction: string
}

export interface YenCashComparison {
  source: StrategyScope
  receipt: StrategySourceReceipt
  input_seed_sha256: string
  assumptions: YenCashAssumptions
  period_days: number
  cash_period_return: string
  neutral_fx_ratio: string
  stressed_fx_ratio: string
  neutral_cash_meets: number
  stressed_cash_meets: number
  rows: YenCashRow[]
}

export interface YenCashRow {
  assessment_id: string
  ticker: string
  company_name: string | null
  share_class: string
  quote_price: string
  usual_label: string
  recession_label: string | null
  usual_usd_return: string
  usual_neutral_yen_return: string
  usual_stressed_yen_return: string
  recession_neutral_yen_return: string | null
  recession_stressed_yen_return: string | null
  recession_unavailable_reason: string | null
  neutral_cash_meets: boolean
  stressed_cash_meets: boolean
  neutral_entry_bound: ProposalEntryBound
  stressed_entry_bound: ProposalEntryBound
}
