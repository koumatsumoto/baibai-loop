import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { MemoryRouter } from 'react-router'
import { describe, expect, it } from 'vitest'

import { parseWorldView } from '../src/api/world'
import type { WorldFxFrame, WorldTicObservation, WorldView } from '../src/api/types'
import { WorldFxPanel, WorldFxView } from '../src/components/WorldFxPanel'
import { WorldCapitalCard, WorldCapitalHistory, WorldCountryDetail, WorldHistoryView, WorldMapCard, WorldPolicyCard } from '../src/components/WorldEconomyCards'
import { capitalHistory, comparableMacroHistories, householdConsumptionComparison, HOUSEHOLD_CONSUMPTION_METRICS, growthBand, growthObservation, growthRateLabel, macroHistory, industrialProductionComparison, PRODUCTION_METRICS, retailVolumeComparison, REAL_TRADE_METRICS, realTradeComparison, ticComparison } from '../src/lib/world-presentation'
import { TooltipProvider } from '../src/components/ui/tooltip'
import { WORLD_COUNTRY_PATHS, WORLD_OTHER_LAND, WORLD_SMALL_AREAS, WORLD_VIEW_BOX } from '../src/lib/world-geography'
import { WorldContent } from '../src/pages/WorldPage'

// Synthetic values only, never shipped with UI assets or accepted as real observations.
const areas: WorldView['areas'] = [
  ['US', '米国'], ['CA', 'カナダ'], ['MX', 'メキシコ'], ['BR', 'ブラジル'],
  ['JP', '日本'], ['CN', '中国'], ['HK', '香港'], ['TW', '台湾'], ['KR', '韓国'],
  ['IN', 'インド'], ['ID', 'インドネシア'], ['MY', 'マレーシア'], ['PH', 'フィリピン'],
  ['SG', 'シンガポール'], ['TH', 'タイ'], ['VN', 'ベトナム'], ['DE', 'ドイツ'],
  ['FR', 'フランス'], ['IT', 'イタリア'], ['NL', 'オランダ'], ['GB', '英国'],
  ['CH', 'スイス'], ['IE', 'アイルランド'], ['AU', 'オーストラリア'],
  ['SA', 'サウジアラビア'], ['AE', 'アラブ首長国連邦'], ['ZA', '南アフリカ'],
].map(([area_id, name]) => ({ area_id: area_id!, name: name!, kind: 'country' as const, member_area_ids: [] }))
areas.push({ area_id: 'EA', name: 'ユーロ圏', kind: 'aggregate', member_area_ids: ['DE', 'FR', 'IT', 'NL', 'IE'] })

const receipt = {
  source_id: 'synthetic', request_key: 'test', source_url: 'https://example.com/test-only',
  body_sha256: 'b'.repeat(64), received_at: '2030-12-01T00:00:00Z', released_at: null, edition: null,
}
type Observation = WorldView['macro'][number]
const observation = (area_id: string, metric: Observation['metric'], value: number | null,
  period_start = '2030-07-01', period_end = '2030-09-30'): Observation => ({
    area_id, metric, period_start, period_end, frequency: 'quarterly', unit: 'percent',
    value, upper_value: null, status: value === null ? 'missing' : 'observed',
    definition: '合成比較・試験専用', receipt: value === null ? null : receipt,
})
type Capital = WorldView['capital'][number]
const flow = (area_id: string, category: Capital['category'], net_inflow: number | null): Capital => ({
  area_id, category, period_start: '2030-07-01', period_end: '2030-09-30', currency: 'USD',
  assets: net_inflow === null ? null : 100_000, liabilities: net_inflow === null ? null : 100_000 + net_inflow,
  net_inflow, reported_net: null, reported_net_basis: null, definition: '試験用、通貨単位額', receipt,
})
const view: WorldView = {
  schema_version: 1, generation: 'a'.repeat(64), as_of: '2030-12-06',
  known_at: '2030-12-06T00:00:00Z', published_at: '2030-12-06T01:00:00Z',
  areas, common_quarter: '2030-07-01', capital_common_quarter: '2030-07-01',
  macro: [
    observation('JP', 'real_gdp_qoq', -.2), observation('US', 'real_gdp_qoq', 0),
    observation('CN', 'real_gdp_qoq', 1.5, '2030-04-01', '2030-06-30'),
    observation('CN', 'real_gdp_yoy', 3.2), observation('IN', 'real_gdp_qoq', null),
    observation('EA', 'real_gdp_qoq', 1.1), observation('JP', 'real_gdp_yoy', 1.6),
    { ...observation('JP', 'headline_cpi_yoy', 2.1, '2030-10-01', '2030-10-31'), frequency: 'monthly' },
    { ...observation('JP', 'policy_rate', 1.25, '2030-11-01', '2030-11-01'), frequency: 'daily', upper_value: 1.5 },
    { ...observation('IN', 'real_gdp_yoy', null), status: 'withdrawn' },
  ],
  capital: [
    flow('JP', 'direct', 100_000), flow('JP', 'portfolio', 0), flow('JP', 'other', null),
    flow('US', 'direct', -80_000), flow('US', 'portfolio', 15), flow('US', 'other', 300),
    { ...flow('JP', 'direct', 999_999), period_start: '2030-04-01', period_end: '2030-06-30' },
  ],
  policies: [{
    event_id: 'synthetic-policy', area_id: 'US', title: '合成制度実施の例', status: 'effective', published_on: '2030-10-02',
    effective_from: '2030-10-10', effective_through: null, sector: '製造業', scope: '対象製品と除外条件の試験',
    facts: [
      { label: '制度率', value: 10, unit: '%', meaning: 'statutory_rate' },
      { label: '予算上限', value: 900, unit: 'USD', meaning: 'upper_limit' },
      { label: '支払額', value: 100, unit: 'USD', meaning: 'paid' },
    ],
    receipt, next_research: '実収入を確認する試験',
  }],
  market_observation: null,
}
const jp = areas.find(item => item.area_id === 'JP')!
const ignore = () => {}
const rendered = (node: Parameters<typeof renderToStaticMarkup>[0]) => renderToStaticMarkup(createElement(MemoryRouter, null, createElement(TooltipProvider, null, node)))

describe('world observation presentation', () => {
  it('compares household and NPISH actual consumption with the fixed GDP quarter and retains missing/provisional history', () => {
    const source = { ...receipt, source_id: 'world_oecd_g20_household_consumption' }
    const point = (areaId: string, metric: Observation['metric'], value: number | null, start = '2030-07-01', end = '2030-09-30', status = 'A'): Observation => ({
      ...observation(areaId, metric, value, start, end), receipt: source,
      definition: 'households and NPISH; ' + (status === 'E' ? 'source-estimated value excluded; ' : '') + 'source observation status ' + status,
    })
    const macro = [
      ...['JP', 'US', 'IN', 'ID', 'EA', 'DE'].flatMap(areaId => HOUSEHOLD_CONSUMPTION_METRICS.map((metric, index) =>
        point(areaId, metric, index === 0 ? -.2 : 1.7, undefined, undefined, areaId === 'DE' ? 'P' : 'A'))),
      point('MX', 'real_household_consumption_qoq', 99, '2030-04-01', '2030-06-30'),
      point('CA', 'real_household_consumption_qoq', null, undefined, undefined, 'E'),
      point('DE', 'real_household_consumption_qoq', 0, '2030-04-01', '2030-06-30'),
    ]
    const witness = { ...view, macro: [...view.macro, ...macro] }
    const common = householdConsumptionComparison(witness, 'IN')!
    expect(common.count).toBe(6)
    expect(common.quarter).toBe('2030-07-01')
    expect(common.selected.real_household_consumption_qoq?.value).toBe(-.2)
    expect(householdConsumptionComparison(witness, 'CN')?.selected.real_household_consumption_qoq).toBeUndefined()
    expect(householdConsumptionComparison(witness, 'MX')?.selected.real_household_consumption_qoq).toBeUndefined()
    expect(householdConsumptionComparison(view, 'JP')).toBeNull()
    const detail = (id: string, body=witness) => rendered(createElement(WorldCountryDetail, { view: body, area: areas.find(row => row.area_id === id)! }))
    expect(detail('JP')).toContain('家計・対家計非営利団体 · 2030年 Q3 · 2指標実測 6/28圏')
    expect(detail('JP', view)).not.toContain('実質民間最終消費支出')
    expect(detail('CN')).toContain('未観測')
    expect(detail('EA')).toContain('ユーロ圏21か国（EA21）')
    expect(detail('CA')).toContain('推計値のため比較なし')
    const history = macroHistory(witness, 'DE', 'real_household_consumption_qoq')!
    expect(history.points.map(point => point.value)).toEqual([0, -.2])
    const chart = rendered(createElement(WorldHistoryView, { view: witness, areaId: 'DE', metric: 'real_household_consumption_qoq', selectMetric: ignore }))
    expect(chart).toContain('同一受領原本の実質民間消費・前期比の推移')
    expect(chart).toContain('○ 暫定値を含む')
  })

  it('uses the selected native same-day JPY reference, exact earlier months and no unsupported-currency replacement', () => {
    // Synthetic reference rows only; all original currency coordinates retained.
    const scope = {
      AED: ['AE'], AUD: ['AU'], BRL: ['BR'], CAD: ['CA'], CHF: ['CH'], CNY: ['CN'],
      EUR: ['DE', 'EA', 'FR', 'IE', 'IT', 'NL'], GBP: ['GB'], HKD: ['HK'], IDR: ['ID'], INR: ['IN'],
      KRW: ['KR'], MXN: ['MX'], MYR: ['MY'], PHP: ['PH'], SAR: ['SA'], SGD: ['SG'],
      THB: ['TH'], TWD: ['TW'], USD: ['US'], VND: ['VN'], ZAR: ['ZA'],
    }
    const frame = (observed_at: string, yen: number, foreign: Record<string, number>): WorldFxFrame => ({
      source_id: 'ecb-fx', source_url: 'https://www.ecb.europa.eu/stats/eurofxref/eurofxref-hist.zip', observed_at,
      received_at: '2030-12-03T00:00:00Z', checked_at: null, adopted_payload_sha256: receipt.body_sha256, jpy_per_eur: yen,
      quotes: Object.entries(scope).map(([currency, area_ids]) => {
        const rate = currency === 'EUR' ? 1 : foreign[currency] ?? null
        return { currency, area_ids, currency_per_eur: rate, jpy_per_currency: rate === null ? null : yen / rate }
      }),
    })
    const fiveYears = frame('2025-12-31', 60, { INR: 100, IDR: 6000, USD: 1 })
    const threeYears = frame('2027-12-31', 80, { INR: 100, IDR: 8000, USD: 1 })
    const earlier = frame('2029-12-31', 100, { INR: 100, IDR: 10000, USD: 1 })
    const third = frame('2030-09-30', 110, { INR: 100, IDR: 10000, USD: 1 })
    const october = frame('2030-10-31', 111, { INR: 100, IDR: 11100, USD: 1 })
    const newest = frame('2030-12-02', 120, { INR: 100, IDR: 12000, USD: 1 })
    const witness = { ...view, fx: [fiveYears, threeYears, earlier, third, october, newest] }
    const panel = (id: string, source = witness) => rendered(createElement(WorldFxPanel, { view: source, areaId: id }))
    const india = panel('IN')
    expect(india).toContain('参考レート · ')
    expect(india).toContain('INR（1通貨単位）')
    expect(india).toContain('2030-12-02')
    expect(india).toContain('2030-09-30')
    expect(india).toContain('2027-12-31')
    expect(india).toContain('+9.<span class="numeric-fraction">1</span>%')
    expect(india).toContain('+50.<span class="numeric-fraction">0</span>%')
    expect(india).toContain('観測 5/37か月')
    expect(india).toMatch(/aria-pressed="true"[^>]*>3年<\/button>/)
    const choose = (years: 1|3|5, source = witness) => rendered(createElement(WorldFxView, { view: source, areaId:'IN', years, selectYears: ignore }))
    const chart = (html: string) => html.match(/<svg[^>]*aria-label="INRの円換算参考レート・月次[135]年推移"[\s\S]*?<\/svg>/)?.[0] ?? ''
    const path = (html: string) => chart(html).match(/<path d="([^"]+)"/)?.[1] ?? ''
    expect(path(india).match(/M/g)).toHaveLength(4)
    expect(path(india).match(/L/g)).toHaveLength(1)
    expect(choose(1)).toContain('観測 4/13か月')
    expect(choose(1)).toContain('+20.<span class="numeric-fraction">0</span>%')
    expect(choose(5)).toContain('観測 6/61か月')
    expect(choose(5)).toContain('2025-12-31')
    expect(choose(5)).toContain('+100.<span class="numeric-fraction">0</span>%')
    expect(panel('ID')).toContain('IDR（1通貨単位）')
    expect(panel('ID')).toContain('0.<span class="numeric-fraction">0100</span>')
    expect(panel('AE')).toContain('AED（1通貨単位）')
    expect(panel('AE')).toContain('未観測')
    expect(panel('AE')).toContain('観測 0/37か月')
    expect(panel('DE')).toContain('EUR（1通貨単位）')
    expect(panel('EA')).toContain('EUR（1通貨単位）')
    expect(panel('JP')).toContain('円は比較基準です。')
    expect(panel('JP')).not.toContain('JPY（1通貨単位）')
    const gap = { ...witness, fx: [earlier, frame('2030-08-30', 102, { INR: 100 }), newest] }
    expect(panel('IN',gap)).toContain('未比較')
    expect(panel('IN',gap).split('<figure')[0]).not.toContain('2030-08-30')
    expect(chart(panel('IN',gap))).toContain('2030-08-30')
    expect(path(panel('IN',gap)).match(/L/g)).toBeNull()
    const continuous = { ...view, fx: Array.from({length:61},(_, index) => {
      const d = new Date(Date.UTC(2026, index, 0)).toISOString().slice(0,10)
      return frame(index === 60 ? '2030-12-02' : d, 100 + index, { INR:100 })
    }) }
    for (const [years, count] of [[1,13],[3,37],[5,61]] as const) {
      const html = choose(years, continuous)
      expect(html).toContain('観測 ' + count + '/' + count + 'か月')
      expect(path(html).match(/M/g)).toHaveLength(1)
      expect(path(html).match(/L/g)).toHaveLength(count - 1)
    }
    const wire = { ...continuous, macro: [], capital: [], policies: [], capital_common_quarter: null }
    expect(parseWorldView(wire).fx).toHaveLength(61)
    const tooEarly = frame('2025-11-30', 99, {INR:100})
    expect(() => parseWorldView({...wire, fx:[tooEarly,...wire.fx]})).toThrow('Invalid world observation')
    expect(() => parseWorldView({...wire, fx:[tooEarly,newest]})).toThrow('Invalid world observation')
    expect(parseWorldView({...wire, fx:gap.fx}).fx).toHaveLength(3)
    const missingRate = {...wire,fx:wire.fx.map((row,index)=>index===40 ? frame(row.observed_at,140,{USD:1}) : row)}
    const gapChart = choose(5, parseWorldView(missingRate) as typeof continuous)
    expect(gapChart).toContain('観測 60/61か月')
    expect(path(gapChart).match(/M/g)).toHaveLength(2)
    expect(path(gapChart).match(/L/g)).toHaveLength(58)
    const old = rendered(createElement(WorldContent, { view, area: 'IN', metric: 'real_gdp_qoq', selectArea: ignore, selectMetric: ignore }))
    expect(old).not.toContain('為替（円換算）')
    const full = rendered(createElement(WorldContent, { view: witness, area: 'IN', metric: 'real_gdp_qoq', selectArea: ignore, selectMetric: ignore }))
    expect(full).toContain('為替（円換算）')
    expect(full).toContain('/strategy?area=IN')
  })
  it('maps every country to actual Natural Earth geometry or the source tiny-area point and keeps EA separate', () => {
    const geometry = [...Object.keys(WORLD_COUNTRY_PATHS), ...Object.keys(WORLD_SMALL_AREAS)]
    expect(geometry.sort()).toEqual(areas.filter(row => row.kind === 'country').map(row => row.area_id).sort())
    expect(Object.keys(WORLD_SMALL_AREAS).sort()).toEqual(['HK', 'SG'])
    expect(WORLD_OTHER_LAND.length).toBeGreaterThan(100)
    expect(WORLD_VIEW_BOX).toBe('0 0 720 296')
  })
  it('uses fixed actual thresholds, not a relative country rank, zero or missing substitution', () => {
    const qoq = 'real_gdp_qoq'
    expect([-1, -.2, 0, .2, 1, null].map(value => growthBand(value, qoq))).toEqual(['low', 'negative', 'neutral', 'positive', 'high', 'missing'])
    expect([-2, -.5, 0, .5, 2, null].map(value => growthBand(value, 'real_gdp_yoy'))).toEqual(['low', 'negative', 'neutral', 'positive', 'high', 'missing'])
    expect(growthObservation(view, 'CN', qoq)).toBeUndefined()
    expect(growthObservation(view, 'IN', qoq)?.value).toBeNull()
    const map = rendered(createElement(WorldMapCard, { view, area: jp, metric: qoq, selectArea: ignore, selectMetric: ignore }))
    expect(map).toContain('2030年 Q3')
    expect(map).toContain('観測 3/28圏')
    expect(map).toMatch(/data-area="JP"[^>]*class="[^"]*world-band-negative/)
    expect(map).toMatch(/data-area="US"[^>]*class="[^"]*world-band-neutral/)
    expect(map).toMatch(/data-area="CN"[^>]*fill="url\(#/)
    expect(map).toContain('経済圏一覧（27圏＋ユーロ圏）')
    expect(map).toContain('ユーロ圏（集計）')
    expect(map).toContain('world-map-selected')
    expect(map).toContain('香港')
    expect(map).toContain('0.<span class="numeric-fraction">0</span>%')
    const yoy = rendered(createElement(WorldMapCard, { view, area: jp, metric: 'real_gdp_yoy', selectArea: ignore, selectMetric: ignore }))
    expect(yoy).toMatch(/data-area="CN"[^>]*class="[^"]*world-band-high/)
    expect(yoy).toContain('取下げ')
    expect(yoy).toContain('前年同期比')
  })
  it.each([
    ['real_gdp_qoq', [0.122377505, 1.061393241, 0.87988557, 0.632517328]],
    ['real_gdp_yoy', [1.14111584, 3.451824659, 3.272473667, 2.070629763]],
  ] as const)('marks only explicitly provisional OECD GDP in the overview for %s', (metric, values) => {
    // Four regression values from the retained 2026 Q3 OECD originals; dates and receipts are synthetic.
    const point = (id: string, value: number | null, sourceId: string, status: 'P' | 'A' = 'P', older = false): Observation => ({
      ...observation(id, metric, value, ...(older ? ['2030-04-01', '2030-06-30'] as const : [])),
      receipt: { ...receipt, source_id: sourceId }, definition: 'source observation status ' + status,
    })
    const provisional = ['DE', 'KR', 'MX', 'NL'].map((id, index) =>
      point(id, values[index]!, id === 'NL' ? 'world_oecd_extra_gdp' : 'world_oecd_g20_gdp'))
    const witness = { ...view, macro: [...provisional,
      point('JP', .2, 'world_oecd_g20_gdp', 'A'),
      point('US', .2, 'synthetic'), point('IN', null, 'world_oecd_g20_gdp'),
      point('CA', .2, 'world_oecd_g20_gdp', 'P', true),
    ] }
    const area = (id: string) => areas.find(row => row.area_id === id)!
    const map = (id: string, body = witness) => rendered(createElement(WorldMapCard, { view: body, area: area(id), metric, selectArea: ignore, selectMetric: ignore }))
    const marked = map('DE')
    const ordinary = map('DE', { ...witness, macro: witness.macro.map(row => ({ ...row, definition: 'source observation status A' })) })
    expect(marked).toContain('観測 6/28圏（暫定4圏）')
    expect(ordinary).toContain('観測 6/28圏')
    expect(ordinary).not.toContain('暫定')
    expect(marked.match(/>暫定<\/span>/g)).toHaveLength(5) // selected value and four list values
    expect(map('JP').match(/>暫定<\/span>/g)).toHaveLength(4)
    for (const row of provisional) {
      const name = area(row.area_id).name
      const title = name + '：' + growthRateLabel(row.value!, metric)
      expect(marked).toContain('<title>' + title + '（暫定）</title>')
      expect(ordinary).toContain('<title>' + title + '</title>')
    }
    const bands = (html: string) => [...html.matchAll(/data-area="([^"]+)"[^>]*class="([^"]+)"/g)].map(match => [match[1], match[2]])
    expect(bands(marked)).toEqual(bands(ordinary))
    expect(marked).toContain('<title>インド：未確認</title>')
    expect(marked).toContain('<title>カナダ：未観測</title>')
    expect(marked).toContain('<title>米国：' + growthRateLabel(.2, metric) + '</title>')
    const detail = (id: string) => rendered(createElement(WorldCountryDetail, { view: witness, area: area(id) }))
    for (const id of ['DE', 'KR', 'MX', 'NL']) expect(detail(id)).toContain('2030年 Q3 · 暫定</dd>')
    for (const id of ['JP', 'US', 'IN', 'CA']) expect(detail(id)).not.toContain('2030年 Q3 · 暫定</dd>')
    expect(detail('CA')).toContain('2030年 Q2 · 暫定</dd>')
  })
  it.each([
    ['real_gdp_qoq', -.193623871, '-0.2%超'], ['real_gdp_qoq', -.98, '-1.0%超'],
    ['real_gdp_qoq', .19, '+0.2%未満'], ['real_gdp_qoq', .98, '+1.0%未満'],
    ['real_gdp_yoy', -1.98, '-2.0%超'], ['real_gdp_yoy', -.49, '-0.5%超'],
    ['real_gdp_yoy', .49, '+0.5%未満'], ['real_gdp_yoy', 1.98, '+2.0%未満'],
    ['real_gdp_qoq', -.2, '-0.2%'], ['real_gdp_qoq', -.21, '-0.2%'],
    ['real_gdp_yoy', .5, '+0.5%'], ['real_gdp_yoy', 2.01, '+2.0%'],
    ['real_gdp_qoq', -.028519924, '0.0%未満'], ['real_gdp_yoy', .014312768, '0.0%超'],
    ['real_gdp_qoq', 0, '0.0%'],
  ] as const)('keeps displayed direction and the original band for %s (%s)', (metric, value, label) => {
    expect(growthRateLabel(value, metric)).toBe(label)
  })
  it('uses the same raw-boundary label in the map, selected detail and same-receipt trend', () => {
    // Regression values from actual observations, with synthetic dates and receipts.
    const macro = view.macro.map(row => row.area_id === 'JP' && row.metric === 'real_gdp_qoq'
      ? { ...row, value: -.193623871 } : row)
    const witness = { ...view, macro: [...macro,
      observation('JP', 'real_gdp_qoq', -.028519924, '2030-04-01', '2030-06-30'),
      observation('JP', 'real_gdp_qoq', .009304184, '2030-01-01', '2030-03-31'),
      observation('JP', 'real_gdp_qoq', 0, '2029-10-01', '2029-12-31'),
    ] }
    const map = rendered(createElement(WorldMapCard, { view: witness, area: jp, metric: 'real_gdp_qoq', selectArea: ignore, selectMetric: ignore }))
    const japan = map.match(/data-area="JP"[^>]*class="([^"]*)"[^>]*><title>([^<]*)<\/title>/)
    expect(japan?.[1]).toContain('world-band-neutral')
    expect(japan?.[2]).toBe('日本：-0.2%超')
    expect(map.includes('-0.<span class="numeric-fraction">2</span>%超')).toBe(true)
    const detail = rendered(createElement(WorldCountryDetail, { view: witness, area: jp }))
    expect(detail).toContain('-0.<span class="numeric-fraction">2</span>%超')
    expect(detail).toContain('<title>2030年 Q3：-0.2%超</title>')
    expect(detail).toContain('<title>2030年 Q2：0.0%未満</title>')
    expect(detail).toContain('<title>2030年 Q1：0.0%超</title>')
    expect(detail).toContain('<title>2029年 Q4：0.0%</title>')
    expect(detail).toContain('0.<span class="numeric-fraction">0</span>%未満')
    expect(detail).toContain('0.<span class="numeric-fraction">0</span>%超')
  })
  it('keeps actual deceleration distinct from precisely zero in the selected economy', () => {
    const nl = areas.find(item => item.area_id === 'NL')!
    const acceleration = { ...observation('NL', 'real_gdp_acceleration_pp', -.036191577999999947), unit: 'percentage_point' as const }
    const detail = (value: number) => rendered(createElement(WorldCountryDetail, { area: nl, view: { ...view, macro: [...view.macro, { ...acceleration, value }] } }))
    expect(detail(acceleration.value!)).toContain('0.<span class="numeric-fraction">0</span> pp未満')
    const flat = detail(0)
    expect(flat).toContain('0.<span class="numeric-fraction">0</span> pp</span>')
    expect(flat).not.toContain('pp未満')
  })
  it('keeps the selected-country overview first, then actual detailed evidence and common-period capital', () => {
    const html = rendered(createElement(WorldContent, { view, area: 'JP', metric: 'real_gdp_qoq', selectArea: ignore, selectMetric: ignore }))
    expect(html.indexOf('世界の景気')).toBeLessThan(html.indexOf('日本の経済'))
    expect(html.indexOf('日本の経済')).toBeLessThan(html.indexOf('資本移動'))
    expect(html.indexOf('資本移動')).toBeLessThan(html.indexOf('政策・産業'))
    expect(html.indexOf('政策・産業')).toBeLessThan(html.indexOf('戦略を見る'))
    expect(html).toMatch(/href="\/strategy"[^>]*>[\s\S]*?戦略を見る/)
    expect(html).not.toContain('href="/opportunities/')
    expect(html).toContain('物価・前年同月比')
    expect(html).toContain('2030/10')
    expect(html).toContain('政策金利')
    expect(html).toContain('2030-11-01')
    expect(html).toContain('制度税率')
    expect(html).toContain('各公表時点の状態')
    expect(html).toContain('交付・支払')
    expect(html).toContain('https://example.com/test-only')
    expect(html).not.toContain('999,999')
    expect(html).not.toContain('銀行貸出の延滞')
  })
  it('retains the latest missing policy and labels the earlier same-receipt actual separately', () => {
    const ph = areas.find(item => item.area_id === 'PH')!
    const prior = { ...observation('PH', 'policy_rate', 5.75, '2030-12-04', '2030-12-04'), frequency: 'daily' as const }
    const missing = { ...observation('PH', 'policy_rate', null, '2030-12-06', '2030-12-06'), frequency: 'daily' as const, receipt }
    const detail = (macro: Observation[]) => rendered(createElement(WorldCountryDetail, { view: { ...view, macro }, area: ph }))
    const html = detail([prior, missing])
    expect(html).toContain('未確認')
    expect(html).toContain('2030-12-06')
    expect(html).toContain('最後の実測')
    expect(html).toContain('5.<span class="numeric-fraction">8</span>%')
    expect(html).toContain('2030-12-04')
    expect(html).toContain('政策金利 · 2030-12-04')
    expect(detail([missing])).not.toContain('最後の実測 ')
    expect(detail([prior])).not.toContain('最後の実測 ')
    expect(detail([prior, { ...missing, status: 'withdrawn' }])).not.toContain('最後の実測 ')
    expect(detail([{ ...prior, receipt: { ...receipt, body_sha256: 'c'.repeat(64) } }, missing])).not.toContain('最後の実測 ')
  })
  it('compares both production measures in the latest adequately covered month and never substitutes another month', () => {
    // Synthetic source-shaped receipt and values; no live figures in the fixture.
    const productionReceipt = { ...receipt, source_id: 'world_oecd_industrial_production' }
    const monthly = (areaId: string, metric: typeof PRODUCTION_METRICS[number], value: number | null,
      month = '2030-10', provisional = false): Observation => ({
      ...observation(areaId, metric, value, month + '-01', month + (month.endsWith('-11') ? '-30' : '-31')),
      frequency: 'monthly',
      receipt: productionReceipt,
      definition: '試験 current level 100 (status A); prior-year level 100 (status ' + (provisional ? 'P' : 'A') + ')',
    })
    const macro = [...view.macro,
      ...['JP', 'US', 'DE', 'EA'].flatMap(id => PRODUCTION_METRICS.map((metric, i) =>
        monthly(id, metric, id === 'EA' ? 0 : i === 0 ? -1.2 : 2.3, '2030-10', id === 'DE' && i === 1))),
      monthly('ZA', 'manufacturing_production_yoy', -3.5),
      monthly('CN', 'industrial_production_yoy', null),
      monthly('CN', 'industrial_production_yoy', 9.9, '2030-01'),
      monthly('US', 'industrial_production_yoy', 4.2, '2030-11'),
      monthly('US', 'manufacturing_production_yoy', 5.6, '2030-11'),
    ]
    const witness = { ...view, macro }
    const common = industrialProductionComparison(witness, 'US')!
    expect(common.month).toBe('2030-10-01')
    expect(common.counts).toEqual([4, 5])
    expect(common.extent).toBe(4)
    expect(common.selected.industrial_production_yoy?.value).toBe(-1.2)
    expect(common.latest.map(row => row.value)).toEqual([4.2, 5.6])
    const china = industrialProductionComparison(witness, 'CN')!
    expect(china.latest).toEqual([])
    expect(china.selected.industrial_production_yoy?.value).toBeNull()
    expect(china.selected.manufacturing_production_yoy).toBeUndefined()
    const detail = (id: string, source = witness) => rendered(createElement(WorldCountryDetail, { view: source, area: areas.find(row => row.area_id === id)! }))
    const us = detail('US')
    expect(us).toContain('同月比較 · 2030/10')
    expect(us).toContain('鉱工業生産（建設除く） · 4/28圏')
    expect(us).toContain('製造業生産 · 5/28圏')
    expect(us).toContain('-1.<span class="numeric-fraction">2</span>%')
    expect(us).toContain('+2.<span class="numeric-fraction">3</span>%')
    expect(us).toContain('経済圏別の同月比較')
    expect(us).toContain('ユーロ圏20か国（EA20）')
    expect(us).toMatch(/ドイツ<\/th>[\s\S]*?暫定値を含む/)
    expect(us).toContain('5.<span class="numeric-fraction">6</span>%')
    expect(us).toContain('別の観測期（同月比較の対象外）')
    expect(us).toContain('2030/11')
    expect(detail('CN')).not.toContain('9.<span class="numeric-fraction">9</span>%')
    expect(detail('CN')).toMatch(/鉱工業生産（建設除く） · 4\/28圏[\s\S]*?未確認/)
    expect(detail('ZA')).toMatch(/鉱工業生産（建設除く） · 4\/28圏[\s\S]*?未観測[\s\S]*?-3.<span class="numeric-fraction">5<\/span>%/)
    expect(detail('EA')).toContain('0.<span class="numeric-fraction">0</span>%')

    const insufficient = { ...view, macro: [monthly('JP', 'industrial_production_yoy', 7.3)] }
    const unavailable = industrialProductionComparison(insufficient, 'JP')!
    expect(unavailable.month).toBeUndefined()
    expect(unavailable.latest[0]?.value).toBe(7.3)
    expect(detail('JP', insufficient)).toContain('同月比較の観測圏が不足')
    expect(detail('JP', insufficient)).toContain('7.<span class="numeric-fraction">3</span>%')
    expect(detail('JP', insufficient)).not.toContain('経済圏別の同月比較')
    expect(detail('CN', insufficient)).toContain('この経済圏は未観測')
    expect(detail('JP', view)).not.toContain('生産数量・前年同月比')
  })
  it('compares non-auto retail volume in a common month and separates missing and estimated observations from last comparable rates', () => {
    // Synthetic monthly source-shaped rows. A missing denominator or estimate is not an observed growth rate.
    const retailReceipt = { ...receipt, source_id: 'world_oecd_retail_volume' }
    const monthly = (areaId: string, value: number | null, month = '2030-10', reason = ''): Observation => ({
      ...observation(areaId, 'retail_trade_volume_yoy', value, month + '-01', month + (month.endsWith('-10') ? '-31' : '-30')),
      frequency: 'monthly', receipt: retailReceipt, definition: '試験: G47 retail trade volume, current level 100 ' + reason,
    })
    const macro = [
      monthly('JP', 1.3), monthly('DE', -2.1, '2030-10', '(status P)'), monthly('KR', -5.1), monthly('EA', .3),
      monthly('FR', 2.4), monthly('US', null, '2030-10', 'prior-year month unreturned'), monthly('US', 2.7, '2030-09'),
      monthly('FR', null, '2030-11', '(status E); sender-estimated level excluded'), monthly('GB', 2.9, '2030-11'),
    ]
    const witness = { ...view, macro: [...view.macro, ...macro] }
    const us = retailVolumeComparison(witness, 'US')!
    expect(us.month).toBe('2030-10-01')
    expect(us.count).toBe(5)
    expect(us.extent).toBe(6)
    expect(us.selected?.value).toBeNull()
    expect(us.other).toBeUndefined()
    expect(us.last?.value).toBe(2.7)
    const fr = retailVolumeComparison(witness, 'FR')!
    expect(fr.selected?.value).toBe(2.4)
    expect(fr.other?.value).toBeNull()
    expect(fr.last).toBeUndefined()
    const gb = retailVolumeComparison(witness, 'GB')!
    expect(gb.selected).toBeUndefined()
    expect(gb.other?.value).toBe(2.9)
    const detail = (id: string, source = witness) => rendered(createElement(WorldCountryDetail, { view: source, area: areas.find(row => row.area_id === id)! }))
    expect(detail('JP')).toContain('自動車・二輪車を除く · 2030/10 · 5/28圏')
    expect(detail('US')).toContain('前年同月値なし')
    expect(detail('US')).toContain('最後の比較可能値（2030/09）')
    expect(detail('US')).toContain('+2.<span class="numeric-fraction">7</span>%')
    expect(detail('FR')).toContain('別の観測期（2030/11）')
    expect(detail('FR')).toContain('推計値のため比較なし')
    expect(detail('FR')).not.toContain('最後の比較可能値')
    expect(detail('GB')).toContain('別の観測期（2030/11）')
    expect(detail('GB')).toContain('+2.<span class="numeric-fraction">9</span>%')
    expect(detail('EA')).toContain('ユーロ圏20か国（EA20）')
    expect(detail('DE')).toContain('暫定値を含む')
    expect(detail('ID')).not.toContain('最後の比較可能値')
    expect(detail('ID')).not.toContain('別の観測期')
    expect(detail('JP', view)).not.toContain('小売販売数量・前年同月比')
    const insufficient = { ...view, macro: [...view.macro, monthly('JP', 7.3)] }
    expect(retailVolumeComparison(insufficient, 'JP')?.month).toBeUndefined()
    expect(detail('JP', insufficient)).toContain('同月比較の観測圏が不足')
    expect(detail('JP', insufficient)).toContain('+7.<span class="numeric-fraction">3</span>%')
    expect(detail('ID', insufficient)).toContain('この経済圏は未観測')
    expect(detail('JP', insufficient)).not.toContain('経済圏別の小売数量・同月比較')
  })
  it('compares actual real goods/services trade only in the fixed GDP quarter and retains partial and older observations separately', () => {
    // Source-shaped synthetic P6/P7 rows with an exact prior-quarter non-substitution witness.
    const volumeReceipt = { ...receipt, source_id: 'world_oecd_g20_trade_volume' }
    const tradeRow = (areaId: string, metric: typeof REAL_TRADE_METRICS[number][number], value: number | null,
      period = '2030-07-01', end = '2030-09-30', provisional = false): Observation => ({
      ...observation(areaId, metric, value, period, end),
      receipt: volumeReceipt, definition: '合成 real goods/services chained volume; source observation status ' + (provisional ? 'P' : 'A'),
    })
    const macro = [
      ...['JP','US','DE','EA'].flatMap(areaId => REAL_TRADE_METRICS.flat().map((metric, index) =>
        tradeRow(areaId, metric, index === 0 ? -1.3 : index === 1 ? 4.4 : index === 2 ? 3.5 : -2.1, undefined, undefined, areaId === 'DE'))),
      tradeRow('ID','real_exports_qoq',1.9), tradeRow('ID','real_imports_qoq',null),
      tradeRow('CN','real_exports_qoq',9.9,'2030-04-01','2030-06-30'),
    ]
    const witness = { ...view, macro: [...view.macro, ...macro] }
    const common = realTradeComparison(witness,'JP')!
    expect(common.quarter).toBe('2030-07-01')
    expect(common.count).toBe(4)
    expect(common.extent).toEqual([5,4])
    expect(common.selected.real_exports_qoq?.value).toBe(-1.3)
    expect(common.selected.real_imports_yoy?.value).toBe(-2.1)
    expect(realTradeComparison(witness,'CN')?.selected.real_exports_qoq).toBeUndefined()
    const detail = (id: string, source=witness) => rendered(createElement(WorldCountryDetail, { view: source, area: areas.find(row=>row.area_id===id)! }))
    const jp = detail('JP')
    expect(jp).toContain('国民経済計算 · 2030年 Q3 · 4指標実測 4/28圏')
    expect(jp).toContain('-1.<span class="numeric-fraction">3</span>%')
    expect(jp).toContain('+4.<span class="numeric-fraction">4</span>%')
    expect(jp).toContain('+3.<span class="numeric-fraction">5</span>%')
    expect(jp).toContain('-2.<span class="numeric-fraction">1</span>%')
    expect(jp).toContain('財・サービス輸出')
    expect(jp).toContain('財・サービス輸入')
    expect(detail('EA')).toContain('ユーロ圏21か国（EA21）')
    expect(detail('DE')).toContain('暫定値を含む')
    expect(detail('CN')).not.toContain('9.<span class="numeric-fraction">9</span>%')
    expect(detail('ID')).toContain('未確認')
    const absent = { ...view, macro: [...view.macro, tradeRow('JP','real_exports_qoq',7.7,'2030-04-01','2030-06-30')] }
    expect(detail('JP',absent)).toContain('GDPと同じ四半期は未観測です。')
    expect(detail('JP',absent)).not.toContain('7.<span class="numeric-fraction">7</span>%')
    expect(detail('JP',view)).not.toContain('実質輸出・輸入')
  })
  it('plots same-receipt quarters without filling a gap or combining a different source vintage', () => {
    const earlier = observation('JP', 'real_gdp_qoq', 0, '2030-01-01', '2030-03-31')
    const same = rendered(createElement(WorldContent, { view: { ...view, macro: [...view.macro, earlier] }, area: 'JP', metric: 'real_gdp_qoq', selectArea: ignore, selectMetric: ignore }))
    expect(same).toContain('同一受領原本の実質GDP・前期比の推移')
    expect(same).toContain('観測 2/3期')
    expect(same).toMatch(/2030年 Q2<\/th><td[^>]*><span[^>]*>未観測/)
    const different = rendered(createElement(WorldContent, { view: { ...view, macro: [...view.macro, { ...earlier, receipt: { ...receipt, body_sha256: 'c'.repeat(64) } }] }, area: 'JP', metric: 'real_gdp_qoq', selectArea: ignore, selectMetric: ignore }))
    expect(different).not.toContain('同一受領原本の実質GDP・前期比の推移')
    expect(different).toContain('観測 1/1期')
    expect(different).toContain('同一受領版の実測は1件です。')
  })
  it('marks OECD extra-country GDP provisional values without inferring status for other sources', () => {
    const earlier = observation('NL', 'real_gdp_qoq', 0.1, '2030-04-01', '2030-06-30')
    const recent = observation('NL', 'real_gdp_qoq', 0.2)
    const body = (source_id: string) => ({ ...view, macro: [...view.macro, earlier, recent].map(row => row.area_id === 'NL'
      ? { ...row, receipt: { ...receipt, source_id }, definition: 'source observation status P' } : row) })
    const html = (source_id: string) => rendered(createElement(WorldHistoryView, { view: body(source_id), areaId: 'NL', metric: 'real_gdp_qoq', selectMetric: ignore }))
    expect(html('world_oecd_extra_gdp')).toContain('○ 暫定値を含む')
    expect(html('world_oecd_extra_gdp')).toContain('2030年 Q3：+0.2% · 暫定値を含む')
    expect(html('world_oecd_g20_gdp')).toContain('○ 暫定値を含む')
    expect(html('synthetic')).not.toContain('暫定値を含む')
  })
  it('shows the retained monthly headline CPI trend without filling gaps or inferring euro-area membership', () => {
    // Synthetic source-shaped rows; actual CPI coordinates and original receipts are preserved.
    const cpiReceipt = { ...receipt, source_id: 'world_bis_headline_cpi', edition: 'BIS:WS_LONG_CPI(1.0)' }
    const point = (area: string, start: string, end: string, value: number | null, status = 'A'): Observation => ({
      ...observation(area, 'headline_cpi_yoy', value, start, end), frequency: 'monthly', receipt: cpiReceipt,
      definition: 'BIS consumer prices, year-on-year change; source observation status ' + status,
    })
    const macro = [
      ...view.macro, point('US', '2030-08-01', '2030-08-31', 3.1),
      point('US', '2030-09-01', '2030-09-30', 3.7), point('US', '2030-10-01', '2030-10-31', null, 'M'),
      point('US', '2030-11-01', '2030-11-30', 3.6),
      point('EA', '2030-10-01', '2030-10-31', 4), point('EA', '2030-11-01', '2030-11-30', 3.7, 'P'),
    ]
    const data = parseWorldView({ ...view, macro })
    const chart = (areaId: string, metric: 'headline_cpi_yoy' | 'real_gdp_qoq' = 'headline_cpi_yoy') =>
      rendered(createElement(WorldHistoryView, { view: data, areaId, metric, selectMetric: ignore }))
    expect(chart('JP', 'real_gdp_qoq')).toContain('<option value="headline_cpi_yoy">物価・前年同月比</option>')
    const us = chart('US')
    expect(macroHistory(data, 'US', 'headline_cpi_yoy')?.points.map(row => row.value)).toEqual([3.1, 3.7, null, 3.6])
    expect(us).toContain('2030/08〜2030/11 · 同一受領版')
    expect(us).toContain('観測 3/4か月')
    expect(us).toMatch(/2030\/10<\/th><td[^>]*><span[^>]*>未確認/)
    const path = us.match(/<path d="([^"]+)" class="stroke-chart-1 fill-none"/)?.[1] ?? ''
    expect(path.match(/M/g)).toHaveLength(2)
    expect(path.match(/L/g)).toHaveLength(1)
    expect(us).toContain('BIS:WS_LONG_CPI(1.0)')
    const ea = chart('EA')
    expect(ea).toContain('同一受領版 · EA（BIS集計）')
    expect(ea).not.toContain('EA20')
    expect(ea).not.toContain('EA21')
    expect(ea).toContain('○ 暫定値を含む')
    expect(chart('ID')).toContain('この指標の観測期は未収録です。')
  })
  it('compares two economic areas only on the same metric, retained source and common calendar', () => {
    const source = { ...receipt, source_id: 'world_oecd_g20_household_consumption' }
    const metric = 'real_household_consumption_yoy' as const
    const point = (areaId: string, quarter: number, value: number | null, nativeReceipt = source): Observation => ({
      ...observation(areaId, metric, value, '2030-0' + (quarter * 3 - 2) + '-01', '2030-0' + (quarter * 3) + (quarter === 1 ? '-31' : '-30')),
      receipt: nativeReceipt, definition: '家計・NPISH、同一受領版',
    })
    const rows = [
      point('IN', 1, 5), point('IN', 2, null), point('IN', 3, 7),
      point('ID', 1, 4), point('ID', 3, 5),
      point('EA', 1, 1), point('EA', 2, 2), point('EA', 3, 3),
      point('US', 1, 99), point('US', 3, 99, { ...source, body_sha256: 'c'.repeat(64) }),
      point('DE', 1, 9), point('FR', 2, 4), point('FR', 3, 3),
      { ...point('CN', 1, 6), metric: 'real_household_consumption_qoq' as const },
      { ...point('CN', 3, 7), metric: 'real_household_consumption_qoq' as const },
    ]
    const body = parseWorldView({ ...view, macro: [...view.macro, ...rows] })
    const primary = macroHistory(body, 'IN', metric)
    const options = comparableMacroHistories(body, 'IN', metric, primary)
    expect(options.map(row => row.area.area_id)).toEqual(['ID', 'EA'])
    expect(options[0]?.points.map(row => row.value)).toEqual([4, null, 5])
    const chart = (comparisonArea?: string) => rendered(createElement(WorldHistoryView, {
      view: body, areaId: 'IN', metric, selectMetric: ignore, comparisonArea, selectComparisonArea: ignore,
    }))
    const single = chart()
    expect(single).toContain('比較なし')
    expect(single).toContain('<option value="ID">インドネシア</option>')
    expect(single).not.toContain('<option value="US">')
    expect(single).not.toContain('stroke-dasharray="4 3"')
    expect(single).toContain('観測 2/3期')
    const compared = chart('ID')
    expect(compared).toContain('インド · 観測 2/3期')
    expect(compared).toContain('インドネシア · 観測 2/3期（破線）')
    const paths = [...compared.matchAll(/<path d="([^"]+)" class="stroke-(?:chart-1|primary-ink) fill-none"/g)].map(match => match[1]!)
    expect(paths).toHaveLength(2)
    expect(paths.every(path => path.match(/M/g)?.length === 2 && !path.includes('L'))).toBe(true)
    expect(compared).toContain('インドネシア · 2030年 Q3：+5.0%')
    expect(compared).toContain('未観測')
    expect(compared).toContain('未確認')
    expect(compared).not.toContain('99.<span class="numeric-fraction">0</span>%')
    expect(chart('US')).not.toContain('stroke-dasharray="4 3"')
    expect(chart('EA')).toContain('ユーロ圏 · EA21')
  })
  it('keeps a selected 60-month actual-calendar history with explicit missing, estimated and other-receipt gaps', () => {
    const retailReceipt = { ...receipt, source_id: 'world_oecd_retail_volume' }
    const dates = (month: number) => {
      const start = new Date(Date.UTC(2025, 11 + month, 1)).toISOString().slice(0, 10)
      const end = new Date(Date.UTC(2026, month, 0)).toISOString().slice(0, 10)
      return [start, end] as const
    }
    const history = Array.from({ length: 60 }, (_, month): Observation => {
      const [start, end] = dates(month)
      const absent = month === 15 || month === 44
      return { ...observation('JP', 'retail_trade_volume_yoy', absent ? null : month % 10 - 4, start, end),
        frequency: 'monthly', receipt: month === 30 ? { ...retailReceipt, body_sha256: 'c'.repeat(64) } : retailReceipt,
        definition: month === 15 ? 'prior-year month unreturned' : month === 44 ? 'sender-estimated level excluded'
          : month === 5 ? 'same received level (status P)' : 'same received level ' + month }
    })
    const data = { ...view, macro: [...view.macro, ...history, { ...history[0]!, area_id: 'US', value: 88 }] }
    const trend = macroHistory(data, 'JP', 'retail_trade_volume_yoy')!
    expect(trend.points).toHaveLength(60)
    expect(trend.count).toBe(57)
    expect(trend.points[15]?.row?.status).toBe('missing')
    expect(trend.points[30]?.row).toBeUndefined()
    expect(trend.points[44]?.row?.definition).toContain('sender-estimated')
    expect(trend.points[0]?.period).toBe('2025-12-01')
    expect(trend.points.at(-1)?.period).toBe('2030-11-01')
    const html = rendered(createElement(WorldHistoryView, { view: data, areaId: 'JP', metric: 'retail_trade_volume_yoy', selectMetric: ignore }))
    expect(html).toContain('2025/12〜2030/11 · 同一受領版')
    expect(html).toContain('観測 57/60か月')
    expect(html).toContain('前年同月値なし')
    expect(html).toContain('推計値のため比較なし')
    expect(html).toContain('○ 暫定値を含む')
    expect(html).toContain('https://example.com/test-only')
    const path = html.match(/<path d="([^"]+)" class="stroke-chart-1 fill-none"/)?.[1] ?? ''
    expect(path.match(/M/g)).toHaveLength(4)
    expect(path.match(/L/g)).toHaveLength(53)
    expect(html).not.toContain('88.<span class="numeric-fraction">0</span>%')
    const missing = rendered(createElement(WorldHistoryView, { view: data, areaId: 'ID', metric: 'retail_trade_volume_yoy', selectMetric: ignore }))
    expect(missing).toContain('この指標の観測期は未収録です。')
    expect(missing).not.toContain('観測 57/60か月')
  })
  it('keeps quarterly export/import history separate from monthly and other metrics or source editions', () => {
    const tradeReceipt = { ...receipt, source_id: 'world_oecd_g20_trade_volume' }
    const rows = Array.from({ length: 20 }, (_, index): Observation => {
      const start = new Date(Date.UTC(2025, 9 + index * 3, 1)).toISOString().slice(0, 10)
      const end = new Date(Date.UTC(2026, index * 3, 0)).toISOString().slice(0, 10)
      const value = index === 8 ? null : index % 4 - 2
      return { ...observation('EA', 'real_imports_qoq', value, start, end), receipt: tradeReceipt,
        definition: value === null ? 'EA21 source-estimated value excluded from observed comparison; source observation status E' : index === 9 ? 'EA21 source observation status P' : 'EA21 source observation status A' }
    })
    const data = { ...view, macro: [...view.macro, ...rows, { ...rows[0]!, metric: 'real_exports_qoq' as const, value: 99 }] }
    const trend = macroHistory(data, 'EA', 'real_imports_qoq')!
    expect(trend.points).toHaveLength(20)
    expect(trend.count).toBe(19)
    const html = rendered(createElement(WorldHistoryView, { view: data, areaId: 'EA', metric: 'real_imports_qoq', selectMetric: ignore }))
    expect(html).toContain('2025年 Q4〜2030年 Q3 · 同一受領版 · EA21')
    expect(html).toContain('観測 19/20期')
    expect(html).toContain('推計値のため比較なし')
    expect(html).toContain('同一受領原本の実質輸入・前期比の推移')
    expect(html).toContain('暫定値を含む')
    expect(html).not.toContain('99.<span class="numeric-fraction">0</span>%')
  })
  it('plots the selected area’s quarterly capital transactions with true zero, explicit gaps and no mixed currency or edition', () => {
    const source = { ...receipt, source_id: 'world_oecd_bop' }
    const point = (start: string, end: string, value: number | null): Capital => ({
      ...flow('IN', 'portfolio', value), period_start: start, period_end: end, receipt: source,
    })
    const rows: Capital[] = [
      point('2029-01-01', '2029-03-31', 2_000_000_000),
      point('2029-04-01', '2029-06-30', -1_000_000_000),
      point('2029-07-01', '2029-09-30', 0),
      { ...point('2029-10-01', '2029-12-31', null), assets: 100, liabilities: 200, reported_net: 999,
        reported_net_basis: 'liabilities_minus_assets', net_reconciliation: 'inconsistent_reported_net' },
      { ...point('2030-01-01', '2030-03-31', 99_000_000_000), receipt: { ...source, body_sha256: 'c'.repeat(64) } },
      { ...point('2030-04-01', '2030-06-30', 88_000_000_000), currency: 'JPY' },
      point('2030-07-01', '2030-09-30', -500_000_000),
      { ...point('2030-07-01', '2030-09-30', 7_000_000_000), category: 'direct' },
    ]
    const body = parseWorldView({ ...view, capital: [...view.capital, ...rows] })
    const history = capitalHistory(body, 'IN', 'portfolio')!
    expect(history.points.map(point => point.value)).toEqual([2_000_000_000, -1_000_000_000, 0, null, null, null, -500_000_000])
    expect(history.count).toBe(4)
    expect(history.inconsistent).toBe(1)
    expect(history.points[3]?.row?.reported_net).toBe(999)
    expect(history.points[4]?.row).toBeUndefined()
    expect(history.points[5]?.row).toBeUndefined()
    const chart = (category: Capital['category'], area = 'IN') => rendered(createElement(WorldCapitalHistory, {
      view: body, area: areas.find(item => item.area_id === area)!, category, selectCategory: ignore,
    }))
    const portfolio = chart('portfolio')
    expect(portfolio).toContain('2029年 Q1〜2030年 Q3 · 同一受領版 · 10億 USD')
    expect(portfolio).toContain('実測 4/7期 · 原表不整合 1期')
    expect(portfolio).toContain('× 原表不整合')
    expect(portfolio).toContain('● 実測0')
    expect(portfolio).toContain('2029年 Q4：原表不整合')
    expect(portfolio).toContain('2030年 Q1：未確認')
    expect(portfolio).toContain('2030年 Q2：未確認')
    expect(portfolio).toContain('2029年 Q3：0 USD')
    expect(portfolio).not.toContain('99,000,000,000')
    expect(portfolio).not.toContain('88,000,000,000')
    expect(portfolio).not.toContain('999 USD')
    const bars = [...portfolio.matchAll(/<rect x="[^"]+" y="([^"]+)" width="[^"]+" height="([^"]+)" class="fill-chart-1"/g)]
    expect(bars).toHaveLength(3)
    expect(Number(bars[0]?.[1])).toBeLessThan(53)
    expect(Number(bars[1]?.[1])).toBe(53)
    expect(portfolio).toMatch(/<circle[^>]+cy="53"[^>]+class="fill-chart-1 stroke-chart-edge"/)
    expect(chart('direct')).toContain('7,000,000,000 USD')
    expect(chart('other')).toContain('この区分の観測期は未収録です。')
    expect(chart('portfolio', 'CN')).toBe('')
  })
  it('shows monthly TIC as a US-reported aggregate, preserves original signs and does not mix source editions', () => {
    // Synthetic source-shaped data only. Missing cells remain unrecorded.
    const ticReceipt = { ...receipt, source_id: 'world_us_tic_monthly', request_key: '2030-11-30' }
    const make = (id: string, line: number, measure: WorldTicObservation['measure'], basis: WorldTicObservation['basis'],
      value: number, month = '2030-11'): WorldTicObservation => ({
      reporter_area_id: 'US', series_id: id, source_line: line, source_label: '合成原表行 ' + line,
      measure, basis, sector: 'total', period_start: month + '-01', period_end: month + (month.endsWith('-10') ? '-31' : '-30'),
      published_on: '2030-12-01', value_usd_billion: value, definition: '試験専用の原表定義', receipt: ticReceipt,
    })
    const rows = [
      make('domestic_long_term', 3, 'securities_transaction', 'foreign_net_us_acquisition', -29.1),
      make('foreign_long_term', 16, 'securities_transaction', 'us_net_foreign_sales', 15.4),
      make('net_long_term_transactions', 19, 'securities_transaction', 'net_long_term_inflow', -13.7),
      make('other_long_term_acquisitions', 20, 'other_acquisition_adjustment', 'net_long_term_inflow', 0),
      make('net_long_term_acquisitions', 21, 'adjusted_acquisition', 'net_long_term_inflow', -13.7),
      make('short_term_custody', 22, 'custody_liability_change', 'foreign_liability_increase', 39.5),
      make('banks_net_dollar_liabilities', 29, 'bank_liability_change', 'bank_net_liability_increase', -6.8),
      make('monthly_portfolio_inflows', 30, 'mixed_portfolio_inflow', 'net_dollar_portfolio_inflow', 19.1),
      make('monthly_portfolio_inflows', 30, 'mixed_portfolio_inflow', 'net_dollar_portfolio_inflow', 265.6, '2030-10'),
      { ...make('foreign_long_term', 16, 'securities_transaction', 'us_net_foreign_sales', 777.7, '2030-10'), receipt: { ...ticReceipt, source_url: 'https://example.com/another-edition' } },
      { ...make('domestic_long_term_private', 4, 'securities_transaction', 'foreign_net_us_acquisition', -1.1), sector: 'private' as const },
    ]
    const compared = ticComparison(rows)!
    expect(compared.months).toEqual(['2030-10-01', '2030-11-01'])
    expect(compared.primary).toHaveLength(6)
    expect(compared.extent).toBe(270)
    expect(compared.primary.find(series => series.id === 'foreign_long_term')!.points.map(row => row?.value_usd_billion)).toEqual([undefined, 15.4])
    expect(compared.original.find(({ row }) => row.source_line === 20)?.points[1]?.value_usd_billion).toBe(0)
    const witness = { ...view, tic: rows }
    const selected = (id: string, source = witness) => rendered(createElement(WorldCapitalCard, { view: source, area: areas.find(row => row.area_id === id)! }))
    const us = selected('US')
    expect(us).toMatch(/<details open=""[^>]*>[\s\S]*?米国の証券・資金移動（月次TIC）/)
    const japan = selected('JP')
    expect(japan).not.toMatch(/<details open=""/)
    expect(japan).toContain('米国報告の対外集計（国別配分ではない）')
    for (const html of [us, japan]) {
      expect(html).toContain('2030年 Q3')
      expect(html).toContain('2030/10〜2030/11')
      expect(html).toContain('10億米ドル')
      expect(html).toContain('非季調')
      expect(html).toContain('TIC総計（混合）')
      expect(html).toContain('米国による外国長期証券の純売却')
      expect(html).toContain('+15.<span class="numeric-fraction">4</span>')
      expect(html).toContain('-29.<span class="numeric-fraction">1</span>')
      expect(html).toContain('未収録')
      expect(html).not.toContain('777.<span')
      expect(html).toContain('上の行を合算しません')
      expect(html).toContain('20 · 合成原表行 20')
      expect(html).toContain('収録した原表系列・符号の定義')
      expect(html).toContain('民間区分には国際・地域機関を含みます。')
      expect(html).toContain('その他取得の調整')
      expect(html).toContain('調整後取得')
      expect(html).toContain('0.<span class="numeric-fraction">0</span>')
      expect(html).toContain('2030-12-01')
      expect(html).toContain('https://example.com/test-only')
    }
    const noTic = selected('US', { ...witness, tic: [] })
    expect(noTic).not.toContain('米国の証券・資金移動（月次TIC）')
    const onlyTic = selected('US', { ...witness, capital: [], capital_common_quarter: null })
    expect(onlyTic).toContain('比較できる実取引は未確認です。')
    expect(onlyTic).toContain('米国の証券・資金移動（月次TIC）')
  })
  it('does not call a partial capital view complete or display an absent value as zero', () => {
    const html = rendered(createElement(WorldCapitalCard, { view, area: jp }))
    expect(html).toContain('純流入 · 重点圏 1/6圏で3区分確認（試用）')
    expect(html).toContain('2030年 Q2（0/6圏）')
    expect(html).toContain('2030年 Q3（1/6圏）')
    expect(html).toContain('100,000')
    expect(html).toContain('-80,000')
    expect(html).toContain('未確認')
    expect(html).not.toContain('999,999')
    const empty = rendered(createElement(WorldCapitalCard, { view: { ...view, capital: [], capital_common_quarter: null }, area: jp }))
    expect(empty).toContain('比較できる実取引は未確認です。')
    expect(empty).not.toContain('0 USD')
  })
  it('preserves raw inconsistent BOP amounts and excludes them from comparable net counts', () => {
    const inconsistent = { ...flow('JP', 'other', null), assets: 100_000, liabilities: 120_000,
      reported_net: -99_999, reported_net_basis: 'assets_minus_liabilities' as const, net_reconciliation: 'inconsistent_reported_net' as const }
    const data = { ...view, capital: view.capital.map(row => row.area_id === 'JP' && row.category === 'other' ? inconsistent : row) }
    const parsed = parseWorldView(data)
    const html = rendered(createElement(WorldCapitalCard, { view: parsed, area: jp }))
    expect(html).toContain('純流入 · 重点圏 1/6圏で3区分確認（試用）')
    expect(html).toContain('原表不整合 · 純流入の比較対象外')
    expect(html).toContain('原表純額（資産−負債）')
    expect(html).toContain('100,000')
    expect(html).toContain('120,000')
    expect(html).toContain('-99,999')
    expect(parsed.capital.find(row => row.area_id === 'JP' && row.category === 'other')?.net_inflow).toBeNull()
    expect(() => parseWorldView({ ...data, capital: data.capital.map(row => row === inconsistent ? { ...row, net_inflow: 20_000 } : row) })).toThrow()
  })
  it('does not present a missing event collection as the absence of policy', () => {
    const empty = rendered(createElement(WorldPolicyCard, { view: { ...view, policies: [] }, area: jp }))
    expect(empty).toContain('保存された公式政策の観測はまだありません。')
    expect(empty).not.toContain('制度の変更なし')
  })
})
