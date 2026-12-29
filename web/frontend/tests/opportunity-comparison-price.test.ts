import { createElement } from 'react'
import { MemoryRouter } from 'react-router'
import { describe, expect, it } from 'vitest'

import { parseOpportunityView } from '../src/api/opportunities'
import type { OpportunityItem } from '../src/api/types'
import { OpportunityDetail } from '../src/components/OpportunityDetail'
import { TooltipProvider } from '../src/components/ui/tooltip'
import { OpportunityList } from '../src/pages/OpportunityPage'
import { renderReportMarkup as renderToStaticMarkup } from './report-markup'

const assessed = {
  assessment_id: 'assessment-1', market: 'JP', ticker: 'TEST', share_class: 'ordinary',
  currency: 'JPY', as_of: '2026-12-10', quote_date: '2026-12-09', horizon_end: '2027-06-30',
  quote_price: '1030', comparison_quote_price: '1000', conclusion: 'supported',
  current_value_per_share: '1100', value_discount: '0.090909090909', value_upside: '0.1',
  rationale: '現金創出を確認した。', countercase: '受注が減る場合。', revisit_when: '次の開示。',
  scenarios: [
    { label: '分配の対象外', terminal_value: '1100', distributions: '0', profit_per_share: '70', return_fraction: '0.067961165049', price_return_fraction: '0.067961165049' },
    { label: '分配を受け取る場合', terminal_value: '1100', distributions: '30', profit_per_share: '100', return_fraction: '0.097087378641', price_return_fraction: '0.067961165049' },
  ],
  evidence: [],
} satisfies OpportunityItem

function decode(item: unknown, market: 'jp' | 'us' = 'jp') {
  return parseOpportunityView({
    schema_version: 1, status: 'ready', market: market.toUpperCase(),
    generation: 'a'.repeat(64), published_at: '2026-12-10T01:00:00Z', items: [item],
  }, market).items[0]
}

function render(entry: unknown, market: 'jp' | 'us' = 'jp') {
  const item = decode(entry, market)
  return {
    detail: renderToStaticMarkup(createElement(TooltipProvider, null,
      createElement(OpportunityDetail, { item, shareClass: '普通株' }))),
    list: renderToStaticMarkup(createElement(TooltipProvider, null,
      createElement(MemoryRouter, { initialEntries: [`/opportunities/${market}`] },
        createElement(OpportunityList, { items: [item], selected: null })))),
  }
}

describe('dividend-excluded price comparison', () => {
  it('retains the observed price but shows only the evaluation date when the comparison price differs', () => {
    const { detail, list } = render(assessed)
    expect(detail).toContain('基準価格（1株）</dt><dd>1,030 JPY')
    expect(detail).toContain('評価日 <time dateTime="2026-12-10">2026-12-10</time>')
    expect(detail).not.toContain('2026-12-09')
    expect(detail).toContain('配当控除後価格 1,000 JPY')
    expect(list).toContain('基準価格 1,030 JPY')
    expect(list).toContain('評価日 <time dateTime="2026-12-10">2026-12-10</time>')
    expect(list).not.toContain('2026-12-09')
    expect(list).not.toContain('配当控除後価格')
    expect(detail).toContain('推定1株価値（配当抜き）</dt><dd>1,100 JPY</dd>')
    expect(detail).toContain('配当調整後の割安度（価値比）</dt><dd>9.1%</dd>')
    expect(list.replace(/<[^>]*>/g, '')).toContain('配当調整後の割安度9.1%')
    expect(detail).toContain('推定価値との差（比較価格比）</dt><dd>10.0%</dd>')
    expect(detail).toContain('70 JPY（6.8%）')
    expect(detail).toContain('100 JPY（9.7%）')
    expect(detail).toContain('期間末価値 1,100 JPY · 分配 30 JPY')
  })

  it('names the value denominator next to the distinct price-relative comparison', () => {
    const { detail, list } = render({
      ...assessed, quote_price: '1691', comparison_quote_price: '1691',
      current_value_per_share: '82', value_discount: '-19.62195121951219512195121951',
      value_upside: '-0.9515079834417504435245416913', scenarios: [],
    })

    expect(detail).toContain('割安度（価値比）</dt><dd>-1,962.2%</dd>')
    expect(detail).toContain('推定価値との差（比較価格比）</dt><dd>-95.2%</dd>')
    expect(detail).toContain('推定1株価値（配当抜き）</dt><dd>82 JPY</dd>')
    expect(list.replace(/<[^>]*>/g, '')).toContain('割安度-1,962.2%')
    expect(list).not.toContain('-95.2%')
  })

  it('names the dividend adjustment when it changes which side of value the quote is on', () => {
    // Published 7551: observed price > estimated ex-distribution value > adjusted price.
    const { list, detail } = render({
      ...assessed, ticker: '7551', conclusion: 'undetermined', quote_price: '663',
      comparison_quote_price: '651.58', current_value_per_share: '654.73',
      value_discount: '0.00481114352481175446367204802', value_upside: '0.004834402529236624819669112005', scenarios: [],
    })
    expect(list).toContain('</span>配当調整後の割安度</span>')
    expect(list.replace(/<[^>]*>/g, '')).toContain('配当調整後の割安度0.5%')
    expect(detail).toContain('配当調整後の割安度（価値比）</dt><dd>0.5%</dd>')
    expect(detail).toContain('割安の判断は保留')
    expect(detail).toContain('推定1株価値（配当抜き）')
  })

  it('does not repeat the price when only zero padding differs', () => {
    const { detail, list } = render({
      ...assessed, quote_price: '1030.00', comparison_quote_price: '01030',
      value_discount: '0.063636363636', value_upside: '0.067961165049',
    })
    for (const html of [detail, list]) {
      expect(html.match(/1,030\.00 JPY/g)).toHaveLength(1)
      expect(html).not.toMatch(/配当控除後価格|配当調整後の割安度/)
      expect(html).not.toContain('比較未確認')
    }
    expect(detail).toContain('割安度（価値比）</dt><dd>6.4%</dd>')
  })

  it.each([null, undefined])('does not present old figures with a new comparison label (%s)', comparison_quote_price => {
    const { detail, list } = render({ ...assessed, comparison_quote_price })
    for (const html of [detail, list]) {
      expect(html.match(/比較未確認/g)).toHaveLength(1)
      expect(html).toContain('1,030 JPY')
      expect(html).toContain('評価日 <time dateTime="2026-12-10">2026-12-10</time>')
      expect(html).not.toContain('2026-12-09')
      expect(html).not.toMatch(/割安度（価値比）|推定1株価値（配当抜き）|9\.1%|配当控除後価格|配当調整後の割安度/)
    }
    // The old estimate still belongs to the report, but not the new comparison.
    expect(detail).toContain('推定1株価値</dt><dd>1,100 JPY</dd>')
    expect(list).not.toContain('推定1株価値')
    expect(detail).toContain('70 JPY（6.8%）')
    expect(detail).toContain('100 JPY（9.7%）')
  })

  it('labels a rounded comparison separately even when its displayed amount is close to the observed price', () => {
    const distinct = { ...assessed, comparison_quote_price: '1029.999999999999999' }
    const { detail } = render(distinct)
    expect(detail).toContain('基準価格（1株）</dt><dd>1,030 JPY')
    expect(detail).toContain('配当控除後価格 約1,030 JPY')
    expect(decode(distinct).comparison_quote_price).toBe('1029.999999999999999')
  })

  it.each([
    ['1551', '1517.5812104342', '1683.0852442999', '0.098333720425755047047584', '1,551 JPY', '約1,518 JPY', '約1,683 JPY', '9.8%'],
    ['3070', '3053.05222112', '3089.02890151', '0.011646598829947377885256', '3,070 JPY', '約3,053 JPY', '約3,089 JPY', '1.2%'],
  ])('rounds only the modeled yen amounts for an observed price of %s',
    (quote_price, comparison_quote_price, current_value_per_share, value_discount, observed, compared, estimated, discount) => {
      const entry = { ...assessed, quote_price, comparison_quote_price, current_value_per_share, value_discount }
      const { detail, list } = render(entry)
      expect(detail).toContain(`基準価格（1株）</dt><dd>${observed}`)
      expect(detail).toContain(`配当控除後価格 ${compared}`)
      expect(detail).toContain(`推定1株価値（配当抜き）</dt><dd>${estimated}</dd>`)
      expect(list).toContain(`基準価格 ${observed}`)
      expect(list.replace(/<[^>]*>/g, '')).toContain(`配当調整後の割安度${discount}`)
      expect(decode(entry)).toMatchObject({ quote_price, comparison_quote_price, current_value_per_share, value_discount })
    })

  it('rounds a modeled dollar value to cents without changing the observed quote', () => {
    const entry = { ...assessed, market: 'US', currency: 'USD', ticker: 'TEST', share_class: 'common',
      quote_price: '17.94', comparison_quote_price: '17.94', current_value_per_share: '19.2886677535',
      value_discount: '0.069920212776503408602817', scenarios: [],
    }
    const { detail, list } = render(entry, 'us')
    expect(detail).toContain('基準価格（1株）</dt><dd>17.94 USD</dd>')
    expect(detail).not.toContain('配当控除後価格')
    expect(detail).toContain('推定1株価値（配当抜き）</dt><dd>約19.29 USD</dd>')
    expect(list.replace(/<[^>]*>/g, '')).toContain('割安度7.0%')
    expect(decode(entry, 'us').current_value_per_share).toBe('19.2886677535')
  })

  it.each([
    ['jp', 'JP', 'JPY', 'ordinary', '1 JPY未満'],
    ['us', 'US', 'USD', 'common', '0.01 USD未満'],
  ] as const)('describes sub-unit positive estimates without presenting zero or a profit (%s)', (route, market, currency, share_class, bound) => {
    const { detail } = render({ ...assessed, market, currency, share_class,
      comparison_quote_price: '0.001', current_value_per_share: '0.002', value_discount: '0.5', scenarios: [],
    }, route)
    expect(detail).toContain(`配当控除後価格 ${bound}`)
    expect(detail).toContain(`推定1株価値（配当抜き）</dt><dd>${bound}</dd>`)
    expect(detail).not.toContain('未満の利益')
  })

  it.each(['', '0', '0.00', '-1', '1e3', Infinity, 1000])('rejects an invalid comparison price: %s', comparison_quote_price => {
    expect(() => decode({ ...assessed, comparison_quote_price })).toThrow('Invalid opportunity view')
  })
})
