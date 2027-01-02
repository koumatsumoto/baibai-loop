import { Children, createElement, isValidElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { Link, MemoryRouter } from 'react-router'
import { describe, expect, it } from 'vitest'

import { ApiError, UnpublishedViewError } from '../src/api/client'
import { fundReadFailure, parseFundView } from '../src/api/funds'
import type { FundItem, FundView, StrategyView, WorldView } from '../src/api/types'
import { TooltipProvider } from '../src/components/ui/tooltip'
import { FundResearch } from '../src/pages/FundPage'
import { StrategyLab, StrategyMap } from '../src/pages/StrategyPage'
import { WorldContent } from '../src/pages/WorldPage'
import { etfCountry, etfResearchHref, readWorldReturn, strategyAreaHref } from '../src/lib/nav'

const asOf = '2030-12-31'
const known = '2030-12-31T05:00:00Z'
const source = { id: 'fact', label: '合成の公開商品資料', public_url: 'https://www.jpx.co.jp/listing/synthetic.html',
  checked_on: asOf, observed_on: '2030-12-30', received_at: null, sha256: null }
const brokerSource = { ...source, id: 'broker', label: '試験用取扱資料', public_url: null, observed_on: null }
const item: FundItem = {
  assessment_id: 'b'.repeat(64), instrument_id: 'JP:201A', market: 'JP', ticker: '201A', name: '合成インドETF', mic: 'XTKS',
  exposure_country: 'IN', listing_currency: 'JPY', fund_currency: 'JPY', underlying_currency: 'INR',
  benchmark: { name: '合成インド株指数', currency: 'INR', return_basis: 'price', source_ids: ['fact'] },
  structure: 'futures', hedge: 'unhedged', product_source_ids: ['fact'],
  fee: { annual_fraction: '0.0044', basis: '合成の信託報酬（税込）', as_of: asOf, source_ids: ['fact'] },
  broker: { status: 'available', checked_on: asOf, detail: '試験用の取扱確認', source_ids: ['broker'] },
  quote: { price: '1000', currency: 'JPY', date: '2030-12-30', basis: 'unadjusted_close', daily_volume_units: 15297, source_ids: ['fact'] },
  nav: { price: '100100', currency: 'JPY', date: asOf, units: 100, basis: '合成の原表単位', source_ids: ['fact'] },
  lot_size: 10, index_valuation: { as_of: asOf, pe: '21.5', pb: '3.1', basis: '合成指数資料', source_ids: ['fact'] },
  as_of: asOf, known_at: known, horizon_end: '2031-12-31', conclusion: 'supported',
  rationale: '合成試験の候補理由。', countercase: '合成試験の反証。', revisit_when: '合成試験の確認条件。', risks: ['指数構成の偏り'],
  sources: [source, brokerSource],
  comparison: {
    units: 100, buy_fee: '0', entry_fx_jpy_per_currency: '1', cash_annual_fraction: '0.006', cash_period_return_fraction: '0.006',
    scenarios: [
      { label: '中心', terminal_price: '1100', distributions_per_unit: '10', sell_fee: '0', exit_fx_jpy_per_currency: '1',
        basis: '合成試算・費用仮定', return_jpy_fraction: '0.11', profit_jpy: '11000', cash_meets: true },
      { label: '弱気', terminal_price: '900', distributions_per_unit: '0', sell_fee: '0', exit_fx_jpy_per_currency: '1',
        basis: '合成試算・弱気仮定', return_jpy_fraction: '-0.1', profit_jpy: '-10000', cash_meets: false },
    ],
  },
}
const other: FundItem = {
  ...item, assessment_id: 'c'.repeat(64), instrument_id: 'US:EIDO', exposure_country: 'ID',
  name: '合成インドネシアETF', market: 'US', ticker: 'EIDO', mic: 'ARCX', listing_currency: 'USD',
  underlying_currency: 'IDR', fund_currency: 'USD', benchmark: { ...item.benchmark, name: '合成インドネシア株指数', currency: 'USD', return_basis: 'net_total_return' },
  structure: 'physical', hedge: 'unknown', fee: null,
  broker: { status: 'unverified', checked_on: asOf, detail: '取扱未確認', source_ids: [] },
  quote: { ...item.quote!, currency: 'USD', price: '25.5', basis: 'split_adjusted_close', daily_volume_units: null },
  nav: null, lot_size: null, index_valuation: null, comparison: null, conclusion: 'undetermined',
}
const view: FundView = { schema_version: 1, status: 'ready', generation: 'd'.repeat(64), artifact_generation: 'e'.repeat(64),
  published_at: '2030-12-31T06:00:00Z', items: [item, other] }
const render = (node: Parameters<typeof renderToStaticMarkup>[0]) => renderToStaticMarkup(createElement(MemoryRouter, null, createElement(TooltipProvider, null, node)))
const ignore = () => {}

describe('independent ETF research', () => {
  it('filters exposure country separately from listing market, leaves JP/US equity assessments alone', () => {
    const parsed = parseFundView(view)
    const page = (country: 'IN' | 'ID') => render(createElement(FundResearch, { view: parsed, country, selectCountry: ignore }))
    const india = page('IN')
    expect(india).toContain('合成インドETF')
    expect(india).toContain('日本上場 · JPY · インド')
    expect(india).toContain('楽天取扱あり')
    expect(india).toContain('合成の信託報酬')
    expect(india).not.toContain('合成インドネシアETF')
    expect(india).toContain('country=IN&amp;assessment=' + item.assessment_id)
    const indonesia = page('ID')
    expect(indonesia).toContain('米国上場 · USD · インドネシア')
    expect(indonesia).toContain('楽天取扱未確認')
    expect(indonesia).not.toContain('合成インドETF')
    expect(etfResearchHref('ID')).toBe('/opportunities/etf?country=ID')
    expect(strategyAreaHref('IN')).toBe('/strategy?area=IN')
    expect(strategyAreaHref('CN')).toBe('/strategy')
    expect(render(createElement(FundResearch, { view: { ...parsed, items: [other] }, country: 'IN', selectCountry: ignore }))).toContain('インドのETF評価は未収録')
  })
  it('shows an evidence-based ETF detail without inferring hedge, premium or company valuation', () => {
    const parsed = parseFundView(view)
    const detail = (assessment: string, country: 'IN' | 'ID') => render(createElement(FundResearch, { view: parsed, country, assessment, selectCountry: ignore }))
    const india = detail(item.assessment_id, 'IN')
    expect(india).toContain('原資産参照通貨')
    expect(india).toContain('INR')
    expect(india).toContain('JPY · ヘッジなし')
    expect(india).toContain('先物')
    expect(india).toContain('価格指数')
    expect(india).toContain('100 口当たり')
    expect(india).toContain('2030-12-30')
    expect(india).toContain('2030-12-31')
    expect(india).toContain('15,297')
    expect(india).toContain('連動指数の参考評価')
    expect(india).toContain('条件別の円建て損益')
    expect(india).toContain('+11.<span class="numeric-fraction">0</span>%')
    expect(india).toContain('-10.<span class="numeric-fraction">0</span>%')
    expect(india).toContain('円現金以上')
    expect(india).toContain('円現金未満')
    expect(india).toContain('https://www.jpx.co.jp/listing/synthetic.html')
    expect(india).not.toContain(view.artifact_generation)
    expect(india).not.toMatch(/企業概要|推定1株価値|7モデル|買付株数|発注指値/)
    const indonesia = detail(other.assessment_id, 'ID')
    expect(indonesia).toContain('分割調整済参考価格（発注価格ではない）')
    expect(indonesia).toContain('USD · 未確認')
    expect(indonesia).toContain('IDR')
    expect(indonesia).toContain('円現金との同条件比較は未評価')
    expect(indonesia).not.toContain('条件別の円建て損益')
    expect(detail(other.assessment_id, 'IN')).toContain('指定のETF評価は現在の対象一覧にありません')
    expect(detail('', 'IN')).toContain('指定のETF評価は現在の対象一覧にありません')
  })
  it('carries only the optional country research lens through World and Strategy without changing the fixed Lab', () => {
    const world: WorldView = {
      schema_version: 1, generation: 'a'.repeat(64), as_of: asOf, known_at: known, published_at: view.published_at,
      common_quarter: '2030-07-01', capital_common_quarter: null, macro: [], capital: [], policies: [], market_observation: null,
      areas: [
        { area_id: 'JP', name: '日本', kind: 'country' },
        { area_id: 'IN', name: 'インド', kind: 'country' },
        { area_id: 'ID', name: 'インドネシア', kind: 'country' },
        { area_id: 'US', name: '米国', kind: 'country' },
        { area_id: 'DE', name: 'ドイツ', kind: 'country' },
      ],
    }
    const strategy: StrategyView = {
      schema_version: 8, generation: 'a'.repeat(64), published_at: view.published_at,
      map_revision: '合成', objective: '合成の長期方針',
      map: (['market', 'discovery', 'valuation', 'entry', 'hold', 'exit'] as const).map(id => ({
        id, label: id, summary: '合成確認', status: 'implemented', details: [],
      })),
      source_receipt: null, input_seed_sha256: null, experiment: null, discovery_comparison: null, price_observation: null,
      reviews: { policy: null, discovery: null, price_observation: null }, market_observation: null,
    }
    const worldPage = (area: string) => render(createElement(WorldContent, {
      view: world, area, metric: 'real_gdp_qoq', selectArea: ignore, selectMetric: ignore,
    }))
    for (const [country, label] of [['IN', 'インド'], ['ID', 'インドネシア']] as const) {
      const html = worldPage(country)
      expect(html).toContain('href="/strategy?area=' + country + '"')
      expect(html).not.toContain('/opportunities/etf')
      const map = render(createElement(StrategyMap, { view: strategy, country }))
      expect(map).toContain('/opportunities/etf?country=' + country)
      expect(map).toContain(label + 'のETF調査')
      expect(map).toContain('/opportunities/jp')
      expect(map).toContain('/opportunities/us')
      expect(map).toContain('/world?area=' + country)
      expect(map).toContain(strategy.objective)
    }
    expect(worldPage('JP')).toContain('href="/strategy"')
    expect(worldPage('JP')).not.toContain('/strategy?area=JP')
    const generic = render(createElement(StrategyMap, { view: strategy }))
    expect(generic).toContain('href="/opportunities/etf"')
    expect(generic).not.toContain('/opportunities/etf?country=')
    expect(render(createElement(StrategyLab, { view: strategy }))).not.toContain('/opportunities/etf')
    for (const area of ['US', 'DE', 'IN', 'ID', 'JP'] as const) {
      // Inspect the existing Link's navigation props, not the browser or a new visible field.
      const content = WorldContent({ view: world, area, metric: 'real_gdp_yoy', selectArea: ignore, selectMetric: ignore })
      const forward = Children.toArray(content.props.children).find(child =>
        isValidElement<{ to: string, state: unknown }>(child) && child.type === Link)
      if (!isValidElement<{ to: string, state: unknown }>(forward)) throw Error('missing World strategy link')
      expect(forward.props.to).toBe(strategyAreaHref(area))
      const worldReturn = readWorldReturn(forward.props.state)
      expect(worldReturn).toEqual({ area, metric: 'real_gdp_yoy' })
      const country = etfCountry(area)
      const map = render(createElement(StrategyMap, { view: strategy, country, worldReturn }))
      const href = area === 'JP' ? '/world?metric=yoy' : '/world?area=' + area + '&amp;metric=yoy'
      expect(map).toContain('href="' + href + '"')
      expect(map).toContain('href="' + etfResearchHref(country) + '"')
      if (!country) expect(map).not.toContain('/opportunities/etf?country=')
    }
  })

  it('validates receipt identities and does not accept unsupported raw quotes, future or private sources', () => {
    for (const broken of [
      { ...item, underlying_currency: 'IDR' },
      { ...item, listing_currency: 'USD' },
      { ...item, benchmark: { ...item.benchmark, source_ids: ['missing'] } },
      { ...item, quote: { ...item.quote!, basis: 'split_adjusted_close' } },
      { ...item, quote: { ...item.quote!, date: '2030-12-29' } },
      { ...item, nav: { ...item.nav!, units: 0 } },
      { ...item, comparison: { ...item.comparison!, units: 7 } },
      { ...item, conclusion: 'supported', broker: { ...item.broker, checked_on: '2030-12-30' } },
      { ...item, sources: [{ ...source, public_url: 'https://example.com/private' }, brokerSource] },
      { ...item, sources: [{ ...source, received_at: '2031-01-01T00:00:00Z', sha256: 'a'.repeat(64) }, brokerSource] },
      { ...item, sources: [{ ...source, sha256: 'a'.repeat(64) }, brokerSource] },
    ]) expect(() => parseFundView({ ...view, items: [broken] })).toThrow('Invalid ETF research view')
    // A decision based on the previous venue day can be reviewed with a current broker check.
    const olderDecision = { ...item, as_of: '2030-12-30', fee: { ...item.fee!, as_of: '2030-12-30' },
      nav: { ...item.nav!, date: '2030-12-30' }, index_valuation: { ...item.index_valuation!, as_of: '2030-12-30' } }
    expect(parseFundView({ ...view, items: [olderDecision] }).items[0]?.broker.checked_on).toBe(asOf)
    expect(() => parseFundView({ ...view, artifact_generation: 'not-a-digest' })).toThrow()
    expect(() => parseFundView({ ...view, items: [item, item] })).toThrow('Duplicate ETF assessment')
    expect(() => parseFundView({ ...view, status: 'empty' })).toThrow()
    expect(parseFundView({ ...view, status: 'empty', items: [] }).items).toEqual([])
    expect(fundReadFailure(new UnpublishedViewError(404, 'missing'))).toBe('unpublished')
    expect(fundReadFailure(new ApiError(401, 'rejected'))).toBe('unauthorized')
    expect(fundReadFailure(new ApiError(404, 'not found'))).toBe('error')
  })
})
