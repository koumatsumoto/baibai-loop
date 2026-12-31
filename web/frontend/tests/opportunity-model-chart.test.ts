import { Children, createElement, type ComponentProps } from 'react'
import { renderToStaticMarkup as renderRawMarkup } from 'react-dom/server'
import { describe, expect, it, vi } from 'vitest'

import { parseOpportunityView } from '../src/api/opportunities'
import { OpportunityDetail } from '../src/components/OpportunityDetail'
import { renderReportMarkup as renderToStaticMarkup } from './report-markup'

const hintText = vi.hoisted(() => vi.fn())
const COVERAGE_EXPLANATION = '収録数はレポートに記載された評価観点の数で、データの充足やモデルの生成状況を示すものではありません。'

vi.mock('../src/components/InfoHint', async original => {
  const real = await original<typeof import('../src/components/InfoHint')>()
  return {
    ...real,
    InfoHint: (props: ComponentProps<typeof real.InfoHint>) => {
      if (props.label === 'モデルの強さと信頼度') hintText(Children.toArray(props.children).join(''))
      return createElement(real.InfoHint, props)
    },
  }
})

// Synthetic L3 judgments, deliberately not in display order. A high-confidence
// headwind and a low-confidence tailwind must not become one combined score.
const judgments = [
  { model_id: 'market_context', strength: -2, confidence: 'high', summary: '金利上昇で現在価値が下がる。' },
  { model_id: 'company_growth', strength: 0, confidence: 'medium', summary: '増収と利益率低下が相殺する。' },
  { model_id: 'company_financials', strength: 2, confidence: 'low', summary: '維持投資後の現金は増えたが、継続性は不明。' },
]
function renderReport(model_assessments?: typeof judgments, render = renderToStaticMarkup) {
  const data = parseOpportunityView({
    schema_version: 1, status: 'ready', market: 'JP',
    generation: 'f'.repeat(64), published_at: '2026-12-10T01:00:00Z',
    items: [{
      assessment_id: 'c'.repeat(64), market: 'JP', ticker: 'TEST', share_class: 'common', currency: 'JPY',
      as_of: '2026-12-10', quote_date: '2026-12-09', horizon_end: '2027-12-10',
      quote_price: '80', comparison_quote_price: '80', current_value_per_share: '100', value_discount: '0.20', value_upside: '0.25',
      conclusion: 'supported', rationale: '比較価格は評価額を下回る。', countercase: '受注が減る場合。', revisit_when: '次の決算。',
      scenarios: [], evidence: [{ label: '表示テスト用の決算資料', public_url: null }],
      ...(model_assessments ? { model_assessments } : {}),
    }],
  }, 'jp')
  return render(createElement(OpportunityDetail, { item: data.items[0] }))
}
function modelRows(html: string) {
  return new Map(Array.from(html.matchAll(/<li\b[^>]*data-model-id="([^"]+)"[^>]*>([\s\S]*?)<\/li>/g), m => [m[1], m[2]]))
}

describe('model chart in a published opportunity', () => {
  it('puts the labeled model figure after valuation and before the detailed rationale and countercase', () => {
    const html = renderReport(judgments)
    expect(html).toMatch(/割安の根拠あり[\s\S]*20\.0%[\s\S]*25\.0%[\s\S]*<figure\b[\s\S]*収録 3\/7[\s\S]*<\/figure>[\s\S]*企業と評価[\s\S]*次の決算。[\s\S]*受注が減る場合。/)
    const label = html.match(/<figure\b[^>]*aria-labelledby="([^"]+)"/)?.[1]
    expect(label).toBeTruthy()
    expect(html).toContain(`<h3 class="type-heading" id="${label}">7モデルの評価</h3>`)
    expect(renderReport(judgments, renderRawMarkup)).toContain('<span class="type-meta type-numeric text-muted-foreground">収録 3/7</span>')
    expect(html).toMatch(/<ol\b[^>]*aria-label="モデル別の評価"[^>]*role="list"/)
    const factorNames = [...html.matchAll(/<h4 class="font-semibold">([^<]+)<\/h4>/g)].map(([, name]) => name)
    expect(factorNames).toEqual(['企業財務', '企業成長', 'テクニカル', '外部評価', '市場環境', '社会動向', '産業動向'])
    expect(html).toContain('<figcaption>')
  })

  it('keeps chart direction and confidence visible, with the same model reasons in a single keyboard and touch disclosure', () => {
    const html = renderReport(judgments)
    const rows = modelRows(html)
    const disclosure = html.match(/<details\b([^>]*)>([\s\S]*?)<\/details>/)
    expect(disclosure?.[1]).not.toMatch(/\bopen(?:=|\s|$)/)
    expect(disclosure?.[2]).toMatch(/^<summary class="[^"]*min-h-\[44px\][^"]*focus-visible:outline-ring[^"]*">モデル別の根拠<\/summary><dl/)
    const reasons = new Map(Array.from(disclosure![2].matchAll(/<div\b[^>]*data-model-reason="([^"]+)"[^>]*>([\s\S]*?)<\/div>/g), m => [m[1], m[2]]))
    expect([...reasons.keys()]).toEqual(['company_financials', 'company_growth', 'market_context'])
    expect(rows.size).toBe(7)
    for (const [id, direction, confidence, summary] of [
      ['company_financials', '+2 強い追い風', '低', judgments[2].summary],
      ['company_growth', '0 中立', '中', judgments[1].summary],
      ['market_context', '−2 強い逆風', '高', judgments[0].summary],
    ]) {
      const row = rows.get(id)!
      for (const visible of [direction, `信頼度：${confidence}`]) expect(row).toContain(`>${visible}<`)
      expect(row).not.toContain(summary)
      expect(reasons.get(id)).toContain(`<dd class="leading-relaxed text-muted-foreground">${summary}</dd>`)
      expect(html.split(summary)).toHaveLength(2)
      expect(row).toContain('<span class="type-meta text-muted-foreground">信頼度：')
      expect(row).toMatch(/<svg\b[^>]*aria-hidden="true"/)
    }
    expect(rows.get('technical_analysis')).toContain('>未収録<')
    expect(rows.get('technical_analysis')).not.toMatch(/<svg|中立|信頼度：/)
    expect(reasons.has('technical_analysis')).toBe(false)
    expect([...rows.values()].filter(row => row.includes('>未収録<'))).toHaveLength(4)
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

  it('keeps all seven perspectives in report order for a complete assessment', () => {
    const models = [
      'company_financials', 'company_growth', 'technical_analysis', 'external_assessment',
      'market_context', 'social_trends', 'industry_trends',
    ]
    hintText.mockClear()
    const html = renderReport(models.toReversed().map(model_id => ({ ...judgments[0], model_id })))
    expect([...modelRows(html).keys()]).toEqual(models)
    expect(html).toContain('収録 7/7')
    expect(html.match(/−2 強い逆風/g)).toHaveLength(7)
    expect(html).not.toContain('未収録')
    expect(html).not.toContain(COVERAGE_EXPLANATION)
    expect(hintText).toHaveBeenCalledTimes(1)
    expect(hintText.mock.calls[0][0]).toContain(COVERAGE_EXPLANATION)
    expect(hintText.mock.calls[0][0]).toContain('信頼度は根拠の確かさで、勝率ではありません。')
    expect(hintText.mock.calls[0][0]).not.toContain('未収録')
  })

  it('explains missing factors only inside the optional explanation for a partial assessment', () => {
    hintText.mockClear()
    const html = renderReport(judgments)
    const missing = '未収録は評価が掲載されていない状態で、中立や未調査を意味しません。'
    expect(html).toContain('>未収録<')
    expect(html).not.toContain(missing)
    expect(html).not.toContain(COVERAGE_EXPLANATION)
    expect(hintText).toHaveBeenCalledTimes(1)
    expect(hintText.mock.calls[0][0]).toContain(COVERAGE_EXPLANATION)
    expect(hintText.mock.calls[0][0]).toContain('信頼度は根拠の確かさで、勝率ではありません。')
    expect(hintText.mock.calls[0][0]).toContain(missing)
  })

  it('does not show an empty chart or invent neutral scores without assessments', () => {
    hintText.mockClear()
    for (const html of [renderReport(), renderReport([])]) {
      expect(html.match(/7モデルの評価は未収録です。/g)).toHaveLength(1)
      expect(html).toContain('<h3 class="type-body text-muted-foreground">7モデルの評価は未収録です。</h3>')
      expect(html).not.toContain('<h4')
      expect(html).not.toContain('モデル別の根拠')
      expect(html).not.toMatch(/<figure|<svg[^>]*viewBox="0 0 100 12"|<li\b[^>]*data-model-id=|中立|信頼度：|収録 \d\/7/)
    }
    expect(hintText).not.toHaveBeenCalled()
  })
})
