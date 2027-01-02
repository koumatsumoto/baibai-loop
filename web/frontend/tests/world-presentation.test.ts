import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { describe, expect, it } from 'vitest'

import type { WorldView } from '../src/api/types'
import { WorldCapitalCard, WorldMapCard, WorldPolicyCard } from '../src/components/WorldEconomyCards'
import { growthBand, growthObservation } from '../src/lib/world-presentation'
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
const rendered = (node: Parameters<typeof renderToStaticMarkup>[0]) => renderToStaticMarkup(createElement(TooltipProvider, null, node))

describe('world observation presentation', () => {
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
  it('keeps the selected-country overview first, then actual detailed evidence and common-period capital', () => {
    const html = rendered(createElement(WorldContent, { view, area: 'JP', metric: 'real_gdp_qoq', selectArea: ignore, selectMetric: ignore }))
    expect(html.indexOf('世界の景気')).toBeLessThan(html.indexOf('日本の経済'))
    expect(html.indexOf('日本の経済')).toBeLessThan(html.indexOf('資本移動'))
    expect(html.indexOf('資本移動')).toBeLessThan(html.indexOf('政策・産業'))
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
  it('plots same-receipt quarters without filling a gap or combining a different source vintage', () => {
    const earlier = observation('JP', 'real_gdp_qoq', 0, '2030-01-01', '2030-03-31')
    const same = rendered(createElement(WorldContent, { view: { ...view, macro: [...view.macro, earlier] }, area: 'JP', metric: 'real_gdp_qoq', selectArea: ignore, selectMetric: ignore }))
    expect(same).toContain('同一受領原本の実質GDP前期比の四半期推移')
    expect(same).toMatch(/aria-label="同一受領原本の実質GDP前期比の四半期推移"[\s\S]*?未観測[\s\S]*?2030 Q2/)
    const different = rendered(createElement(WorldContent, { view: { ...view, macro: [...view.macro, { ...earlier, receipt: { ...receipt, body_sha256: 'c'.repeat(64) } }] }, area: 'JP', metric: 'real_gdp_qoq', selectArea: ignore, selectMetric: ignore }))
    expect(different).not.toContain('同一受領原本の実質GDP前期比の四半期推移')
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
  it('does not present a missing event collection as the absence of policy', () => {
    const empty = rendered(createElement(WorldPolicyCard, { view: { ...view, policies: [] }, area: jp }))
    expect(empty).toContain('保存された公式政策の観測はまだありません。')
    expect(empty).not.toContain('制度の変更なし')
  })
})
