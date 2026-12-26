import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { MemoryRouter } from 'react-router'
import { describe, expect, it, vi } from 'vitest'

import { ApiError, UnpublishedViewError } from '../src/api/client'
import { parseStrategyView, strategyReadFailure, type StrategyRow } from '../src/api/strategy'
import type { DiscoveryMethodComparison, StrategyView, TrialReview } from '../src/api/types'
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
const policyReview = {
  comparison_sha256: '04'.repeat(32), conclusion: '検証用の条件はまだ採用しない。', reason: '単一条件では比較の幅が狭くなる例。', next_action: '異なる想定の根拠を次の資料で確かめる。',
} satisfies TrialReview
const discoveryReview = {
  comparison_sha256: '05'.repeat(32), conclusion: '試験の発掘方法は調査に残す。', reason: '以前の指標で見えない根拠を調べられる例。', next_action: '追加した調査の原典を次回確認する。',
} satisfies TrialReview
const synthetic = {
  schema_version: 2, discovery_comparison: null, price_observation: null, reviews: { policy: policyReview, discovery: null, price_observation: null }, generation: 'd'.repeat(64), published_at: '2030-01-01T00:00:00Z',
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

const discovery = {
  source: { market: 'JP', as_of: '2030-01-01', population_count: 120, before_method: 'opportunity-discovery-v3', after_method: 'opportunity-discovery-v4', before_published_at: '2030-01-01T01:00:00Z', after_published_at: '2030-01-01T02:00:00Z' },
  counts: { reported_cash_added: 17, ordinary_added: 16, nonpublic_event_overlap: 1, prior_finance_paths_absent: 5, lane_changed: 3, changed_to_research: 2, changed_to_input_review: 1 },
  research_case: {
    ticker: '123A', company_name: '研究用の会社', prior_lane: 'no_current_hypothesis', new_lane: 'alternative_financial_research', prior_finance_paths_absent: true,
    reported: { source_doc_id: 'S100ABCD', period_start: '2029-01-01', period_end: '2029-12-31', consolidation_basis: 'consolidated', operating_cash_yen: 480_000_000, capex_yen: 80_000_000, cash_after_capex_yen: 400_000_000, reported_cash_yield: '0.084' },
    interpretation: { cash_after_adjustments_yen: 100_000_000, prior_year_cash_after_adjustments_yen: 80_000_000, adjustment_basis: '運転資金の調整例。持続性は未確認。', decision_question: '来期の回収を確認する。', research_conclusion: 'この条件では買付の根拠はない。' },
  },
  input_sha256: 'a1'.repeat(32),
} satisfies DiscoveryMethodComparison

function render(node: ReturnType<typeof createElement>) {
  return renderToStaticMarkup(createElement(TooltipProvider, null, createElement(MemoryRouter, null, node)))
}

describe('strategy publication display', () => {
  it('draws grouped business decisions, source details and no implementation-status markers', () => {
    const html = render(createElement(StrategyMap, { view: parseStrategyView(synthetic) }))
    expect(html).toContain('現行の戦略')
    expect(html).toContain('<p class="type-body report-prose">' + synthetic.objective + '</p>')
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
    expect(html).toContain('>改善の判断・検証結果を見る</span>')
    expect(html).toContain('>買付条件</span>')
    expect(html).not.toMatch(/保存|実行する|売買注文|AIの改善案を見る/)
    expect(html).not.toContain(synthetic.experiment.proposal.label)
  })

  it('renders the paired comparison, actual rate plot and missing evidence without making it a result', () => {
    const info = vi.spyOn(infoHint, 'InfoHint')
    try {
      const html = render(createElement(StrategyLab, { view: parseStrategyView(synthetic) }))
      const hints = info.mock.calls.filter(([props]) => props.label === '買付条件の比較')
        .map(([props]) => renderToStaticMarkup(createElement('div', null, props.children))).join('')
      expect(html).toContain('下振れ確認の例（試案）')
      expect(html).toContain('利益につながる候補を見逃さず、下振れに耐える買値を探すための検証。')
      expect(hints).toContain(synthetic.experiment.change_reason)
      expect(html).toMatch(/今回の判断<\/p>[\s\S]*検証用の条件はまだ採用しない。[\s\S]*単一条件では比較の幅が狭くなる例。[\s\S]*比較可能な銘柄の条件適合数/)
      expect(html).toMatch(/次に確かめること<\/h3>[\s\S]*異なる想定の根拠を次の資料で確かめる。[\s\S]*銘柄別の比較/)
      expect(html).not.toContain(policyReview.comparison_sha256)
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

  it('shows the actual method comparison before the existing threshold trial without mixing their meanings', () => {
    const view = parseStrategyView({ ...synthetic, discovery_comparison: discovery, reviews: { policy: policyReview, discovery: discoveryReview, price_observation: null } })
    const info = vi.spyOn(infoHint, 'InfoHint')
    try {
      const html = render(createElement(StrategyLab, { view }))
      const card = html.slice(html.indexOf('発掘方法の比較'),html.indexOf('買付条件の比較'))
      const hints = info.mock.calls.filter(([props]) => props.label === '発掘方法の比較').map(([props]) => render(createElement('div', null, props.children))).join('')
      expect(card).toContain('従来の財務指標で見落とした企業を探す')
      expect(card).toMatch(/今回の判断<\/p>[\s\S]*試験の発掘方法は調査に残す。[\s\S]*以前の指標で見えない根拠を調べられる例。[\s\S]*同じ日本株 /)
      expect(card).toContain('同じ日本株 ')
      expect(card).toContain('120')
      expect(card).toMatch(/年次CF比較を追加<\/dt>[\s\S]*>17<\/span>.*件[\s\S]*従来の財務経路なし<\/dt>[\s\S]*>5<\/span>.*件[\s\S]*主な調査経路の変更<\/dt>[\s\S]*>3<\/span>/)
      expect(hints).toContain('通常の探索 ')
      expect(hints).toContain('非公開化関連の別枠との重複 ')
      expect(hints).toContain('買付件数や投資成績ではありません。')
      expect(card).toContain('個社の研究例（正式評価ではない）')
      expect(card).toContain('研究用の会社 · 123A')
      expect(card).toContain('従来：有力な仮説なし')
      expect(card).toContain('変更後：財務の別の根拠から調査')
      expect(card).toContain('報告年次CF（設備取得後）')
      expect(card).toContain('調整後の参考額')
      expect(card).toContain('4.<span class="numeric-fraction">00</span>億円')
      expect(card).toContain('1.<span class="numeric-fraction">00</span>億円')
      expect(card).toContain('width:100%')
      expect(card).toContain('width:25%')
      expect(card).toContain(discovery.research_case.interpretation.research_conclusion)
      expect(card).toMatch(/この企業で確かめること<\/p>[\s\S]*来期の回収を確認する。[\s\S]*<details class="type-body"><summary[^>]*>調整の根拠<\/summary>[\s\S]*運転資金の調整例。/)
      expect(card).toMatch(/<\/details>[\s\S]*次に確かめること<\/h3>[\s\S]*追加した調査の原典を次回確認する。/)
      expect(card).toContain('href="https://disclosure2dl.edinet-fsa.go.jp/searchdocument/pdf/S100ABCD.pdf"')
      expect(card).not.toMatch(/勝率|利益確率|購入する|採用する|href="\/opportunities|opportunity-discovery-v[34]/)
      expect(card).not.toContain(discovery.input_sha256)
      expect(card).not.toContain(discoveryReview.comparison_sha256)
      const unchanged = render(createElement(StrategyLab, { view: parseStrategyView(synthetic) }))
      expect(html.slice(html.indexOf('買付条件の比較')).replace(/:R[0-9a-z]+:/g, '')).toEqual(unchanged.slice(unchanged.indexOf('買付条件の比較')).replace(/:R[0-9a-z]+:/g, ''))
    } finally { info.mockRestore() }
  })

  it('links the map to both published review types or to a discovery-only lab', () => {
    const both = parseStrategyView({ ...synthetic, discovery_comparison: discovery, reviews: { policy: policyReview, discovery: discoveryReview, price_observation: null } })
    const discoveryOnly = parseStrategyView({ ...both, experiment: null, source_receipt: null, input_seed_sha256: null, reviews: { policy: null, discovery: discoveryReview, price_observation: null } })
    const bothHtml = render(createElement(StrategyMap, { view: both }))
    const discoveryHtml = render(createElement(StrategyMap, { view: discoveryOnly }))
    expect(bothHtml).toContain('href="/strategy?view=lab"')
    expect(bothHtml).toContain('>改善の判断・検証結果を見る</span>')
    expect(bothHtml).toContain('>発掘方法・買付条件</span>')
    expect(discoveryHtml).toContain('href="/strategy?view=lab"')
    expect(discoveryHtml).toContain('>改善の判断・検証結果を見る</span>')
    expect(discoveryHtml).toContain('>発掘方法</span>')
    expect(discoveryHtml).not.toContain('発掘方法・買付条件')
    expect(bothHtml).not.toContain(synthetic.experiment.proposal.label)
    expect(bothHtml).not.toContain(discoveryReview.conclusion)
  })

  it('shows a method-only comparison, or its aggregate without creating a fake case', () => {
    const base = { ...synthetic, experiment: null, source_receipt: null, input_seed_sha256: null, reviews: { policy: null, discovery: discoveryReview, price_observation: null } }
    const noCase = render(createElement(StrategyLab, { view: parseStrategyView({ ...base, discovery_comparison: { ...discovery, research_case: null } }) }))
    expect(noCase).toContain('発掘方法の比較')
    expect(noCase).not.toMatch(/研究用の会社|買付条件の比較|まだ公開されていません/)
    const negative = { ...discovery, research_case: { ...discovery.research_case, interpretation: { ...discovery.research_case.interpretation, cash_after_adjustments_yen: -50_000_000 } } }
    const html = render(createElement(StrategyLab, { view: parseStrategyView({ ...base, discovery_comparison: negative }) }))
    expect(html).toContain('-0.<span class="numeric-fraction">50</span>億円')
    expect(html).toContain('inset-y-0 w-px bg-foreground')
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
    const view = parseStrategyView({ ...synthetic, experiment: null, source_receipt: null, input_seed_sha256: null, reviews: { policy: null, discovery: null, price_observation: null } })
    expect(render(createElement(StrategyMap, { view }))).not.toContain('改善の判断・検証結果を見る')
    expect(render(createElement(StrategyLab, { view }))).toContain('改善案はまだ公開されていません。')
  })

  it('refuses missing required numeric/status fields rather than displaying an apparent zero', () => {
    for (const change of [
      { ...synthetic, experiment: undefined },
      { ...synthetic, schema_version: 1 },
      { ...synthetic, discovery_comparison: undefined },
      { ...synthetic, reviews: undefined },
      { ...synthetic, reviews: { policy: null, discovery: null, price_observation: null } },
      { ...synthetic, reviews: { policy: { ...policyReview, next_action: ' ' }, discovery: null } },
      { ...synthetic, reviews: { policy: { ...policyReview, comparison_sha256: 'bad' }, discovery: null } },
      { ...synthetic, reviews: { policy: policyReview, discovery: discoveryReview, price_observation: null } },
      { ...synthetic, discovery_comparison: discovery, reviews: { policy: policyReview, discovery: null } },
      { ...synthetic, discovery_comparison: { ...discovery, counts: { ...discovery.counts, prior_finance_paths_absent: null } } },
      { ...synthetic, discovery_comparison: { ...discovery, research_case: { ...discovery.research_case, reported: { ...discovery.research_case.reported, source_doc_id: '../wrong' } } } },
      { ...synthetic, discovery_comparison: { ...discovery, research_case: { ...discovery.research_case, interpretation: { ...discovery.research_case.interpretation, cash_after_adjustments_yen: undefined } } } },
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
