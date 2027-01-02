import type { StrategyView } from './types'
import { isCalendarDay, isZonedTimestamp } from '../lib/format'
import { ApiError, UnpublishedViewError } from './client'

export type StrategyExperiment = NonNullable<StrategyView['experiment']>
export type StrategyRow = StrategyExperiment['rows'][number]
export type StrategyStage = StrategyView['map'][number]

function record(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

function text(value: unknown): value is string {
  return typeof value === 'string' && value.trim().length > 0
}

function decimal(value: unknown): value is string {
  return typeof value === 'string' && /^-?\d+(?:\.\d+)?$/.test(value) && Number.isFinite(Number(value))
}

function digest(value: unknown): boolean {
  return typeof value === 'string' && /^[0-9a-f]{64}$/.test(value)
}

function oneOf(value: unknown, allowed: readonly string[]): boolean {
  return typeof value === 'string' && allowed.includes(value)
}

function nullable(value: unknown, predicate: (x: unknown) => boolean): boolean {
  return value === null || predicate(value)
}

function counts(value: unknown, keys: readonly string[]): boolean {
  return record(value) && keys.every(key => typeof value[key] === 'number' && Number.isSafeInteger(value[key]) && value[key] >= 0)
}

const STAGES = ['market', 'discovery', 'valuation', 'entry', 'hold', 'exit'] as const
const STAGE_STATUSES = ['implemented', 'manual', 'planned'] as const
const STATUSES = ['meets', 'not_meet', 'unavailable'] as const
const COHORTS = ['both', 'baseline_only', 'proposal_only', 'neither', 'unknown'] as const
const CONCLUSIONS = ['supported', 'undetermined', 'not_supported'] as const
const RESEARCH_LANES = ['alternative_financial_research', 'conditional_event_research', 'growth_research', 'input_review', 'no_current_hypothesis'] as const

function stage(value: unknown, index: number): boolean {
  return record(value) && value.id === STAGES[index] && text(value.label) && text(value.summary)
    && oneOf(value.status, STAGE_STATUSES) && Array.isArray(value.details) && value.details.every(text)
}

function proposalEntryBound(value: unknown): boolean {
  if (!record(value) || !oneOf(value.status, ['bounded', 'below_display_unit', 'unbounded', 'unavailable'])) return false
  return value.status === 'bounded'
    ? decimal(value.maximum_price) && !value.maximum_price.startsWith('-')
    : value.maximum_price === null
}

function row(value: unknown): boolean {
  return record(value) && ['assessment_id', 'ticker', 'share_class'].every(key => text(value[key]))
    && nullable(value.company_name, text) && oneOf(value.conclusion, CONCLUSIONS)
    && decimal(value.quote_price)
    && ['usual_label', 'recession_label', 'recession_unavailable_reason'].every(key => nullable(value[key], text))
    && ['usual_terminal_value', 'recession_terminal_value', 'usual_return', 'recession_return'].every(key => nullable(value[key], decimal))
    && oneOf(value.baseline_status, STATUSES) && oneOf(value.proposal_status, STATUSES)
    && oneOf(value.cohort, COHORTS)
    && proposalEntryBound(value.proposal_entry_bound)
}

function threshold(value: unknown): boolean {
  return record(value) && text(value.label) && decimal(value.usual_minimum_return)
    && nullable(value.recession_minimum_return, decimal)
}

function receipt(value: unknown): boolean {
  return record(value) && value.schema_version === 1 && oneOf(value.market, ['JP', 'US'])
    && ['published_generation', 'reviewed_collection_sha256', 'public_collection_sha256'].every(key => digest(value[key]))
    && isZonedTimestamp(value.published_at) && isZonedTimestamp(value.serving_last_modified_at)
    && counts(value, ['public_report_count', 'selected_report_count'])
}

function experiment(value: unknown): boolean {
  if (!record(value) || !record(value.source) || !record(value.cost)) return false
  const { source, cost } = value
  return oneOf(source.market, ['JP', 'US']) && isCalendarDay(source.as_of) && isCalendarDay(source.quote_date)
    && isCalendarDay(source.horizon_end) && digest(source.collection_sha256) && counts(source, ['report_count'])
    && decimal(cost.buy_fraction) && decimal(cost.sell_fraction) && threshold(value.baseline) && threshold(value.proposal)
    && text(value.change_reason) && digest(value.input_sha256) && counts(value.reference, CONCLUSIONS)
    && counts(value.counts, COHORTS) && counts(value.coverage, ['total', 'usual_bound', 'recession_bound', 'paired_decidable'])
    && Array.isArray(value.rows) && value.rows.every(row) && value.rows.length === source.report_count
}

function yenCashRow(value: unknown): boolean {
  return record(value) && digest(value.assessment_id) && text(value.ticker) && text(value.share_class)
    && nullable(value.company_name, text) && decimal(value.quote_price) && text(value.usual_label)
    && ['usual_usd_return', 'usual_neutral_yen_return', 'usual_stressed_yen_return'].every(key => decimal(value[key]))
    && nullable(value.recession_label, text) && nullable(value.recession_unavailable_reason, text)
    && ['recession_neutral_yen_return', 'recession_stressed_yen_return'].every(key => nullable(value[key], decimal))
    && (value.recession_label === null
      ? value.recession_neutral_yen_return === null && value.recession_stressed_yen_return === null && text(value.recession_unavailable_reason)
      : decimal(value.recession_neutral_yen_return) && decimal(value.recession_stressed_yen_return) && value.recession_unavailable_reason === null)
    && typeof value.neutral_cash_meets === 'boolean' && typeof value.stressed_cash_meets === 'boolean'
    && proposalEntryBound(value.neutral_entry_bound) && proposalEntryBound(value.stressed_entry_bound)
}

function yenCashComparison(value: unknown): boolean {
  if (!record(value) || !record(value.source) || !record(value.assumptions)
    || !record(value.receipt)) return false
  const { source, assumptions, receipt: sourceReceipt } = value
  const { cost } = assumptions
  if (!record(cost)) return false
  return source.market === 'US' && isCalendarDay(source.as_of) && isCalendarDay(source.quote_date)
    && isCalendarDay(source.horizon_end) && digest(source.collection_sha256) && counts(source, ['report_count'])
    && Number(source.report_count) > 0 && receipt(sourceReceipt) && sourceReceipt.market === 'US'
    && sourceReceipt.reviewed_collection_sha256 === source.collection_sha256
    && sourceReceipt.selected_report_count === source.report_count && digest(value.input_seed_sha256)
    && ['cash_annual_return', 'reference_jpy_per_usd', 'fx_cost_jpy_per_usd', 'yen_strengthening_fraction'].every(key => decimal(assumptions[key]))
    && decimal(cost.buy_fraction) && decimal(cost.sell_fraction)
    && counts(value, ['period_days', 'neutral_cash_meets', 'stressed_cash_meets']) && Number(value.period_days) > 0
    && Number(value.neutral_cash_meets) <= Number(source.report_count) && Number(value.stressed_cash_meets) <= Number(source.report_count)
    && ['cash_period_return', 'neutral_fx_ratio', 'stressed_fx_ratio'].every(key => decimal(value[key]))
    && Array.isArray(value.rows) && value.rows.length === source.report_count && value.rows.every(yenCashRow)
}

function methodCase(value: unknown): boolean {
  if (!record(value) || !record(value.reported) || !record(value.interpretation)) return false
  const { reported, interpretation } = value
  return typeof value.ticker === 'string' && /^[0-9A-Z]{4}$/.test(value.ticker) && text(value.company_name)
    && oneOf(value.prior_lane, RESEARCH_LANES) && oneOf(value.new_lane, RESEARCH_LANES)
    && typeof value.prior_finance_paths_absent === 'boolean'
    && typeof reported.source_doc_id === 'string' && /^S[0-9A-Z]{7}$/.test(reported.source_doc_id)
    && isCalendarDay(reported.period_start) && isCalendarDay(reported.period_end)
    && oneOf(reported.consolidation_basis, ['consolidated', 'non_consolidated'])
    && ['operating_cash_yen', 'capex_yen', 'cash_after_capex_yen'].every(key => Number.isSafeInteger(reported[key]))
    && decimal(reported.reported_cash_yield) && Number(reported.reported_cash_yield) > 0
    && ['cash_after_adjustments_yen', 'prior_year_cash_after_adjustments_yen'].every(key => Number.isSafeInteger(interpretation[key]))
    && ['adjustment_basis', 'decision_question', 'research_conclusion'].every(key => text(interpretation[key]))
}

function discoveryComparison(value: unknown): boolean {
  if (!record(value) || !record(value.source)) return false
  const { source } = value
  return source.market === 'JP' && isCalendarDay(source.as_of) && counts(source, ['population_count']) && Number(source.population_count) > 0
    && source.before_method === 'opportunity-discovery-v3' && source.after_method === 'opportunity-discovery-v4'
    && isZonedTimestamp(source.before_published_at) && isZonedTimestamp(source.after_published_at)
    && counts(value.counts, ['reported_cash_added', 'ordinary_added', 'nonpublic_event_overlap', 'prior_finance_paths_absent', 'lane_changed', 'changed_to_research', 'changed_to_input_review'])
    && nullable(value.research_case, methodCase) && digest(value.input_sha256)
}

const OBSERVED_LANES = ['growth_research', 'alternative_financial_research', 'input_review', 'no_current_hypothesis'] as const

function priceObservation(value: unknown): boolean {
  if (!record(value) || !record(value.source) || !record(value.coverage)) return false
  const { source, coverage } = value
  return source.market === 'JP' && source.method === 'opportunity-discovery-v3'
    && isCalendarDay(source.as_of) && isZonedTimestamp(source.selection_published_at) && isZonedTimestamp(source.first_verified_readback_at) && isZonedTimestamp(source.outcome_received_through)
    && isCalendarDay(source.first_session) && isCalendarDay(source.last_session)
    && counts(source, ['session_count', 'population_count'])
    && value.basis === 'raw_first_open_to_raw_last_close_no_share_or_rights_change' && value.dividends_excluded === true
    && counts(coverage, ['population', 'observed', 'unresolved', 'old_only_current', 'current_only_excluded'])
    && counts(coverage.unresolved_reasons, ['reported_no_trade', 'missing_primary_row', 'invalid_or_nontraded_ohlcv', 'action_or_unproved_share_unit', 'conflicting_or_invalid_primary_identity'])
    && digest(value.input_sha256) && Array.isArray(value.groups) && value.groups.length === OBSERVED_LANES.length
    && value.groups.every((group, index) => record(group) && group.lane === OBSERVED_LANES[index]
      && counts(group, ['population', 'observed', 'unresolved'])
      && (group.observed === 0 ? [group.p25, group.median, group.p75].every(rate => rate === null)
        : [group.p25, group.median, group.p75].every(decimal)))
}

function trialReview(value: unknown): boolean {
  return record(value) && digest(value.comparison_sha256)
    && ['conclusion', 'reason', 'next_action'].every(key => text(value[key]))
}

function marketPoint(value: unknown): boolean {
  return record(value) && isCalendarDay(value.observed_at) && isZonedTimestamp(value.received_at)
    && typeof value.value === 'number' && Number.isFinite(value.value)
}

function annualComparison(value: unknown, unit: string, difference: string): boolean {
  return record(value) && value.unit === unit
    && marketPoint(value.latest) && nullable(value.previous_year, marketPoint)
    && nullable(value[difference], rate => typeof rate === 'number' && Number.isFinite(rate))
}

function housingPeriod(value: unknown): boolean {
  return record(value) && counts(value, ['total_dwellings'])
    && Array.isArray(value.months) && value.months.length === 3 && value.months.every(marketPoint)
}

function housingComparison(value: unknown): boolean {
  return record(value) && value.unit === 'dwellings'
    && housingPeriod(value.latest) && nullable(value.previous_year, housingPeriod)
    && nullable(value.year_on_year_pct, rate => typeof rate === 'number' && Number.isFinite(rate))
}

const HOUSING_VOLUME_SERIES = ['national_total', 'national_condominium_ge30', 'south_kanto_condominium_ge30'] as const

function existingHousingVolume(value: unknown): boolean {
  if (!record(value) || value.source_id !== 'mlit-existing-housing-volume'
    || value.unit !== 'index_2010_average_100_seasonally_adjusted'
    || !isCalendarDay(value.published_on) || !isZonedTimestamp(value.received_at)
    || !isCalendarDay(value.latest_month) || !value.latest_month.endsWith('-01') || !text(value.source_url)
    || !digest(value.body_sha256) || !digest(value.landing_sha256)
    || !Array.isArray(value.series) || value.series.length !== HOUSING_VOLUME_SERIES.length) return false
  const month = (day: string) => Number(day.slice(0, 4)) * 12 + Number(day.slice(5, 7)) - 1
  const end = month(value.latest_month)
  const period = (points: unknown, yearOffset: number) => Array.isArray(points) && points.length === 3
    && points.every((point, index) => marketPoint(point) && record(point) && point.received_at === value.received_at
      && typeof point.value === 'number' && point.value >= 0 && isCalendarDay(point.observed_at)
      && point.observed_at.endsWith('-01') && month(point.observed_at) === end - yearOffset - 2 + index)
  return value.series.every((item, index) => record(item) && item.series_id === HOUSING_VOLUME_SERIES[index]
    && nullable(item.latest, points => period(points, 0)) && nullable(item.previous_year, points => period(points, 12))
    && nullable(item.year_on_year_pct, rate => typeof rate === 'number' && Number.isFinite(rate)
      && item.latest !== null && item.previous_year !== null))
}

const RENOVATION_ORDER_SERIES = [
  'estat-renovation-orders-housing-association-remodeling',
  'estat-renovation-orders-housing-association-repair',
  'estat-renovation-orders-nonhousing-private-remodeling',
  'estat-renovation-orders-nonhousing-private-repair',
] as const

function renovationOrders(value: unknown): boolean {
  if (!record(value) || value.unit !== 'nominal_oku_yen'
    || !isCalendarDay(value.latest_quarter) || !/-(01|04|07|10)-01$/.test(value.latest_quarter)
    || !Array.isArray(value.series) || value.series.length !== RENOVATION_ORDER_SERIES.length) return false
  const prior = String(Number(value.latest_quarter.slice(0, 4)) - 1).padStart(4, '0') + value.latest_quarter.slice(4)
  const pointAt = (point: unknown, day: string) => marketPoint(point) && record(point)
    && point.observed_at === day && typeof point.value === 'number' && point.value >= 0
  return value.series.every((item, index) => record(item) && item.series_id === RENOVATION_ORDER_SERIES[index]
    && nullable(item.latest, point => pointAt(point, value.latest_quarter as string))
    && nullable(item.previous_year, point => pointAt(point, prior))
    && nullable(item.year_on_year_pct, rate => typeof rate === 'number' && Number.isFinite(rate)
      && item.latest !== null && record(item.previous_year) && Number(item.previous_year.value) > 0))
    && value.series.some(item => record(item) && item.latest !== null)
}

function householdComparison(value: unknown, activity: unknown): boolean {
  if (!record(value) || !record(value.household) || !record(activity)
    || !isCalendarDay(value.common_base_month) || !Array.isArray(value.household.points)
    || value.household.points.length > 12 || !Array.isArray(activity.points)) return false
  const hasBase = (points: unknown[]) => points.some(point => record(point)
    && point.observed_at === value.common_base_month && typeof point.value === 'number' && point.value > 0)
  return value.household.series_id === 'estat-dashboard-cti-household-real-2025' && value.household.unit === 'index'
    && value.household.points.every(marketPoint) && hasBase(value.household.points) && hasBase(activity.points)
    && nullable(value.recent_change, change => record(change) && isCalendarDay(change.period_start) && isCalendarDay(change.period_end)
      && ['activity_pct', 'household_pct'].every(key => typeof change[key] === 'number' && Number.isFinite(change[key])))
}

const US_BANK_DELINQUENCY_SERIES = ['fred-drblacbs', 'fred-drcclacbs'] as const

function usBankDelinquency(value: unknown): boolean {
  if (!record(value) || value.unit !== 'percent' || !Array.isArray(value.series)
    || value.series.length !== US_BANK_DELINQUENCY_SERIES.length) return false
  const quarters: number[] = []
  const valid = value.series.every((item, index) => {
    if (!record(item) || item.series_id !== US_BANK_DELINQUENCY_SERIES[index]
      || !Array.isArray(item.points) || item.points.length > 8) return false
    const confirmed = item.collection_checked_at != null || item.collection_sha256 != null
    if (confirmed && (!isZonedTimestamp(item.collection_checked_at) || !digest(item.collection_sha256))) return false
    const points = item.points
    if (!points.every((point, position) => marketPoint(point) && record(point)
      && isCalendarDay(point.observed_at) && /-(01|04|07|10)-01$/.test(point.observed_at)
      && typeof point.value === 'number' && point.value >= 0 && point.value <= 100
      && (position === 0 || point.observed_at > points[position - 1].observed_at))) return false
    quarters.push(...points.map(point => Number(point.observed_at.slice(0, 4)) * 12 + Number(point.observed_at.slice(5, 7))))
    if (item.year_on_year_pp === null) return true
    const latest = points.at(-1)
    if (!record(latest) || !isCalendarDay(latest.observed_at)
      || typeof item.year_on_year_pp !== 'number' || !Number.isFinite(item.year_on_year_pp)) return false
    const prior = String(Number(latest.observed_at.slice(0, 4)) - 1).padStart(4, '0') + latest.observed_at.slice(4)
    return points.some(point => record(point) && point.observed_at === prior
      && (confirmed || point.received_at === latest.received_at))
  })
  return valid && quarters.length > 0 && Math.max(...quarters) - Math.min(...quarters) <= 21
}

function marketObservation(value: unknown): boolean {
  if (!record(value) || !isCalendarDay(value.as_of) || !digest(value.economic_sha256)
    || !Array.isArray(value.series)) return false
  const series = value.series
  const expected = [['jp.real_consumption', 'index'], ['jp.policy_rate', 'percent'], ['jp.10y', 'percent'],
    ['jp.consumer_confidence', 'pt'], ['jp.real_wage_index', 'index'], ['jp.unemployment', 'percent'], ['us.fed_funds.lower', 'percent'], ['us.fed_funds.upper', 'percent'], ['us.10y', 'percent'], ['credit.us_hy_oas', 'percent'], ['credit.us_ccc_oas', 'percent'], ['usd_jpy', 'jpy-per-usd'],
  ] as const
  if (series.length !== expected.length) return false
  return series.every((series, index) => record(series) && series.series_id === expected[index][0]
    && series.unit === expected[index][1] && Array.isArray(series.points) && series.points.length <= 12
    && series.points.every(marketPoint))
    && nullable(value.household_consumption, item => householdComparison(item, series[0]))
    && nullable(value.housing_starts, housingComparison)
    && nullable(value.existing_housing_volume, existingHousingVolume)
    && nullable(value.residential_price, item => annualComparison(item, 'nominal_index_2010_100', 'year_on_year_pct'))
    && nullable(value.new_long_term_loan_rate, item => annualComparison(item, 'annual_percent', 'year_on_year_pp'))
    && nullable(value.us_real_consumption, item => record(item) && annualComparison(item, 'real_billions_2017_usd_saar', 'year_on_year_pct')
      && isZonedTimestamp(item.collection_checked_at) && digest(item.collection_sha256))
    && (value.renovation_orders === undefined || nullable(value.renovation_orders, renovationOrders))
    && (value.us_bank_delinquency === undefined || nullable(value.us_bank_delinquency, usBankDelinquency))
}

export function parseStrategyView(value: unknown): StrategyView {
  if (!record(value) || value.schema_version !== 8
    || !nullable(value.market_observation, marketObservation) || !digest(value.generation) || !isZonedTimestamp(value.published_at)
    || !text(value.map_revision) || !text(value.objective) || !Array.isArray(value.map) || value.map.length !== STAGES.length
    || !value.map.every(stage) || !nullable(value.experiment, experiment) || !nullable(value.discovery_comparison, discoveryComparison)
    || !nullable(value.price_observation, priceObservation)
    || !record(value.reviews)
    || (value.experiment === null ? value.reviews.policy !== null : !trialReview(value.reviews.policy))
    || (value.discovery_comparison === null ? value.reviews.discovery !== null : !trialReview(value.reviews.discovery))
    || (value.price_observation === null ? value.reviews.price_observation !== null : !trialReview(value.reviews.price_observation))
    || (value.yen_cash_comparison == null ? value.reviews.yen_cash != null
      : !yenCashComparison(value.yen_cash_comparison) || !trialReview(value.reviews.yen_cash))
    || (value.experiment === null ? value.source_receipt !== null || value.input_seed_sha256 !== null
      : !receipt(value.source_receipt) || !digest(value.input_seed_sha256))) throw new TypeError('Invalid strategy view')
  // Economic conditions, decisions and cohort counts belong to the engine. The
  // browser only checks their shape before displaying the signed-source result.
  return value as unknown as StrategyView
}

export function strategyReadFailure(reason: unknown): 'unpublished' | 'unauthorized' | 'error' {
  if (reason instanceof UnpublishedViewError) return 'unpublished'
  return reason instanceof ApiError && reason.status === 401 ? 'unauthorized' : 'error'
}
