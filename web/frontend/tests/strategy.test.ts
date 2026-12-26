import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { MemoryRouter } from 'react-router'
import { describe, expect, it, vi } from 'vitest'

import { ApiError, UnpublishedViewError } from '../src/api/client'
import { parseStrategyView, strategyReadFailure, type StrategyRow } from '../src/api/strategy'
import type { StrategyView } from '../src/api/types'
import { TooltipProvider } from '../src/components/ui/tooltip'
import { StrategyScatter } from '../src/components/StrategyScatter'
import { strategyScatterData } from '../src/lib/strategy-presentation'
import * as infoHint from '../src/components/InfoHint'
import { StrategyLab, StrategyMap } from '../src/pages/StrategyPage'

// Deliberately synthetic. No real private report IDs, source digests or research result.
const first = {
  assessment_id: 'a'.repeat(64), ticker: 'TEST1', company_name: '検証会社A', share_class: 'ordinary',
  conclusion: 'supported', quote_price: '100', usual_label: '通常例', recession_label: '弱気例',
  usual_terminal_value: '115', recession_terminal_value: '98', usual_return: '0.1431', recession_return: '-0.02587',
  recession_unavailable_reason: null, baseline_status: 'meets', proposal_status: 'meets', cohort: 'both',
} satisfies StrategyRow
const dropped = {
  ...first, assessment_id: 'b'.repeat(64), ticker: 'TEST2', company_name: '検証会社B',
  recession_terminal_value: '70', recession_return: '-0.30419', proposal_status: 'not_meet', cohort: 'baseline_only',
} satisfies StrategyRow
const unknown = {
  ...first, assessment_id: 'c'.repeat(64), ticker: 'TEST3', company_name: null,
  conclusion: 'undetermined', recession_label: null, recession_terminal_value: null, recession_return: null,
  recession_unavailable_reason: 'ケースの対応付け未確認', proposal_status: 'unavailable', cohort: 'unknown',
} satisfies StrategyRow
const synthetic = {
  schema_version: 1, generation: 'd'.repeat(64), published_at: '2030-01-01T00:00:00Z',
  map_revision: 'example-v1', objective: '長期の価値と保有耐性を比べる説明例',
  map: [
    { id: 'market', label: '環境', summary: '環境の説明例', status: 'implemented', details: ['観測を確認する'] },
    { id: 'discovery', label: '発掘', summary: '発掘の説明例', status: 'implemented', details: ['利益と現金の確認', '事業成長の確認'] },
    { id: 'valuation', label: '評価', summary: '評価の説明例', status: 'implemented', details: [] },
    { id: 'entry', label: '入口', summary: '入口の説明例', status: 'manual', details: [] },
    { id: 'hold', label: '保有', summary: '保有の説明例', status: 'manual', details: [] },
    { id: 'exit', label: '撤退', summary: '撤退の説明例', status: 'planned', details: [] },
  ],
  source_receipt: {
    schema_version: 1, market: 'JP', published_generation: '1'.repeat(64), reviewed_collection_sha256: 'e'.repeat(64), public_collection_sha256: '2'.repeat(64),
    published_at: '2029-12-31T22:00:00Z', serving_last_modified_at: '2029-12-31T23:00:00Z', public_report_count: 3, selected_report_count: 3,
  }, input_seed_sha256: '3'.repeat(64),
  experiment: {
    source: { market: 'JP', as_of: '2030-01-01', quote_date: '2029-12-28', horizon_end: '2030-12-31', collection_sha256: 'e'.repeat(64), report_count: 3 },
    cost: { buy_fraction: '0.003', sell_fraction: '0.003' },
    baseline: { label: '通常収益の例', usual_minimum_return: '0.1', recession_minimum_return: null },
    proposal: { label: '下振れ確認の例', usual_minimum_return: '0.1', recession_minimum_return: '-0.2' },
    change_reason: '急な下振れを候補から分ける検証例',
    reference: { supported: 2, undetermined: 1, not_supported: 0 },
    counts: { both: 1, baseline_only: 1, proposal_only: 0, neither: 0, unknown: 1 },
    coverage: { total: 3, usual_bound: 3, recession_bound: 2, paired_decidable: 2 },
    rows: [first, dropped, unknown], input_sha256: 'f'.repeat(64),
  },
} satisfies StrategyView

function render(node: ReturnType<typeof createElement>) {
  return renderToStaticMarkup(createElement(TooltipProvider, null, createElement(MemoryRouter, null, node)))
}

describe('strategy publication display', () => {
  it('draws grouped business decisions, source details and no implementation-status markers', () => {
    const html = render(createElement(StrategyMap, { view: parseStrategyView(synthetic) }))
    expect(html).toContain('現行の戦略')
    expect(html).not.toMatch(/実装済み|人が判断|検討中|詳しく見る/)
    expect(html).toContain('候補を見つける')
    expect(html).toContain('価値と買値を決める')
    expect(html).toContain('保有と出口を見直す')
    expect(html).toContain('利益と現金の確認')
    expect(html).toContain('事業成長の確認')
    let end = 0
    for (const item of synthetic.map) {
      const start = html.indexOf(`>${item.label}</h4>`)
      expect(start).toBeGreaterThan(end)
      end = start
    }
    expect(html).toContain('href="/strategy?view=lab"')
    expect(html).not.toMatch(/保存|実行する|売買注文/)
  })

  it('renders the paired comparison, actual rate plot and missing evidence without making it a result', () => {
    const info = vi.spyOn(infoHint, 'InfoHint')
    try {
      const html = render(createElement(StrategyLab, { view: parseStrategyView(synthetic) }))
      const hints = info.mock.calls.filter(([props]) => props.label === 'AIの改善提案')
        .map(([props]) => renderToStaticMarkup(createElement('div', null, props.children))).join('')
      expect(html).toContain('未採用の試案')
      expect(html).toContain('比較可能な銘柄の適合数：2件から1件')
      expect(html).toContain('条件適合数（2/3件）')
      expect(hints).toContain('既刊の正式評価（参照のみ）：支持 ')
      expect(html).toContain('固定時の公開一覧3件中')
      expect(html).toContain('将来の運用実績は未検証です。')
      expect(html).toContain('変更で外れた · 1件')
      expect(html).toContain('変更後も適合する例')
      expect(html).toContain('通常想定の高い脱落例')
      expect(html).toContain('比較不能 · 1件')
      expect(html).toContain('両想定を確認 2/3件（未確認 1件はグラフに含めない）')
      expect(html).toContain('ケースの対応付け未確認')
      expect(html).toContain('変更案 不明')
      expect(html).toContain('href="/opportunities/jp?assessment=' + first.assessment_id + '"')
      expect(html).toContain('14.<span class="numeric-fraction">3</span>%')
      expect(html).toContain('-30.<span class="numeric-fraction">4</span>%')
      expect(html.match(/data-strategy-point=/g)).toHaveLength(2)
      expect(html).toContain('data-strategy-threshold="usual"')
      expect(html).toContain('data-strategy-threshold="recession"')
      expect(html).toContain('viewBox="0 0 337 324"')
      expect(html).toMatch(/<text\b[^>]*class="type-meta fill-muted-foreground"[^>]*>0\.<tspan class="numeric-fraction">0<\/tspan>%<\/text>/)
      expect(html).toContain('data-slot="table-header"')
      expect(html).toMatch(/<summary\b[^>]*min-h-\[44px\][^>]*>変更後も適合 · 1件<\/summary>/)
      expect(html).not.toMatch(/data-strategy-point="unknown"|勝率|利益確率|注文する|採用する|仮基準 B0|変更案 B1/)
      expect(html).not.toContain(synthetic.experiment.input_sha256)
      expect(html).not.toContain(synthetic.experiment.source.collection_sha256)
    } finally { info.mockRestore() }
  })

  it('plots only paired finite returns and includes zero and both proposal thresholds on one common scale', () => {
    const experiment = synthetic.experiment
    const chart = strategyScatterData(experiment)
    expect(chart.points.map(point => point.row.ticker)).toEqual([first.ticker, dropped.ticker])
    expect(chart.points[0]).toMatchObject({ usual: 0.1431, recession: -0.02587 })
    expect(chart.missing).toBe(1)
    expect(chart.usualMinimum).toBe(0.1)
    expect(chart.recessionMinimum).toBe(-0.2)
    expect(chart.limit).toBeGreaterThan(0.30419)
    expect(render(createElement(StrategyScatter, { experiment: { ...experiment, rows: [unknown] } }))).toContain('両方を確認できる銘柄がありません。')
    const noWeakCutoff = { ...experiment, proposal: { ...experiment.proposal, recession_minimum_return: null } }
    expect(render(createElement(StrategyScatter, { experiment: noWeakCutoff }))).not.toContain('data-strategy-threshold="recession"')
  })

  it('keeps map readable and shows an unpublished lab instead of fabricated results', () => {
    const view = parseStrategyView({ ...synthetic, experiment: null, source_receipt: null, input_seed_sha256: null })
    expect(render(createElement(StrategyMap, { view }))).not.toContain('AIの改善案を見る')
    expect(render(createElement(StrategyLab, { view }))).toContain('改善案はまだ公開されていません。')
  })

  it('refuses missing required numeric/status fields rather than displaying an apparent zero', () => {
    for (const change of [
      { ...synthetic, experiment: undefined },
      { ...synthetic, map: synthetic.map.slice(0, -1) },
      { ...synthetic, map: [...synthetic.map].reverse() },
      { ...synthetic, experiment: { ...synthetic.experiment, rows: [{ ...first, recession_return: undefined }] } },
      { ...synthetic, experiment: { ...synthetic.experiment, proposal: { ...synthetic.experiment.proposal, usual_minimum_return: 'NaN' } } },
      { ...synthetic, experiment: { ...synthetic.experiment, counts: { ...synthetic.experiment.counts, unknown: null } } },
    ]) expect(() => parseStrategyView(change)).toThrow('Invalid strategy view')
  })

  it('differentiates no publication, authorization failure and read error', () => {
    expect(strategyReadFailure(new UnpublishedViewError(404, 'Not Found'))).toBe('unpublished')
    expect(strategyReadFailure(new ApiError(401, 'Unauthorized'))).toBe('unauthorized')
    expect(strategyReadFailure(new ApiError(404, 'Not Found'))).toBe('error')
    expect(strategyReadFailure(new TypeError('Invalid strategy view'))).toBe('error')
  })
})
