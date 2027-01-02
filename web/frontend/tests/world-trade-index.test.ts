import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { MemoryRouter } from 'react-router'
import { describe, expect, it } from 'vitest'

import type { MarketObservation, WorldTradeIndex, WorldTradeObservation, WorldView } from '../src/api/types'
import { WorldTradeCard, WorldTradeRows } from '../src/components/WorldTradeCard'
import { WorldTradeIndexPanel } from '../src/components/WorldTradeIndexPanel'
import { TooltipProvider } from '../src/components/ui/tooltip'
import { tradeIndexScope, tradeScope } from '../src/lib/world-trade-presentation'
import { WorldContent } from '../src/pages/WorldPage'

// Official-value regression witnesses, with synthetic dates and receipts only for tests.
const receipt = { source_id: 'test', request_key: '2030-11-30', source_url: 'https://example.com/test-only', body_sha256: 'a'.repeat(64), received_at: '2030-12-25T00:00:00Z', edition: 'test edition' }
const row: WorldTradeIndex = {
  reporter_area_id: 'JP', partner_code: 'WORLD', partner_label: 'WORLD', partner_kind: 'aggregate', direction: 'import',
  period_start: '2030-11-01', period_end: '2030-11-30', published_on: '2030-12-25', base_year: 2020, observation_status: 'provisional',
  value_index: 212.5, quantity_index: 102.6, price_index: 207.1, value_yoy_percent: 27.5, quantity_yoy_percent: 4.2, price_yoy_percent: 22.3,
  definition: 'test index, not a commodity price', receipt,
}
const earlier = (start: string, end: string, overrides: Partial<WorldTradeIndex> = {}): WorldTradeIndex => ({
  ...row, period_start: start, period_end: end, observation_status: 'reported', ...overrides,
})
const us = { partner_code: 'US', partner_label: 'USA', partner_kind: 'country' } as const
const cn = { partner_code: 'CN', partner_label: 'CHINA', partner_kind: 'country' } as const
const eu = { partner_code: 'EU', partner_label: 'EU' } as const
const indices: WorldTradeIndex[] = [
  earlier('2030-07-01', '2030-07-31', { price_index: 999.9, receipt: { ...receipt, source_url: 'https://example.com/another-original' } }),
  earlier('2030-08-01', '2030-08-31', { price_index: 999.9, receipt: { ...receipt, body_sha256: 'b'.repeat(64) } }),
  earlier('2030-09-01', '2030-09-30', { price_index: 170.5 }),
  earlier('2030-10-01', '2030-10-31', { price_index: null, price_yoy_percent: null }),
  row,
  { ...row, ...us, value_index: 243.9, quantity_index: 109.1, price_index: 223.5 },
  earlier('2030-10-01', '2030-10-31', cn), // no November CN release in this fixture
  { ...row, ...eu, direction: 'export', observation_status: 'reported', value_index: 186.2, quantity_index: 114, price_index: 163.3 },
  { ...row, direction: 'export', observation_status: 'reported', value_index: 189.9, quantity_index: 102.7, price_index: 185 },
]
const amount: WorldTradeObservation = {
  reporter_area_id: 'JP', partner_code: 'WORLD', partner_label: 'WORLD', partner_kind: 'aggregate', direction: 'import',
  period_start: row.period_start, period_end: row.period_end, published_on: row.published_on, edition_status: 'provisional', value_basis: 'CIF',
  commodity_id: 'total', commodity_label: 'Grand Total', value_million_jpy: 9_999_999, quantity: null, quantity_unit: null,
  value_yoy_percent: 27.5, quantity_yoy_percent: null, definition: 'test nominal JPY millions', receipt,
}
const trade: WorldTradeObservation[] = [
  amount, { ...amount, commodity_id: 'lng', commodity_label: 'LNG', value_million_jpy: 6_969,
    quantity: 65, quantity_unit: 'TMT', value_yoy_percent: null, quantity_yoy_percent: null },
  { ...amount, direction: 'export', edition_status: 'detailed', value_basis: 'FOB' },
  { ...amount, partner_code: 'KR', partner_kind: 'country', partner_label: 'R KOREA', direction: 'export', edition_status: 'detailed', value_basis: 'FOB' },
]
const render = (node: Parameters<typeof renderToStaticMarkup>[0]) => renderToStaticMarkup(createElement(MemoryRouter, null, createElement(TooltipProvider, null, node)))

describe('official Japan trade indices', () => {
  it('uses only the selected exact partner, direction and latest common month on one edition', () => {
    const scope = tradeIndexScope(indices, 'WORLD', 'import')!
    expect(scope.latest).toBe(row)
    expect(scope.points.map(item => item.period_start)).toEqual(['2030-09-01', '2030-10-01', '2030-11-01'])
    expect(scope.end - scope.start).toBe(11)
    const usa = tradeIndexScope(indices, 'US', 'import')!
    expect([scope.low, scope.high]).toEqual([usa.low, usa.high])
    expect(scope.low).toBeLessThanOrEqual(100)
    expect(scope.high).toBeLessThan(999) // another received edition is excluded from the scale as well
    expect(tradeIndexScope(indices, 'CN', 'import')).toBeNull() // never call October the latest November comparison
    expect(tradeIndexScope(indices, 'EU', 'import')).toBeNull() // export is not a substitute
    expect(tradeIndexScope(indices, 'KR', 'import')).toBeNull()
    expect(tradeIndexScope(indices, 'ASEAN', 'import')).toBeNull()
    expect(tradeIndexScope(indices, 'WORLD', 'export')?.latest.observation_status).toBe('reported')
  })
  it('distinguishes level, year-on-year and provisional data; does not connect a missing value across months', () => {
    const html = render(createElement(WorldTradeIndexPanel, { scope: tradeIndexScope(indices, 'WORLD', 'import')! }))
    expect(html).toContain('2020年=100')
    expect(html).toContain('2030年11月 · 速報値')
    for (const [integer, decimal] of [['212', '5'], ['102', '6'], ['207', '1']]) expect(html).toContain(`${integer}.<span class="numeric-fraction">${decimal}</span>`)
    for (const [integer, decimal] of [['27', '5'], ['4', '2'], ['22', '3']]) expect(html).toContain(`+${integer}.<span class="numeric-fraction">${decimal}</span>%`)
    expect(html).toContain('白抜きは速報値')
    expect(html.match(/data-index-status="provisional"/g)).toHaveLength(3)
    const pricePath = html.match(/data-index-series="price_index" d="([^"]*)"/)?.[1]
    expect(pricePath?.match(/M/g)).toHaveLength(2)
    expect(pricePath).not.toContain('L')
    expect(html).toContain('2030-12-25')
    expect(html).toContain('https://example.com/test-only')
    expect(html).not.toContain('999.9')
    const reported = render(createElement(WorldTradeIndexPanel, { scope: tradeIndexScope(indices, 'WORLD', 'export')! }))
    expect(reported).toContain('2030年11月 · 原表記載')
    expect(reported).not.toContain('2030年11月 · 確定値')
  })
  it('keeps nominal amounts and index levels separate in the existing trade controls', () => {
    const html = render(createElement(WorldTradeRows, { scope: tradeScope(trade, 'JP', 'WORLD', 'import')!, direction: 'import', indexScope: tradeIndexScope(indices, 'WORLD', 'import') }))
    expect(html.indexOf('輸入額合計')).toBeLessThan(html.indexOf('日本税関の貿易指数'))
    expect(html.indexOf('日本税関の貿易指数')).toBeLessThan(html.indexOf('品目別の金額・数量と前年比'))
    expect(html).toContain('9,999,999')
    expect(html).toContain('6,969')
    const korea = render(createElement(WorldTradeCard, { trade, indices, areaId: 'KR' }))
    expect(korea).toContain('日本と韓国の貿易')
    expect(korea).not.toContain('日本税関の貿易指数')
    expect(render(createElement(WorldTradeCard, { trade, indices, areaId: 'EA' }))).toBe('')
    const old = render(createElement(WorldTradeCard, { trade, areaId: 'JP' }))
    expect(old).not.toContain('日本税関の貿易指数')
    expect(old).toContain('輸出額合計')
  })
})

it('presents the selected economy’s domestic demand and funding before detailed trade without cross-country substitution', () => {
  const point = { observed_at: '2030-11-01', received_at: receipt.received_at, value: 105.5 }
  const market: MarketObservation = {
    as_of: '2030-12-25', economic_sha256: 'b'.repeat(64), household_consumption: null,
    housing_starts: null, existing_housing_volume: null, residential_price: null, new_long_term_loan_rate: null,
    us_real_consumption: { unit: 'real_billions_2017_usd_saar', collection_checked_at: receipt.received_at,
      collection_sha256: 'c'.repeat(64), latest: { ...point, value: 102 },
      previous_year: { ...point, observed_at: '2029-11-01', value: 100 }, year_on_year_pct: 2 },
    series: [
      { series_id: 'jp.real_consumption', unit: 'index', points: [point] },
      { series_id: 'jp.policy_rate', unit: 'percent', points: [] },
      { series_id: 'jp.10y', unit: 'percent', points: [] },
      { series_id: 'jp.consumer_confidence', unit: 'pt', points: [] },
      { series_id: 'jp.real_wage_index', unit: 'index', points: [] },
      { series_id: 'jp.unemployment', unit: 'percent', points: [] },
      { series_id: 'us.fed_funds.lower', unit: 'percent', points: [] },
      { series_id: 'us.fed_funds.upper', unit: 'percent', points: [] },
      { series_id: 'us.10y', unit: 'percent', points: [] },
      { series_id: 'credit.us_hy_oas', unit: 'percent', points: [] },
      { series_id: 'credit.us_ccc_oas', unit: 'percent', points: [] },
      { series_id: 'usd_jpy', unit: 'jpy-per-usd', points: [] },
    ],
  }
  const example: WorldView = {
    schema_version: 1, generation: 'a'.repeat(64), as_of: '2030-12-25', known_at: receipt.received_at,
    published_at: '2030-12-25T01:00:00Z', common_quarter: '2030-07-01', capital_common_quarter: null,
    areas: [
      { area_id: 'JP', name: '日本', kind: 'country' }, { area_id: 'US', name: '米国', kind: 'country' },
      { area_id: 'CN', name: '中国', kind: 'country' }, { area_id: 'KR', name: '韓国', kind: 'country' },
      { area_id: 'EA', name: 'ユーロ圏', kind: 'aggregate' },
    ],
    macro: [], capital: [], policies: [], market_observation: market,
    trade: [...trade,
      { ...amount, ...us, direction: 'export', edition_status: 'detailed', value_basis: 'FOB' },
      { ...amount, ...cn, direction: 'export', edition_status: 'detailed', value_basis: 'FOB' },
    ],
    trade_indices: indices,
  }
  const ignore = () => {}
  const page = (area: string, view = example) => render(createElement(WorldContent, {
    view, area, metric: 'real_gdp_qoq', selectArea: ignore, selectMetric: ignore,
  }))
  for (const [area, overview, domestic, demand, tradeTitle, other] of [
    ['JP', '日本の経済', '国内景気の観測', '実質消費活動指数', '日本の貿易', '米国景気・資金調達の観測'],
    ['US', '米国の経済', '米国景気・資金調達の観測', '実質個人消費', '日本と米国の貿易', '国内景気の観測'],
  ] as const) {
    const html = page(area)
    const order = ['世界の景気', overview, domestic, demand, tradeTitle, '資本移動', '政策・産業', '戦略を見る']
    expect(order.every(label => html.includes(label))).toBe(true)
    expect(order.map(label => html.indexOf(label))).toEqual(order.map(label => html.indexOf(label)).sort((a, b) => a - b))
    expect(html).not.toContain(other)
    expect(html).toMatch(/href="\/strategy"[^>]*>[\s\S]*?戦略を見る/)
  }
  for (const [area, tradeTitle] of [['CN', '日本と中国の貿易'], ['KR', '日本と韓国の貿易']] as const) {
    const html = page(area)
    expect(html).toContain(tradeTitle)
    expect(html).not.toContain('国内景気の観測')
    expect(html).not.toContain('米国景気・資金調達の観測')
    expect(html.indexOf(tradeTitle)).toBeLessThan(html.indexOf('資本移動'))
  }
  expect(page('EA')).not.toContain('国内景気の観測')
  expect(page('EA')).not.toContain('米国景気・資金調達の観測')
  expect(page('EA')).not.toContain('日本の貿易')
  const absent = page('JP', { ...example, market_observation: null })
  expect(absent).toContain('日本の貿易')
  expect(absent).not.toContain('国内景気の観測')
})
