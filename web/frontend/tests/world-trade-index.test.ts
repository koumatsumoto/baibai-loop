import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { MemoryRouter } from 'react-router'
import { describe, expect, it } from 'vitest'

import type { WorldTradeIndex, WorldTradeObservation } from '../src/api/types'
import { WorldTradeCard, WorldTradeRows } from '../src/components/WorldTradeCard'
import { WorldTradeIndexPanel } from '../src/components/WorldTradeIndexPanel'
import { TooltipProvider } from '../src/components/ui/tooltip'
import { tradeIndexScope, tradeScope } from '../src/lib/world-trade-presentation'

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
