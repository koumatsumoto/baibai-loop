import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { MemoryRouter } from 'react-router'
import { describe, expect, it } from 'vitest'

import { parseOpportunityView } from '../src/api/opportunities'
import type { OpportunityItem } from '../src/api/types'
import { OpportunityDetail } from '../src/components/OpportunityDetail'
import { TooltipProvider } from '../src/components/ui/tooltip'
import { OpportunityList } from '../src/pages/OpportunityPage'

const assessed = {
  assessment_id: 'assessment-1', market: 'JP', ticker: 'TEST', share_class: 'ordinary',
  currency: 'JPY', as_of: '2026-12-10', quote_date: '2026-12-09', horizon_end: '2027-06-30',
  quote_price: '1030', comparison_quote_price: '1000', conclusion: 'supported',
  current_value_per_share: '1100', value_discount: '0.090909090909', value_upside: '0.1',
  rationale: '現金創出を確認した。', countercase: '受注が減る場合。', revisit_when: '次の開示。',
  scenarios: [
    { label: '分配の対象外', terminal_value: '1100', distributions: '0', profit_per_share: '70', return_fraction: '0.067961165049' },
    { label: '分配を受け取る場合', terminal_value: '1100', distributions: '30', profit_per_share: '100', return_fraction: '0.097087378641' },
  ],
  evidence: [],
} satisfies OpportunityItem

function decode(item: unknown) {
  return parseOpportunityView({
    schema_version: 1, status: 'ready', market: 'JP',
    generation: 'a'.repeat(64), published_at: '2026-12-10T01:00:00Z', items: [item],
  }, 'jp').items[0]
}

function render(entry: unknown) {
  const item = decode(entry)
  return {
    detail: renderToStaticMarkup(createElement(TooltipProvider, null,
      createElement(OpportunityDetail, { item, shareClass: '普通株' }))),
    list: renderToStaticMarkup(createElement(TooltipProvider, null,
      createElement(MemoryRouter, { initialEntries: ['/opportunities/jp'] },
        createElement(OpportunityList, { items: [item], selected: null })))),
  }
}

describe('dividend-excluded price comparison', () => {
  it('retains the observed price but shows only the evaluation date when the comparison price differs', () => {
    const { detail, list } = render(assessed)
    expect(detail).toContain('基準価格（1株）</dt><dd>1,030 JPY')
    expect(detail).toContain('評価日 <time dateTime="2026-12-10">2026-12-10</time>')
    expect(detail).not.toContain('2026-12-09')
    expect(detail).toContain('比較価格（試算） 1,000 JPY')
    expect(list).toContain('基準価格 1,030 JPY')
    expect(list).toContain('評価日 <time dateTime="2026-12-10">2026-12-10</time>')
    expect(list).not.toContain('2026-12-09')
    expect(list).not.toContain('比較価格（試算）')
    expect(detail).toContain('推定1株価値（配当抜き）</dt><dd>1,100 JPY</dd>')
    expect(detail).toContain('割安度（価値比）<span class="sr-only">（配当抜き）</span></dt><dd>9.1%</dd>')
    expect(list.replace(/<[^>]*>/g, '')).toContain('割安度（配当抜き）9.1%')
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

    expect(detail).toContain('割安度（価値比）<span class="sr-only">（配当抜き）</span></dt><dd>-1,962.2%</dd>')
    expect(detail).toContain('推定価値との差（比較価格比）</dt><dd>-95.2%</dd>')
    expect(detail).toContain('推定1株価値（配当抜き）</dt><dd>82 JPY</dd>')
    expect(list.replace(/<[^>]*>/g, '')).toContain('割安度（配当抜き）-1,962.2%')
    expect(list).not.toContain('-95.2%')
  })

  it('does not repeat the price when only zero padding differs', () => {
    const { detail, list } = render({
      ...assessed, quote_price: '1030.00', comparison_quote_price: '01030',
      value_discount: '0.063636363636', value_upside: '0.067961165049',
    })
    for (const html of [detail, list]) {
      expect(html.match(/1,030\.00 JPY/g)).toHaveLength(1)
      expect(html).not.toContain('比較価格（試算）')
      expect(html).not.toContain('比較未確認')
    }
    expect(detail).toContain('割安度（価値比）<span class="sr-only">（配当抜き）</span></dt><dd>6.4%</dd>')
  })

  it.each([null, undefined])('does not present old figures with a new comparison label (%s)', comparison_quote_price => {
    const { detail, list } = render({ ...assessed, comparison_quote_price })
    for (const html of [detail, list]) {
      expect(html.match(/比較未確認/g)).toHaveLength(1)
      expect(html).toContain('1,030 JPY')
      expect(html).toContain('評価日 <time dateTime="2026-12-10">2026-12-10</time>')
      expect(html).not.toContain('2026-12-09')
      expect(html).not.toMatch(/割安度（価値比）|配当抜き|推定1株価値|9\.1%|比較価格（試算）/)
    }
    expect(detail).toContain('70 JPY（6.8%）')
    expect(detail).toContain('100 JPY（9.7%）')
  })

  it('does not round distinct comparison and observed prices into the same amount', () => {
    const { detail } = render({ ...assessed, comparison_quote_price: '1030.000000000000001' })
    expect(detail).toContain('比較価格（試算） 1,030.000000000000001 JPY')
  })

  it.each(['', '0', '0.00', '-1', '1e3', Infinity, 1000])('rejects an invalid comparison price: %s', comparison_quote_price => {
    expect(() => decode({ ...assessed, comparison_quote_price })).toThrow('Invalid opportunity view')
  })
})
