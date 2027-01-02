import type { FundItem, FundView } from './types'
import { formatJstDateTime, isCalendarDay, isZonedTimestamp } from '../lib/format'
import { ApiError, UnpublishedViewError } from './client'
import { publicOpportunityEvidence } from './opportunities'
import { decimal, digest, nullable, oneOf, record, text } from './valueChecks'

export const FUND_CONCLUSIONS = {
  supported: '投資候補の根拠あり', not_supported: '現状は見送り', undetermined: '判断保留',
} as const satisfies Record<FundItem['conclusion'], string>
export const FUND_BROKER = { available: '楽天取扱あり', unavailable: '楽天取扱なし', unverified: '楽天取扱未確認' } as const

const CURRENCIES = ['JPY', 'USD'] as const
const MARKETS = ['JP', 'US'] as const
const VENUES = ['XNAS', 'XNYS', 'XASE', 'ARCX', 'BATS', 'TXSE'] as const
const nonnegative = (value: unknown): value is string => decimal(value) && !value.startsWith('-')
const positive = (value: unknown): value is string => nonnegative(value) && /[1-9]/.test(value)
const fraction = (value: unknown): value is string => nonnegative(value) && Number(value) < 1
const one = (value: unknown) => typeof value === 'string' && /^1(?:\.0+)?$/.test(value)
const positiveInt = (value: unknown): value is number => typeof value === 'number' && Number.isSafeInteger(value) && value > 0
const nonnegativeInt = (value: unknown): value is number => typeof value === 'number' && Number.isSafeInteger(value) && value >= 0

function comparison(value: unknown): boolean {
  if (!record(value) || !positiveInt(value.units) || !nonnegative(value.buy_fee)
    || !positive(value.entry_fx_jpy_per_currency) || !fraction(value.cash_annual_fraction)
    || !decimal(value.cash_period_return_fraction) || !Array.isArray(value.scenarios) || value.scenarios.length === 0) return false
  return new Set(value.scenarios.map(row => record(row) ? row.label : undefined)).size === value.scenarios.length
    && value.scenarios.every(row => record(row) && text(row.label) && nonnegative(row.terminal_price)
    && nonnegative(row.distributions_per_unit) && nonnegative(row.sell_fee) && positive(row.exit_fx_jpy_per_currency)
    && text(row.basis) && decimal(row.return_jpy_fraction) && decimal(row.profit_jpy) && typeof row.cash_meets === 'boolean')
}

function fund(value: unknown, publishedAt: string): boolean {
  if (!record(value) || !digest(value.assessment_id) || !text(value.instrument_id) || !text(value.ticker) || !text(value.name)
    || !oneOf(value.market, MARKETS) || !oneOf(value.exposure_country, ['IN', 'ID'])
    || (value.market === 'JP' ? value.mic !== 'XTKS' || value.listing_currency !== 'JPY'
      : !oneOf(value.mic, VENUES) || value.listing_currency !== 'USD')
    || !nullable(value.fund_currency, unit => oneOf(unit, CURRENCIES))
    || !nullable(value.underlying_currency, unit => value.exposure_country === 'IN' ? unit === 'INR' : unit === 'IDR')
    || !oneOf(value.structure, ['physical', 'futures', 'synthetic', 'mixed', 'unknown'])
    || !oneOf(value.hedge, ['hedged_to_jpy', 'hedged_other', 'unhedged', 'unknown'])
    || !isCalendarDay(value.as_of) || !isCalendarDay(value.horizon_end) || value.horizon_end <= value.as_of
    || !isZonedTimestamp(value.known_at) || Date.parse(value.known_at) > Date.parse(publishedAt)
    || !oneOf(value.conclusion, ['supported', 'not_supported', 'undetermined'])
    || !text(value.rationale) || !text(value.countercase) || !text(value.revisit_when)
    || !Array.isArray(value.risks) || value.risks.length === 0 || !value.risks.every(text) || !Array.isArray(value.sources)
    || !nullable(value.lot_size, positiveInt)) return false

  const sources = new Map<string, { observed: string | null, checked: string }>()
  const knownAt = Date.parse(value.known_at)
  const cutoffDay = formatJstDateTime(value.known_at).slice(0, 10)
  if (value.as_of > cutoffDay) return false
  for (const source of value.sources) {
    if (!record(source) || !text(source.id) || sources.has(source.id) || !text(source.label)
      || !nullable(source.public_url, url => text(url) && !!publicOpportunityEvidence(url))
      || !isCalendarDay(source.checked_on) || source.checked_on > cutoffDay
      || !nullable(source.observed_on, day => isCalendarDay(day) && day <= (value.as_of as string))
      || !nullable(source.received_at, received => isZonedTimestamp(received) && Date.parse(received) <= knownAt)
      || !nullable(source.sha256, digest) || (source.received_at === null) !== (source.sha256 === null)) return false
    sources.set(source.id, { observed: source.observed_on as string | null, checked: source.checked_on })
  }
  const refs = (keys: unknown, required = true) => Array.isArray(keys) && (!required || keys.length > 0)
    && keys.every(id => text(id) && sources.has(id)) && new Set(keys).size === keys.length
  const day = (date: unknown) => isCalendarDay(date) && date <= (value.as_of as string)
  const benchmark = value.benchmark
  const broker = value.broker
  if (!refs(value.product_source_ids) || !record(benchmark) || !text(benchmark.name)
    || !nullable(benchmark.currency, unit => text(unit) && /^[A-Z]{3}$/.test(unit)) || !oneOf(benchmark.return_basis, ['price', 'net_total_return', 'gross_total_return', 'total_return_unspecified', 'unknown'])
    || !refs(benchmark.source_ids) || !record(broker)
    || !oneOf(broker.status, ['available', 'unavailable', 'unverified']) || !isCalendarDay(broker.checked_on) || broker.checked_on > cutoffDay
    || !text(broker.detail) || !refs(broker.source_ids, broker.status !== 'unverified')
    || (broker.status !== 'unverified' && !(broker.source_ids as string[]).every(id => sources.get(id)?.checked === broker.checked_on))) return false

  if (!nullable(value.fee, fee => record(fee) && fraction(fee.annual_fraction)
      && text(fee.basis) && nullable(fee.as_of, day) && refs(fee.source_ids))
    || !nullable(value.quote, quote => record(quote) && positive(quote.price) && quote.currency === value.listing_currency
      && day(quote.date) && oneOf(quote.basis, ['unadjusted_close', 'split_adjusted_close'])
      && nullable(quote.daily_volume_units, nonnegativeInt) && refs(quote.source_ids)
      && (quote.source_ids as string[]).some(id => sources.get(id)?.observed === quote.date))
    || !nullable(value.nav, nav => record(nav) && positive(nav.price) && oneOf(nav.currency, CURRENCIES)
      && day(nav.date) && positiveInt(nav.units) && text(nav.basis) && refs(nav.source_ids))
    || !nullable(value.index_valuation, valuation => record(valuation) && day(valuation.as_of)
      && nullable(valuation.pe, positive) && nullable(valuation.pb, positive) && (valuation.pe !== null || valuation.pb !== null) && text(valuation.basis) && refs(valuation.source_ids))
    || !nullable(value.comparison, comparison)) return false
  if (value.conclusion === 'supported' && (value.comparison === null || value.lot_size === null || value.fee === null
    || broker.status !== 'available' || broker.checked_on !== cutoffDay)) return false
  if (record(value.comparison) && value.market === 'JP' && (!one(value.comparison.entry_fx_jpy_per_currency)
    || !(value.comparison.scenarios as Record<string, unknown>[]).every(row => one(row.exit_fx_jpy_per_currency)))) return false
  return value.comparison === null || (record(value.quote) && value.quote.basis === 'unadjusted_close'
    && record(value.comparison) && typeof value.comparison.units === 'number'
    && (value.lot_size === null || value.comparison.units % (value.lot_size as number) === 0))
}

export function parseFundView(value: unknown): FundView {
  if (!record(value) || value.schema_version !== 1 || !digest(value.generation) || !digest(value.artifact_generation)
    || !isZonedTimestamp(value.published_at) || !oneOf(value.status, ['ready', 'empty'])
    || !Array.isArray(value.items) || (value.status === 'ready') !== (value.items.length > 0)
    || !value.items.every(item => fund(item, value.published_at as string))) throw new TypeError('Invalid ETF research view')
  const parsed = value as unknown as FundView
  if (new Set(parsed.items.map(item => item.assessment_id)).size !== parsed.items.length
    || new Set(parsed.items.map(item => [item.market, item.mic, item.ticker].join(':'))).size !== parsed.items.length) throw new TypeError('Duplicate ETF assessment')
  return parsed
}

export function fundReadFailure(reason: unknown): 'unpublished' | 'unauthorized' | 'error' {
  if (reason instanceof UnpublishedViewError) return 'unpublished'
  return reason instanceof ApiError && reason.status === 401 ? 'unauthorized' : 'error'
}
