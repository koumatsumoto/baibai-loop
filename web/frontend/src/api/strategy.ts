import type { StrategyView } from './types'
import { isCalendarDay, isZonedTimestamp } from '../lib/format'
import { ApiError, UnpublishedViewError } from './client'
import { publicOpportunityEvidence } from './opportunities'

export type StrategyExperiment = NonNullable<StrategyView['experiment']>
export type StrategyRow = StrategyExperiment['rows'][number]
export type StrategyStage = StrategyView['map'][number]

import { counts, decimal, digest, nullable, oneOf, record, text } from './valueChecks'
import { marketObservation } from './marketObservation'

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

function historicalPriceCashComparison(value: unknown, observation: unknown): boolean {
  if (!record(value) || !record(observation) || !record(value.assumptions)
    || !record(value.assumptions.cost) || !record(observation.source)
    || !Array.isArray(observation.groups) || !Array.isArray(value.groups)) return false
  const { source, groups } = observation
  const { assumptions } = value
  return value.input_sha256 === observation.input_sha256 && digest(value.input_sha256)
    && counts(value, ['period_days'])
    && isCalendarDay(source.first_session) && isCalendarDay(source.last_session)
    && value.period_days === (Date.parse(source.last_session) - Date.parse(source.first_session)) / 86400000
    && decimal(assumptions.cash_annual_return)
    && record(assumptions.cost)
    && decimal(assumptions.cost.buy_fraction) && decimal(assumptions.cost.sell_fraction)
    && decimal(value.cash_period_return) && decimal(value.minimum_price_return)
    && value.groups.length === OBSERVED_LANES.length
    && value.groups.every((group, index) => {
      const raw = groups[index]
      if (!record(group) || !record(raw) || group.lane !== OBSERVED_LANES[index]
        || group.lane !== raw.lane || !counts(group, ['cash_meets_observed', 'possible_cash_meets_population_max'])
        || !counts(raw, ['observed', 'unresolved'])) return false
      return Number(group.cash_meets_observed) <= Number(raw.observed)
        && group.possible_cash_meets_population_max === Number(group.cash_meets_observed) + Number(raw.unresolved)
        && (raw.observed === 0 ? group.median_cash_excess === null : decimal(group.median_cash_excess))
    })
}

function trialReview(value: unknown): boolean {
  return record(value) && digest(value.comparison_sha256)
    && ['conclusion', 'reason', 'next_action'].every(key => text(value[key]))
}

const WORLD_REFERENCE = /^baibai-serving\/views\/world\.json#generation=[0-9a-f]{64}&sha256=[0-9a-f]{64}$/

function marketAssessment(value: unknown, publishedAt: string): boolean {
  if (!record(value) || !text(value.context_id) || !isCalendarDay(value.as_of)
    || !value.context_id.startsWith('market-context-assessment-' + value.as_of + '-')
    || !text(value.summary) || !isZonedTimestamp(value.known_at)
    || !isZonedTimestamp(value.published_at) || !isZonedTimestamp(value.recorded_at)
    || Date.parse(value.known_at) > Date.parse(value.published_at)
    || Date.parse(value.published_at) > Date.parse(value.recorded_at)
    || Date.parse(value.recorded_at) > Date.parse(publishedAt)
    || !Array.isArray(value.sources)) return false
  const knownAt = Date.parse(value.known_at)
  const ids = new Set<string>()
  for (const source of value.sources) {
    if (!record(source) || !text(source.input_id) || ids.has(source.input_id)
      || !nullable(source.observation_as_of, isCalendarDay) || !isZonedTimestamp(source.available_at)
      || Date.parse(source.available_at) > knownAt || !oneOf(source.status, ['ok', 'missing', 'failed'])
      || !nullable(source.reference, ref => text(ref) && (WORLD_REFERENCE.test(ref) || !!publicOpportunityEvidence(ref)))) return false
    ids.add(source.input_id)
  }
  return ['changes', 'counter_evidence', 'uncertainties', 'implications'].every(key => {
    const claims = value[key]
    return Array.isArray(claims) && claims.every(claim => record(claim) && text(claim.summary)
      && Array.isArray(claim.source_ids) && claim.source_ids.every(id => text(id) && ids.has(id)))
  })
}

export function parseStrategyView(value: unknown): StrategyView {
  if (!record(value) || value.schema_version !== 8
    || !nullable(value.market_observation, marketObservation) || !digest(value.generation) || !isZonedTimestamp(value.published_at)
    || (value.market_assessment != null && !marketAssessment(value.market_assessment, value.published_at))
    || !text(value.map_revision) || !text(value.objective) || !Array.isArray(value.map) || value.map.length !== STAGES.length
    || !value.map.every(stage) || !nullable(value.experiment, experiment) || !nullable(value.discovery_comparison, discoveryComparison)
    || !nullable(value.price_observation, priceObservation)
    || !record(value.reviews)
    || (value.experiment === null ? value.reviews.policy !== null : !trialReview(value.reviews.policy))
    || (value.discovery_comparison === null ? value.reviews.discovery !== null : !trialReview(value.reviews.discovery))
    || (value.price_observation === null ? value.reviews.price_observation !== null : !trialReview(value.reviews.price_observation))
    || (value.historical_price_cash_comparison == null ? value.reviews.price_cash != null
      : !historicalPriceCashComparison(value.historical_price_cash_comparison, value.price_observation)
        || !trialReview(value.reviews.price_cash))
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
