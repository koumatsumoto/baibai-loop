import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { MemoryRouter } from 'react-router'
import { describe, expect, it } from 'vitest'

import type { WorldTradeObservation } from '../src/api/types'
import { WorldTradeCard, WorldTradeRows } from '../src/components/WorldTradeCard'
import { TooltipProvider } from '../src/components/ui/tooltip'
import { tradeScope } from '../src/lib/world-trade-presentation'

// Actual-value regression witnesses, with synthetic dates and original receipts only for this test.
const base: WorldTradeObservation = {
  reporter_area_id: 'JP', partner_code: 'WORLD', partner_label: 'WORLD', partner_kind: 'aggregate',
  direction: 'export', commodity_id: 'total', commodity_label: 'Grand Total',
  period_start: '2030-11-01', period_end: '2030-11-30', published_on: '2030-12-25', edition_status: 'detailed',
  value_basis: 'FOB', value_million_jpy: 10_823_562, quantity: null, quantity_unit: null,
  value_yoy_percent: 11.5, quantity_yoy_percent: null, definition: '合成照合用の原単位と値',
  receipt: { source_id: 'test', request_key: '2030-11-30', source_url: 'https://example.com/test-only', body_sha256: 'a'.repeat(64), received_at: '2030-12-25T00:00:00Z' },
}
const us = { partner_code: 'US', partner_label: 'USA', partner_kind: 'country' } as const
const cn = { partner_code: 'CN', partner_label: 'CHINA', partner_kind: 'country' } as const
const inbound = { direction: 'import', value_basis: 'CIF', edition_status: 'provisional' } as const
const rows: WorldTradeObservation[] = [
  base,
  { ...base, ...us, value_million_jpy: 1_935_826, value_yoy_percent: 6.6 },
  { ...base, ...us, commodity_id: 'passenger_cars', commodity_label: '(CAR)', value_million_jpy: 514_635,
    value_yoy_percent: 4.8, quantity: 118_742, quantity_unit: 'NO', quantity_yoy_percent: -2.1 },
  { ...base, ...cn, commodity_id: 'semiconductor_machinery', commodity_label: 'SEMICON MACHINERY ETC',
    value_million_jpy: 202_867, value_yoy_percent: 45, quantity: 9_032, quantity_unit: 'MT', quantity_yoy_percent: 82.1 },
  { ...base, ...cn, commodity_id: 'iron_and_steel_products', commodity_label: 'IRON AND STEEL PRODUCTS',
    value_million_jpy: 33_194, value_yoy_percent: -12.1, quantity: 149, quantity_unit: 'TMT', quantity_yoy_percent: -19.8 },
  { ...base, partner_code: 'EU', partner_label: 'EU', commodity_id: 'medical_products', commodity_label: 'MEDICAL PRODUCTS',
    value_million_jpy: 999, value_yoy_percent: 101.2 },
  { ...base, partner_code: 'KR', partner_label: 'R KOREA', partner_kind: 'country', period_start: '2030-10-01', period_end: '2030-10-31',
    value_million_jpy: 999_999, value_yoy_percent: 1000 },
  { ...base, ...cn, ...inbound, value_million_jpy: 2_706_010, value_yoy_percent: 12.7 },
  { ...base, ...cn, ...inbound, commodity_id: 'iron_and_steel_products', commodity_label: 'IRON AND STEEL PRODUCTS',
    value_million_jpy: 24_796, value_yoy_percent: -1.8, quantity: 117_642, quantity_unit: 'MT', quantity_yoy_percent: -16.4 },
  { ...base, ...cn, ...inbound, commodity_id: 'crude_petroleum', commodity_label: 'PETROLEUM', value_million_jpy: null,
    value_yoy_percent: null, quantity: null, quantity_unit: 'TKL', quantity_yoy_percent: null },
  { ...base, ...cn, ...inbound, commodity_id: 'lng', commodity_label: 'LNG', value_million_jpy: 6_969,
    value_yoy_percent: null, quantity: 65, quantity_unit: 'TMT', quantity_yoy_percent: null },
  { ...base, ...cn, ...inbound, commodity_id: 'lpg', commodity_label: 'LPG', value_million_jpy: 9,
    value_yoy_percent: -28.4, quantity: 0, quantity_unit: 'TMT', quantity_yoy_percent: -50 },
  { ...base, ...us, ...inbound, commodity_id: 'crude_petroleum', commodity_label: 'PETROLEUM', value_million_jpy: 444,
    value_yoy_percent: 300.9, quantity: 22, quantity_unit: 'TKL', quantity_yoy_percent: 160.1 },
]
const render = (node: Parameters<typeof renderToStaticMarkup>[0]) => renderToStaticMarkup(createElement(MemoryRouter, null, createElement(TooltipProvider, null, node)))
const card = (areaId: string, trade?: WorldTradeObservation[]) => render(createElement(WorldTradeCard, { areaId, trade }))

describe('Japan principal-commodity trade observation', () => {
  it('selects actual country/scope and direction from a single month, retaining a common visual scale', () => {
    const japan = tradeScope(rows, 'JP', 'EU', 'export')!
    expect(japan.partner).toBe('EU')
    expect(japan.selected.map(row => row.partner_code)).toEqual(['EU'])
    const america = tradeScope(rows, 'US', 'CN', 'export')!
    expect(america.partner).toBe('US')
    expect(america.selected.map(row => row.commodity_id)).toEqual(['total', 'passenger_cars'])
    expect(america.extent).toBe(110)
    expect(tradeScope(rows, 'CN', 'WORLD', 'export')?.extent).toBe(america.extent)
    expect(tradeScope(rows, 'CN', 'WORLD', 'import')?.extent).toBe(310)
    expect(tradeScope(rows, 'EA', 'EU', 'export')).toBeNull()
    expect(tradeScope(rows, 'KR', 'WORLD', 'export')).toBeNull() // October only, never substituted into November
    expect(tradeScope(rows, 'IN', 'WORLD', 'export')).toBeNull()
    expect(card('EA', rows)).toBe('')
    expect(card('JP')).toBe('')
  })
  it('shows Japan source scope, actual amount and independently signed quantity changes, not a country forecast', () => {
    const japan = card('JP', rows)
    expect(japan).toContain('日本の貿易')
    expect(japan).toContain('aria-label="日本の貿易の取引先"')
    expect(japan).toContain('EU（集計）')
    expect(japan).not.toContain('value="KR"')
    expect(japan).toContain('10,823,562')
    expect(japan).not.toContain('514,635')
    const america = card('US', rows)
    expect(america).toContain('日本と米国の貿易')
    expect(america).toContain('2030年11月 · 詳細値（FOB）')
    expect(america).toContain('日本から輸出')
    expect(america).not.toContain('aria-label="日本の貿易の取引先"')
    expect(america).toContain('514,635')
    expect(america).toContain('118,742')
    expect(america).toContain(' 台')
    expect(america).toContain('+4.<span class="numeric-fraction">8</span>%')
    expect(america).toContain('-2.<span class="numeric-fraction">1</span>%')
    expect(america).toContain('2030-12-25')
    expect(america).toContain('https://example.com/test-only')
    expect(america).not.toContain('202,867')
    expect(america).not.toContain('999,999')
    const china = card('CN', rows)
    expect(china).toContain('鉄鋼製品')
    expect(china).toContain('33,194')
    expect(china).toContain('149')
    expect(china).toContain('千t')
    expect(china).toContain('-19.<span class="numeric-fraction">8</span>%')
  })
  it('keeps a missing input, a rounded source zero, and an unavailable comparison distinct', () => {
    const scope = tradeScope(rows, 'CN', 'WORLD', 'import')!
    const html = render(createElement(WorldTradeRows, { scope, direction: 'import' }))
    expect(html).toContain('輸入額合計')
    expect(html).toContain('該当数値なし')
    expect(html).toContain('比較率なし')
    expect(html).toContain('6,969')
    expect(html).toContain('65')
    expect(html).toContain('千t')
    expect(html).toContain('原表0・単位未満含む')
    expect(html).toContain('-50.<span class="numeric-fraction">0</span>%')
    expect(html).not.toContain('>0.<span class="numeric-fraction">0</span>%')
    expect(html).toContain('速報値 · CIF')
    expect(html).toContain('鉄鋼製品')
    expect(html).toContain('24,796')
    expect(html).toContain('117,642')
    expect(html).toContain(' t')
    expect(html).toContain('-16.<span class="numeric-fraction">4</span>%')
    const emptyScope = tradeScope(rows, 'JP', 'EU', 'import')!
    expect(render(createElement(WorldTradeRows, { scope: emptyScope, direction: 'import' }))).toContain('この期間・方向の品目別貿易資料は未収録です。')
  })
})
