import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { describe, expect, it } from 'vitest'

import { parseOpportunityView } from '../src/api/opportunities'
import { OpportunityDetail } from '../src/components/OpportunityDetail'

// Synthetic L3 judgments, deliberately not in display order. A high-confidence
// headwind and a low-confidence tailwind must not become one combined score.
const judgments = [
  { model_id: 'market_context', strength: -2, confidence: 'high', summary: '金利上昇で現在価値が下がる。' },
  { model_id: 'company_growth', strength: 0, confidence: 'medium', summary: '増収と利益率低下が相殺する。' },
  { model_id: 'company_financials', strength: 2, confidence: 'low', summary: '維持投資後の現金は増えたが、継続性は不明。' },
]
function renderReport(model_assessments?: typeof judgments) {
  const data = parseOpportunityView({
    schema_version: 1, status: 'ready', market: 'JP',
    generation: 'f'.repeat(64), published_at: '2026-12-10T01:00:00Z',
    items: [{
      assessment_id: 'c'.repeat(64), market: 'JP', ticker: 'TEST', share_class: 'common', currency: 'JPY',
      as_of: '2026-12-10', quote_date: '2026-12-09', horizon_end: '2027-12-10',
      quote_price: '80', current_value_per_share: '100', value_discount: '0.20', value_upside: '0.25',
      conclusion: 'supported', rationale: '比較価格は評価額を下回る。', countercase: '受注が減る場合。', revisit_when: '次の決算。',
      scenarios: [], evidence: [{ label: '表示テスト用の決算資料', public_url: null }],
      ...(model_assessments ? { model_assessments } : {}),
    }],
  }, 'jp')
  return renderToStaticMarkup(createElement(OpportunityDetail, { item: data.items[0] }))
}
function modelRows(html: string) {
  return new Map(Array.from(html.matchAll(/<li\b[^>]*data-model-id="([^"]+)"[^>]*>([\s\S]*?)<\/li>/g), m => [m[1], m[2]]))
}

describe('model chart in a published opportunity', () => {
  it('places a labeled figure between the valuation and the conditions that challenge it', () => {
    const html = renderReport(judgments)
    expect(html).toMatch(/割安の根拠あり[\s\S]*20%[\s\S]*25%[\s\S]*<figure\b[\s\S]*<\/figure>[\s\S]*受注が減る場合。[\s\S]*次の決算。/)
    const label = html.match(/<figure\b[^>]*aria-labelledby="([^"]+)"/)?.[1]
    expect(label).toBeTruthy()
    expect(html).toContain(`id="${label}"`)
    expect(html).toContain('<figcaption>')
  })

  it('associates authored direction, confidence and reason with the correct model, without a hover', () => {
    const rows = modelRows(renderReport(judgments))
    for (const [id, direction, confidence, summary] of [
      ['company_financials', '+2 強い追い風', '低', judgments[2].summary],
      ['company_growth', '0 中立', '中', judgments[1].summary],
      ['market_context', '−2 強い逆風', '高', judgments[0].summary],
    ]) {
      const row = rows.get(id)!
      for (const visible of [direction, `信頼度：${confidence}`, summary]) expect(row).toContain(`>${visible}<`)
      expect(row).toMatch(/<svg\b[^>]*aria-hidden="true"/)
    }
    expect(rows.get('technical_analysis')).toContain('未評価')
    expect(rows.get('technical_analysis')).not.toMatch(/<svg|中立|信頼度：/)
  })

  it('draws equal opposing bars from one midpoint, and no directional fill for neutral', () => {
    const rows = modelRows(renderReport(judgments))
    function bar(id: string) {
      const svg = rows.get(id)!.match(/<svg\b[^>]*>[\s\S]*?<\/svg>/)![0]
      expect(svg).toMatch(/viewBox="0 0 100 12"/)
      const axis = svg.match(/<line\b[^>]*>/)![0]
      expect(axis).toContain('x1="50"')
      expect(axis).toContain('x2="50"')
      return svg.match(/<rect\b[^>]*>/g)!.slice(1) // Exclude the common scale background.
    }
    const positive = bar('company_financials')
    const negative = bar('market_context')
    expect(positive).toHaveLength(1)
    expect(negative).toHaveLength(1)
    expect(positive[0]).toContain('x="50"')
    expect(negative[0]).toContain('x="0"')
    for (const rect of [...positive, ...negative]) expect(rect).toContain('width="50"')
    expect(bar('company_growth')).toHaveLength(0)
  })

  it('keeps all seven real perspectives visible without inventing scores for unassessed reports', () => {
    const rows = modelRows(renderReport())
    expect([...rows.keys()].sort()).toEqual([
      'company_financials', 'company_growth', 'external_assessment', 'industry_trends',
      'market_context', 'social_trends', 'technical_analysis',
    ])
    for (const row of rows.values()) {
      expect(row).toContain('未評価')
      expect(row).not.toMatch(/<svg|中立|信頼度：/)
    }
  })
})
