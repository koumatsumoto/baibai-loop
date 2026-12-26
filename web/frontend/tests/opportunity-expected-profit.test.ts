import { createElement } from 'react'
import { describe, expect, it } from 'vitest'

import type { OpportunityItem } from '../src/api/types'
import { OpportunityDetail } from '../src/components/OpportunityDetail'
import { formatModeledProfit, formatPriceProfit } from '../src/lib/format'
import { renderReportMarkup as renderToStaticMarkup } from './report-markup'

describe('modeled per-share profit', () => {
  it.each([
    ['USD', '-29.99998285', '約-30 USD'],
    ['USD', '4.99998285', '約5 USD'],
    ['USD', '1.005', '約1.01 USD'],
    ['USD', '-1.005', '約-1.01 USD'],
    ['USD', '0.00999', '0.01 USD未満の利益'],
    ['USD', '-0.000001', '0.01 USD未満の損失'],
    ['USD', '-2.35', '-2.35 USD'],
    ['USD', '1.230000', '1.23 USD'],
    ['USD', '0', '0 USD'],
    ['USD', '-0.00000', '0 USD'],
    ['JPY', '999.5', '約1,000 JPY'],
    ['JPY', '-1.5', '約-2 JPY'],
    ['JPY', '0.5', '1 JPY未満の利益'],
    ['JPY', '-0.9', '1 JPY未満の損失'],
    ['JPY', '0', '0 JPY'],
  ] as const)('renders %s %s as %s', (currency, value, expected) => {
    expect(formatModeledProfit(value, currency)).toBe(expected)
  })

  it.each([
    ['JPY', '99.5', '101', '約-2 JPY'],
    ['JPY', '10000000000000000.01', '10000000000000000', '1 JPY未満の利益'],
    ['USD', '100.0000000001', '100.0000000002', '0.01 USD未満の損失'],
    ['USD', '101.005', '100', '約1.01 USD'],
    ['USD', '100.0000', '0100.0', '0 USD'],
  ] as const)('subtracts the exact price amounts before rounding %s %s − %s', (currency, terminal, quote, expected) => {
    expect(formatPriceProfit(terminal, quote, currency)).toBe(expected)
  })

  it('keeps the source quote and scenario breakdown exact while shortening modeled profit', () => {
    const item = {
      assessment_id: 'expectation-example', market: 'US', ticker: 'TEST', share_class: 'common',
      currency: 'USD', as_of: '2026-12-09', quote_date: '2026-12-08', quote_price: '100.000001', comparison_quote_price: '100.000001',
      horizon_end: '2027-12-09', conclusion: 'undetermined',
      rationale: '会社の資料で確認した前提。', countercase: '需要が弱い場合。', revisit_when: '次の決算。',
      evidence: [], current_value_per_share: '110.000002', value_upside: null,
      expected_profit_per_share: '4.999999', expected_return: '0.0499999895',
      probability_kind: 'subjective', probability_basis: '開示を基にした仮定。', probability_of_gain: '1',
      scenarios: [{
        label: '試算例', terminal_value: '105.000000', distributions: '0',
        profit_per_share: '4.999999', return_fraction: '0.0499999895', price_return_fraction: '0.0499999895', probability: '1',
      }],
    } satisfies OpportunityItem

    const report = renderToStaticMarkup(createElement(OpportunityDetail, { item }))
    expect(report).toContain('期待損益（1株）</dt><dd>約5 USD</dd>')
    expect(report).toContain('期待収益率（期間累計）</dt><dd>5.0%</dd>')
    expect(report).toContain('主観推定）</dt><dd>100.0%</dd>')
    expect(report).toContain('100.000001 USD')
    expect(report).toContain('推定1株価値（配当抜き）</dt><dd>約110 USD</dd>')
    expect(report).toContain('約5 USD（5.0%）')
    expect(report).not.toContain('4.999999 USD（5.0%）')
    expect(report).toContain('期間末価値 105.000000 USD')
    expect(item.expected_profit_per_share).toBe('4.999999')
  })
})
