import publicEvidenceRoutes from '../../../contracts/public-evidence.json'
import { isCalendarDay, isZonedTimestamp } from '../lib/format'
import type { OpportunityItem, OpportunityView, PrimaryUSVenue } from './types'
import { ApiError, UnpublishedViewError } from './client'

export const OPPORTUNITY_INVESTOR_COST_BASIS = '投資家の税・売買費用控除前'
export const OPPORTUNITY_RETURN_BASIS = `現地通貨、${OPPORTUNITY_INVESTOR_COST_BASIS}`
export const OPPORTUNITY_QUOTE_BASIS = '基準価格は評価に用いた当時の株価です。表示値はこの価格での試算で、現在の株価では異なる場合があります。'
export const OPPORTUNITY_DISCOUNT_EXPLANATION = '割安度＝（推定1株価値−比較価格）÷推定1株価値。比較価格（配当控除後価格）は、基準価格から見込配当（現行方式では現在価値）を引いた試算です。配当受取は条件付き。割安度がプラスでも、前提や反証次第で支持とは限りません。期末収益率や利益確率とは別です。'

// Decimal strings may differ only in insignificant zeros. Do not round source prices when comparing them.
function comparisonKey(amount: string) {
  const [integer, fraction = ''] = amount.split('.')
  return `${integer.replace(/^0+(?=\d)/, '')}.${fraction.replace(/0+$/, '')}`
}

// A conditional payout can reduce the comparison price even when the price-only return is negative.
export function opportunityComparison(item: Pick<OpportunityItem, 'quote_price' | 'comparison_quote_price'>) {
  const price = item.comparison_quote_price
  const adjusted = price != null && comparisonKey(price) !== comparisonKey(item.quote_price)
  return { adjustedPrice: adjusted ? price : null, discountLabel: adjusted ? '配当調整後の割安度' : '割安度' }
}

export const OPPORTUNITY_MARKETS = {
  jp: { market: 'JP', currency: 'JPY', label: '日本株', path: '/api/opportunities/jp' },
  us: { market: 'US', currency: 'USD', label: '米国株', path: '/api/opportunities/us' },
} as const

// Jobs projects approved public disclosure routes. Re-check the received address
// before rendering a link, using the generated policy rather than a second list.
type PublicSourceRoute = {
  prefixes?: readonly string[]
  patterns?: readonly string[]
  canonical?: boolean
}
const PUBLIC_EVIDENCE: Readonly<Record<string, PublicSourceRoute>> = publicEvidenceRoutes

export function publicOpportunityEvidence(value: string | null | undefined): string | undefined {
  if (!value || /\s/u.test(value) || value.includes('\\') || [...value].some(char => char.charCodeAt(0) < 32)) return undefined
  try {
    const raw = /^https:\/\/([^/?#]+)(\/[^?#]*)$/i.exec(value)
    if (!raw) return undefined
    const [, authority, path] = raw
    const url = new URL(value)
    const { hostname } = url
    const decodedPath = decodeURIComponent(path)
    // Check the raw authority and path, not a normalized substitution by URL.
    if (url.protocol !== 'https:' || url.username || url.password || url.port
      || ![hostname, hostname + ':443'].includes(authority.toLowerCase())
      || decodedPath.split('/').includes('..') || decodedPath.includes('\\')
      || !Object.hasOwn(PUBLIC_EVIDENCE, hostname)) return undefined
    const route = PUBLIC_EVIDENCE[hostname]
    if (route.canonical && value !== 'https://' + hostname + path) return undefined
    return route.prefixes?.some(prefix => path.startsWith(prefix))
      || route.patterns?.some(pattern => new RegExp('^(?:' + pattern + ')$', 'u').test(path))
      ? url.href : undefined
  } catch {
    return undefined
  }
}

export const OPPORTUNITY_CONCLUSIONS = {
  supported: '割安の根拠あり',
  not_supported: '割安の仮説を支持せず',
  undetermined: '割安の判断は保留',
} as const satisfies Record<OpportunityItem['conclusion'], string>

export const PROBABILITY_KINDS = {
  subjective: '主観推定',
  observed: '観測',
} as const satisfies Record<NonNullable<OpportunityItem['probability_kind']>, string>

// The report always displays the full roster, independently of which models the author assessed.
export const OPPORTUNITY_MODEL_LABELS = {
  company_financials: '企業財務',
  company_growth: '企業成長',
  technical_analysis: 'テクニカル',
  external_assessment: '外部評価',
  market_context: '市場環境',
  social_trends: '社会動向',
  industry_trends: '産業動向',
} as const satisfies Record<NonNullable<OpportunityItem['model_assessments']>[number]['model_id'], string>

export type OpportunityMarket = keyof typeof OPPORTUNITY_MARKETS

export function opportunityMarket(value: string | undefined): OpportunityMarket | undefined {
  return value === 'jp' || value === 'us' ? value : undefined
}

function record(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

export function opportunityReadFailure(reason: unknown): 'unpublished' | 'unauthorized' | 'error' {
  if (reason instanceof UnpublishedViewError) return 'unpublished'
  return reason instanceof ApiError && reason.status === 401 ? 'unauthorized' : 'error'
}

function text(value: unknown): value is string {
  return typeof value === 'string' && value.trim().length > 0
}

function decimal(value: unknown): value is string {
  return typeof value === 'string' && /^-?\d+(?:\.\d+)?$/.test(value) && Number.isFinite(Number(value))
}

function probability(value: unknown): value is string {
  return decimal(value) && Number(value) >= 0 && Number(value) <= 1
}

function optional(value: unknown, predicate: (value: unknown) => boolean): boolean {
  return value == null || predicate(value)
}

function validModelAssessments(value: unknown): boolean {
  if (!Array.isArray(value)) return false
  const seen = new Set<string>()
  for (const row of value) {
    if (!record(row) || typeof row.model_id !== 'string' || !Object.hasOwn(OPPORTUNITY_MODEL_LABELS, row.model_id)
      || seen.has(row.model_id) || typeof row.strength !== 'number' || !Number.isInteger(row.strength) || Math.abs(row.strength) > 2
      || (row.confidence !== 'low' && row.confidence !== 'medium' && row.confidence !== 'high') || !text(row.summary)) return false
    seen.add(row.model_id)
  }
  return true
}

// A valid venue may still lack a TradingView mapping.
const PRIMARY_US_VENUES = {
  XNAS: true, XNYS: true, XASE: true, ARCX: true, BATS: true, TXSE: true,
} satisfies Record<PrimaryUSVenue, true>

function item(value: unknown, spec: typeof OPPORTUNITY_MARKETS[OpportunityMarket]): boolean {
  if (!record(value) || value.market !== spec.market || value.currency !== spec.currency) return false
  const { as_of: asOf, quote_date: quoteDate, horizon_end: horizon, quote_price: quote, primary_mic: venue } = value
  if (!isCalendarDay(asOf) || !isCalendarDay(quoteDate) || !isCalendarDay(horizon) || quoteDate > asOf || asOf >= horizon
    || !decimal(quote) || Number(quote) <= 0) return false
  return ['assessment_id', 'ticker', 'share_class', 'rationale', 'countercase', 'revisit_when']
    .every(key => text(value[key]))
    && (venue == null || (spec.market === 'US' && typeof venue === 'string' && Object.hasOwn(PRIMARY_US_VENUES, venue)))
    && typeof value.conclusion === 'string' && Object.hasOwn(OPPORTUNITY_CONCLUSIONS, value.conclusion)
    && optional(value.report_context, context => record(context)
      && text(context.company_overview) && text(context.finance_and_growth) && optional(context.company_background, text))
    && (value.model_assessments === undefined || validModelAssessments(value.model_assessments))
    && Array.isArray(value.evidence) && value.evidence.every(source => record(source)
      && text(source.label) && optional(source.public_url, text))
    && Array.isArray(value.scenarios) && value.scenarios.every(scenario => record(scenario)
      && text(scenario.label) && decimal(scenario.terminal_value) && decimal(scenario.distributions)
      && decimal(scenario.profit_per_share) && decimal(scenario.return_fraction) && decimal(scenario.price_return_fraction)
      && optional(scenario.probability, probability))
    && ['company_name', 'sector', 'gi_effect', 'probability_basis'].every(key => optional(value[key], text))
    && optional(value.probability_kind, kind => typeof kind === 'string' && Object.hasOwn(PROBABILITY_KINDS, kind))
    && optional(value.comparison_quote_price, price => decimal(price) && Number(price) > 0)
    && (value.value_upside === null || decimal(value.value_upside))
    && ['expected_profit_per_share', 'expected_return', 'current_value_per_share', 'value_discount']
      .every(key => optional(value[key], decimal))
    && optional(value.probability_of_gain, probability)
}

export function parseOpportunityView(value: unknown, market: OpportunityMarket): OpportunityView {
  const spec = OPPORTUNITY_MARKETS[market]
  if (!record(value) || value.schema_version !== 1 || value.market !== spec.market
    || typeof value.generation !== 'string' || !/^[a-f0-9]{64}$/.test(value.generation)
    || !isZonedTimestamp(value.published_at) || !Array.isArray(value.items)
    || value.status !== (value.items.length ? 'ready' : 'empty')
    || !value.items.every(entry => item(entry, spec))) {
    throw new TypeError('Invalid opportunity view')
  }
  const items = value.items as OpportunityItem[]
  if (new Set(items.map(entry => entry.assessment_id)).size !== items.length) {
    throw new TypeError('Duplicate assessment in opportunity view')
  }
  return {
    schema_version: 1, market: spec.market, generation: value.generation,
    status: value.items.length ? 'ready' : 'empty', published_at: value.published_at, items,
  }
}
