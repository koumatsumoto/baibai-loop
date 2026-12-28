import { createElement } from 'react'
import { renderReportMarkup as renderToStaticMarkup } from './report-markup'
import { expect, it } from 'vitest'

import type { OpportunityItem } from '../src/api/types'
import { OpportunityDetail } from '../src/components/OpportunityDetail'

const item: OpportunityItem = {
  assessment_id: 'paragraph-fixture', market: 'JP', ticker: '1234', share_class: 'ordinary',
  currency: 'JPY', as_of: '2026-12-17', quote_date: '2026-12-17', quote_price: '930',
  horizon_end: '2027-06-30', conclusion: 'supported',
  report_context: { company_overview: '店舗向け機器を供給する。', finance_and_growth: '販売は増えたが入金はまだ。' },
  rationale: '既存顧客の更新が続く場合の試算。',
  countercase: '入金が遅れると手元資金が減る。\n板が薄い日は費用も膨らむ。\n\n一単元でも当日出来高の約3分の1を占める。',
  revisit_when: '次回決算で回収と入金を確認する。\r\n \r\n配当は権利・支払いを確認し、未決定分を事実として数えない。',
  evidence: [], scenarios: [],
  comparison_quote_price: '930', current_value_per_share: '1200', value_discount: '0.225', value_upside: '0.2903225806',
}

function riskProse(html: string, heading: string) {
  const headingEnd = html.indexOf(heading + '</h3>')
  expect(headingEnd).toBeGreaterThan(-1)
  const section = html.slice(headingEnd, html.indexOf('</section>', headingEnd))
  return [...section.matchAll(/<p\b[^>]*>([\s\S]*?)<\/p>/g)].map(([, text]) => text)
}

it('exposes already-authored risk paragraphs while keeping the review and fragment order', () => {
  const html = renderToStaticMarkup(createElement(OpportunityDetail, { item }))
  expect(riskProse(html, '最大の反証')).toEqual([
    '入金が遅れると手元資金が減る。\n板が薄い日は費用も膨らむ。',
    '一単元でも当日出来高の約3分の1を占める。',
  ])
  expect(riskProse(html, '見直す条件')).toEqual([
    '次回決算で回収と入金を確認する。',
    '配当は権利・支払いを確認し、未決定分を事実として数えない。',
  ])
  expect(html).toMatch(/企業概要[\s\S]*見直す条件[\s\S]*評価の根拠[\s\S]*href="#countercase">反証へ<\/a>[\s\S]*id="countercase" tabindex="-1">最大の反証/)
})

it('keeps an unbroken legacy risk statement as one escaped paragraph', () => {
  const html = renderToStaticMarkup(createElement(OpportunityDetail, { item: {
    ...item, report_context: undefined, countercase: '<b>条件</b>であって実績ではない。',
  } }))
  expect(html).toMatch(/企業と評価[\s\S]*見直す条件[\s\S]*最大の反証/)
  expect(riskProse(html, '最大の反証')).toEqual(['&lt;b&gt;条件&lt;/b&gt;であって実績ではない。'])
})
