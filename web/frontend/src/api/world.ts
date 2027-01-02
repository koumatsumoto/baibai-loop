import type { WorldView } from './types'
import { isCalendarDay, isZonedTimestamp } from '../lib/format'
import { ApiError, UnpublishedViewError } from './client'
import { marketObservation } from './marketObservation'
import { digest, nullable, oneOf, record, text } from './valueChecks'

function finite(value: unknown): value is number {
  return typeof value === 'number' && Number.isFinite(value)
}

function optional(value: unknown, predicate: (value: unknown) => boolean): boolean {
  return value === undefined || nullable(value, predicate)
}

function safeSourceUrl(value: unknown): boolean {
  if (!text(value) || /[\u0000-\u001f\u007f]/.test(value)) return false
  try {
    const url = new URL(value)
    return url.protocol === 'https:' && url.hostname.length > 0 && !url.username && !url.password
  } catch {
    return false
  }
}

function quarter(value: unknown): value is string {
  return isCalendarDay(value) && /-(01|04|07|10)-01$/.test(value)
}

function period(start: string, end: string, frequency: unknown): boolean {
  if (frequency === 'daily') return start === end
  if (!start.endsWith('-01') || (frequency === 'quarterly' && !quarter(start))) return false
  if (frequency !== 'monthly' && frequency !== 'quarterly') return false
  const boundary = new Date(start)
  boundary.setUTCMonth(boundary.getUTCMonth() + (frequency === 'quarterly' ? 3 : 1))
  boundary.setUTCDate(0)
  return boundary.toISOString().slice(0, 10) === end
}

function receipt(value: unknown, knownAt: string): boolean {
  if (!record(value) || !text(value.source_id) || !text(value.request_key)
    || !safeSourceUrl(value.source_url) || !digest(value.body_sha256)
    || !isZonedTimestamp(value.received_at)
    || Date.parse(value.received_at) > Date.parse(knownAt)
    || !optional(value.edition, edition => typeof edition === 'string')) return false
  const receivedAt = value.received_at
  return optional(value.released_at, time => isZonedTimestamp(time)
    && Date.parse(time) <= Date.parse(receivedAt))
}

const METRICS = ['real_gdp_qoq', 'real_gdp_yoy', 'real_gdp_acceleration_pp', 'real_exports_qoq', 'real_exports_yoy', 'real_imports_qoq', 'real_imports_yoy',
  'real_household_consumption_qoq', 'real_household_consumption_yoy', 'headline_cpi_yoy', 'policy_rate', 'policy_rate_change_bp', 'industrial_production_yoy',
  'manufacturing_production_yoy', 'retail_trade_volume_yoy', 'pmi_manufacturing', 'pmi_services'] as const

function macro(value: unknown, areas: Set<string>, asOf: string, knownAt: string): boolean {
  if (!record(value) || typeof value.area_id !== 'string' || !areas.has(value.area_id)
    || !oneOf(value.metric, METRICS) || !isCalendarDay(value.period_start)
    || !isCalendarDay(value.period_end) || value.period_start > value.period_end || value.period_end > asOf
    || !period(value.period_start, value.period_end, value.frequency)
    || !text(value.definition) || !oneOf(value.status, ['observed', 'missing', 'not_supported', 'withdrawn'])) return false

  const unit = value.metric === 'real_gdp_acceleration_pp' ? 'percentage_point'
    : value.metric === 'policy_rate_change_bp' ? 'basis_point'
    : String(value.metric).startsWith('pmi_') ? 'index' : 'percent'
  if (value.unit !== unit
    || (String(value.metric).startsWith('real_') && (value.frequency !== 'quarterly' || !quarter(value.period_start)))
    || ((value.metric === 'industrial_production_yoy' || value.metric === 'manufacturing_production_yoy'
      || value.metric === 'retail_trade_volume_yoy')
      && value.frequency !== 'monthly')) return false

  if (value.status === 'observed') {
    if (!finite(value.value) || !receipt(value.receipt, knownAt)) return false
  } else if (value.value !== null || !optional(value.receipt, item => receipt(item, knownAt))) {
    return false
  }
  return optional(value.upper_value, upper =>
    value.metric === 'policy_rate' && finite(upper) && finite(value.value) && upper >= value.value)
}

function capital(value: unknown, areas: Set<string>, asOf: string, knownAt: string): boolean {
  if (!record(value) || typeof value.area_id !== 'string' || !areas.has(value.area_id)
    || !quarter(value.period_start) || !isCalendarDay(value.period_end)
    || !period(value.period_start, value.period_end, 'quarterly') || value.period_end > asOf
    || !oneOf(value.category, ['direct', 'portfolio', 'other'])
    || typeof value.currency !== 'string' || !/^[A-Z]{3}$/.test(value.currency)
    || !optional(value.assets, finite) || !optional(value.liabilities, finite)
    || !nullable(value.net_inflow, finite) || !text(value.definition) || !receipt(value.receipt, knownAt)) return false
  const reported = value.reported_net != null
  if (reported !== (value.reported_net_basis != null)
    || (reported && (!finite(value.reported_net)
      || !oneOf(value.reported_net_basis, ['liabilities_minus_assets', 'assets_minus_liabilities'])))) return false
  // A source inconsistency deliberately preserves the raw amounts with no usable net.
  if (value.net_reconciliation != null) return value.net_reconciliation === 'inconsistent_reported_net'
    && finite(value.assets) && finite(value.liabilities) && reported && value.net_inflow === null
  // The engine owns sign and scale conversion; the browser never derives new net figures.
  return value.net_inflow !== null
    ? (finite(value.assets) && finite(value.liabilities)) || reported
    : !(finite(value.assets) && finite(value.liabilities)) && !reported
}

function trade(value: unknown, areas: Set<string>, asOf: string, knownAt: string): boolean {
  if (!record(value) || value.reporter_area_id !== 'JP' || !areas.has(value.reporter_area_id)
    || !oneOf(value.partner_code, ['WORLD', 'US', 'CN', 'KR', 'EU', 'ASIA', 'ASEAN', 'MIDDLE_EAST'])
    || !text(value.partner_label) || !oneOf(value.partner_kind, ['country', 'aggregate'])
    || (value.partner_kind === 'country') !== oneOf(value.partner_code, ['US', 'CN', 'KR'])
    || !oneOf(value.direction, ['export', 'import']) || !text(value.commodity_id) || !text(value.commodity_label)
    || !isCalendarDay(value.period_start) || !isCalendarDay(value.period_end)
    || !period(value.period_start, value.period_end, 'monthly') || value.period_end > asOf
    || !isCalendarDay(value.published_on) || value.published_on < value.period_end || value.published_on > asOf
    || !oneOf(value.edition_status, ['detailed', 'provisional', 'fixed', 'revised'])
    || value.value_basis !== (value.direction === 'export' ? 'FOB' : 'CIF')
    || !text(value.definition) || !receipt(value.receipt, knownAt)) return false
  const amount = (n: unknown) => finite(n) && Number.isSafeInteger(n) && n >= 0
  const change = (n: unknown) => finite(n) && n >= -100
  return nullable(value.value_million_jpy, amount) && nullable(value.quantity, amount)
    && nullable(value.quantity_unit, text) && (value.quantity === null || text(value.quantity_unit))
    && nullable(value.value_yoy_percent, change) && nullable(value.quantity_yoy_percent, change)
    && (value.value_yoy_percent === null || value.value_million_jpy !== null)
    && (value.quantity_yoy_percent === null || value.quantity !== null)
}

function tradeIndex(value: unknown, areas: Set<string>, asOf: string, knownAt: string): boolean {
  if (!record(value) || value.reporter_area_id !== 'JP' || !areas.has(value.reporter_area_id)
    || !oneOf(value.partner_code, ['WORLD', 'US', 'CN', 'EU', 'ASIA'])
    || !text(value.partner_label) || !oneOf(value.partner_kind, ['country', 'aggregate'])
    || (value.partner_kind === 'country') !== oneOf(value.partner_code, ['US', 'CN'])
    || !oneOf(value.direction, ['export', 'import'])
    || !isCalendarDay(value.period_start) || !isCalendarDay(value.period_end)
    || !period(value.period_start, value.period_end, 'monthly') || value.period_end > asOf
    || !isCalendarDay(value.published_on) || value.published_on < value.period_end || value.published_on > asOf
    || value.base_year !== 2020 || !oneOf(value.observation_status, ['reported', 'provisional'])
    || !text(value.definition) || !receipt(value.receipt, knownAt)) return false
  return [[value.value_index, value.value_yoy_percent], [value.quantity_index, value.quantity_yoy_percent],
    [value.price_index, value.price_yoy_percent]].every(([level, change]) =>
    nullable(level, n => finite(n) && n >= 0) && nullable(change, n => finite(n) && n >= -100)
      && (change === null || level !== null))
}

function tic(value: unknown, areas: Set<string>, asOf: string, knownAt: string): boolean {
  if (!record(value) || value.reporter_area_id !== 'US' || !areas.has('US')
    || !text(value.series_id) || !text(value.source_label) || !finite(value.source_line)
    || !Number.isSafeInteger(value.source_line) || value.source_line <= 0
    || !oneOf(value.sector, ['total', 'private', 'official'])
    || !isCalendarDay(value.period_start) || !isCalendarDay(value.period_end)
    || !period(value.period_start, value.period_end, 'monthly') || value.period_end > asOf
    || !isCalendarDay(value.published_on) || value.published_on < value.period_end || value.published_on > asOf
    || !finite(value.value_usd_billion) || !text(value.definition) || !receipt(value.receipt, knownAt)) return false
  switch (value.measure) {
    case 'securities_transaction': return oneOf(value.basis, ['foreign_net_us_acquisition', 'us_net_foreign_sales', 'net_long_term_inflow'])
    case 'other_acquisition_adjustment': case 'adjusted_acquisition': return value.basis === 'net_long_term_inflow'
    case 'custody_liability_change': return value.basis === 'foreign_liability_increase'
    case 'bank_liability_change': return value.basis === 'bank_net_liability_increase'
    case 'mixed_portfolio_inflow': return value.basis === 'net_dollar_portfolio_inflow'
    default: return false
  }
}

function policy(value: unknown, areas: Set<string>, asOf: string, knownAt: string): boolean {
  if (!record(value) || typeof value.area_id !== 'string' || !areas.has(value.area_id)
    || !text(value.event_id) || !text(value.title) || !text(value.sector) || !text(value.scope)
    || !oneOf(value.status, ['announced', 'effective', 'expired', 'implementation_reported'])
    || !isCalendarDay(value.published_on) || value.published_on > asOf
    || !optional(value.effective_from, isCalendarDay) || !optional(value.effective_through, isCalendarDay)
    || !receipt(value.receipt, knownAt) || !optional(value.next_research, item => typeof item === 'string')) return false
  if (isCalendarDay(value.effective_from) && isCalendarDay(value.effective_through)
    && value.effective_from > value.effective_through) return false
  return value.facts === undefined || (Array.isArray(value.facts) && value.facts.every(item => record(item)
    && text(item.label) && finite(item.value) && text(item.unit)
    && oneOf(item.meaning, ['upper_limit', 'paid', 'approved', 'actual', 'target', 'statutory_rate'])))
}

const FX_HISTORY_MONTHS = 60

function fxFrames(value: unknown, areas: Set<string>, asOf: string, knownAt: string): boolean {
  if (!Array.isArray(value) || value.length > FX_HISTORY_MONTHS + 1) return false
  const positive = (n: unknown): n is number => finite(n) && n > 0
  const months: string[] = []
  for (const frame of value) {
    if (!record(frame) || frame.source_id !== 'ecb-fx'
      || frame.source_url !== 'https://www.ecb.europa.eu/stats/eurofxref/eurofxref-hist.zip'
      || !isCalendarDay(frame.observed_at) || frame.observed_at > asOf
      || !isZonedTimestamp(frame.received_at) || Date.parse(frame.received_at) > Date.parse(knownAt)
      || !digest(frame.adopted_payload_sha256) || !nullable(frame.jpy_per_eur, positive)
      || !Array.isArray(frame.quotes)) return false
    if (frame.checked_at !== null && (!isZonedTimestamp(frame.checked_at)
      || Date.parse(frame.checked_at) < Date.parse(frame.received_at)
      || Date.parse(frame.checked_at) > Date.parse(knownAt))) return false
    months.push(frame.observed_at.slice(0, 7))
    const seenCurrencies = new Set<string>(), seenAreas = new Set<string>()
    for (const quote of frame.quotes) {
      if (!record(quote) || typeof quote.currency !== 'string' || !/^[A-Z]{3}$/.test(quote.currency)
        || quote.currency === 'JPY' || seenCurrencies.has(quote.currency)
        || !Array.isArray(quote.area_ids) || !quote.area_ids.length
        || !nullable(quote.currency_per_eur, positive) || !nullable(quote.jpy_per_currency, positive)
        || (quote.currency === 'EUR' && quote.currency_per_eur !== 1)) return false
      seenCurrencies.add(quote.currency)
      for (const area of quote.area_ids) {
        if (typeof area !== 'string' || area === 'JP' || !areas.has(area) || seenAreas.has(area)) return false
        seenAreas.add(area)
      }
      const expected = positive(frame.jpy_per_eur) && positive(quote.currency_per_eur)
        ? frame.jpy_per_eur / quote.currency_per_eur : null
      if (quote.jpy_per_currency !== expected) return false
    }
    if (!seenCurrencies.has('EUR') || seenAreas.size !== areas.size - 1) return false
  }
  if (months.some((month, i) => i > 0 && month <= months[i - 1]!)) return false
  const monthNumber = (month: string) => Number(month.slice(0, 4)) * 12 + Number(month.slice(5))
  return months.length < 2 || monthNumber(months.at(-1)!) - monthNumber(months[0]!) <= FX_HISTORY_MONTHS
}

export function parseWorldView(value: unknown): WorldView {
  if (!record(value) || value.schema_version !== 1 || !digest(value.generation)
    || !isCalendarDay(value.as_of) || !isZonedTimestamp(value.known_at) || !isZonedTimestamp(value.published_at)
    || Date.parse(value.known_at) > Date.parse(value.published_at)
    || !quarter(value.common_quarter) || value.common_quarter > value.as_of
    || !nullable(value.capital_common_quarter, quarter)
    || !Array.isArray(value.areas) || value.areas.length === 0
    || !Array.isArray(value.macro) || !Array.isArray(value.capital) || !Array.isArray(value.policies)
    || !nullable(value.market_observation, marketObservation)) throw new TypeError('Invalid world view')
  const areas = new Set<string>()
  const { as_of: asOf, known_at: knownAt } = value
  if (quarter(value.capital_common_quarter) && value.capital_common_quarter > asOf) {
    throw new TypeError('Invalid world capital period')
  }
  for (const area of value.areas) {
    if (!record(area) || typeof area.area_id !== 'string' || !/^[A-Z]{2}$/.test(area.area_id)
      || areas.has(area.area_id) || !text(area.name) || !oneOf(area.kind, ['country', 'aggregate'])
      || (area.member_area_ids !== undefined && (!Array.isArray(area.member_area_ids)
        || !area.member_area_ids.every(id => typeof id === 'string' && /^[A-Z]{2}$/.test(id))))) {
      throw new TypeError('Invalid world area')
    }
    areas.add(area.area_id)
  }
  if (!value.areas.every(area => record(area) && (area.member_area_ids === undefined
    || (Array.isArray(area.member_area_ids) && area.member_area_ids.every(id => typeof id === 'string' && areas.has(id)))))
    || !value.macro.every(item => macro(item, areas, asOf, knownAt))
    || !value.capital.every(item => capital(item, areas, asOf, knownAt))
    || !value.policies.every(item => policy(item, areas, asOf, knownAt))
    || (value.trade !== undefined && (!Array.isArray(value.trade) || !value.trade.every(item => trade(item, areas, asOf, knownAt))))
    || (value.trade_indices !== undefined && (!Array.isArray(value.trade_indices) || !value.trade_indices.every(item => tradeIndex(item, areas, asOf, knownAt))))
    || (value.tic !== undefined && (!Array.isArray(value.tic) || !value.tic.every(item => tic(item, areas, asOf, knownAt))))
    || (value.fx !== undefined && !fxFrames(value.fx, areas, asOf, knownAt))
    || (record(value.market_observation) && value.market_observation.as_of !== asOf)) {
    throw new TypeError('Invalid world observation')
  }
  const parsed = value as unknown as WorldView
  const unique = (keys: string[]) => new Set(keys).size === keys.length
  if (!unique(parsed.macro.map(row => [row.area_id, row.metric, row.period_start].join(':')))
    || !unique(parsed.capital.map(row => [row.area_id, row.category, row.period_start].join(':')))
    || !unique(parsed.policies.map(row => row.event_id))
    || !unique((parsed.trade ?? []).map(row => [row.reporter_area_id, row.partner_code, row.direction, row.commodity_id, row.period_start].join(':')))
    || !unique((parsed.trade_indices ?? []).map(row => [row.reporter_area_id, row.partner_code, row.direction, row.period_start].join(':')))
    || !unique((parsed.tic ?? []).map(row => [row.series_id, row.period_start].join(':')))) throw new TypeError('Duplicate world observation')
  // Scope, receipt identities and comparative values are the backend's fixed observation.
  return parsed
}

export function worldReadFailure(reason: unknown): 'unpublished' | 'unauthorized' | 'error' {
  if (reason instanceof UnpublishedViewError) return 'unpublished'
  return reason instanceof ApiError && reason.status === 401 ? 'unauthorized' : 'error'
}
