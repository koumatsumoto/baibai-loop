import { createElement, Fragment } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { MemoryRouter } from 'react-router'
import { describe, expect, it, vi } from 'vitest'

import { ApiError, UnpublishedViewError } from '../src/api/client'
import { parseStrategyView, strategyReadFailure, type StrategyRow } from '../src/api/strategy'
import type { DiscoveryMethodComparison, HistoricalPriceCashComparison, HistoricalPriceObservation, StrategyView, TrialReview, YenCashComparison } from '../src/api/types'
import { TooltipProvider } from '../src/components/ui/tooltip'
import { StrategyScatter } from '../src/components/StrategyScatter'
import { StrategyDiscoveryCard } from '../src/components/StrategyDiscoveryCard'
import { WorldMarketObservations } from '../src/components/WorldEconomyCards'
import { strategyScatterData } from '../src/lib/strategy-presentation'
import * as infoHint from '../src/components/InfoHint'
import { StrategyLab, StrategyMap } from '../src/pages/StrategyPage'

// Deliberately synthetic. No real private report IDs, source digests or research result.
const first = {
  assessment_id: 'a'.repeat(64), ticker: 'TEST1', company_name: '検証会社A', share_class: 'ordinary',
  conclusion: 'supported', quote_price: '100', usual_label: '通常例', recession_label: '弱気例',
  usual_terminal_value: '115', recession_terminal_value: '98', usual_return: '0.1431', recession_return: '-0.02587',
  recession_unavailable_reason: null, baseline_status: 'meets', proposal_status: 'meets', cohort: 'both',
  proposal_entry_bound: { status: 'bounded', maximum_price: '103' },
} satisfies StrategyRow
const dropped = {
  ...first, assessment_id: 'b'.repeat(64), ticker: 'TEST2', company_name: '検証会社B',
  recession_terminal_value: '70', recession_return: '-0.30419', proposal_status: 'not_meet', cohort: 'baseline_only',
  proposal_entry_bound: { status: 'bounded', maximum_price: '86' },
} satisfies StrategyRow
const unknown = {
  ...first, assessment_id: 'c'.repeat(64), ticker: 'TEST3', company_name: null,
  conclusion: 'undetermined', recession_label: null, recession_terminal_value: null, recession_return: null,
  recession_unavailable_reason: 'ケースの対応付け未確認', proposal_status: 'unavailable', cohort: 'unknown',
  proposal_entry_bound: { status: 'unavailable', maximum_price: null },
} satisfies StrategyRow
const policyReview = {
  comparison_sha256: '04'.repeat(32), conclusion: '検証用の条件はまだ採用しない。', reason: '単一条件では比較の幅が狭くなる例。', next_action: '異なる想定の根拠を次の資料で確かめる。',
} satisfies TrialReview
const discoveryReview = {
  comparison_sha256: '05'.repeat(32), conclusion: '試験の発掘方法は調査に残す。', reason: '以前の指標で見えない根拠を調べられる例。', next_action: '追加した調査の原典を次回確認する。',
} satisfies TrialReview
const synthetic = {
  schema_version: 8, market_observation: null, discovery_comparison: null, price_observation: null, reviews: { policy: policyReview, discovery: null, price_observation: null }, generation: 'd'.repeat(64), published_at: '2030-01-01T00:00:00Z',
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

const marketJudgment = {
  context_id: 'market-context-assessment-2029-12-31-fixture',
  as_of: '2029-12-31',
  known_at: '2029-12-31T10:00:00Z',
  published_at: '2029-12-31T11:00:00Z',
  recorded_at: '2029-12-31T12:00:00Z',
  summary: '合成：輸出額と数量は別の観測。',
  changes: [{ summary: '名目と数量を分ける。', source_ids: ['world'] }],
  counter_evidence: [{ summary: '地域全体で一様に事業需要が落ちるとは限らない。', source_ids: ['world'] }],
  uncertainties: [{ summary: '企業の受注と費用は未確認。', source_ids: ['saved'] }],
  implications: [{ summary: '受注・回収・普通株主現金を確認する。', source_ids: ['world', 'public'] }],
  sources: [
    { input_id: 'world', observation_as_of: '2029-12-31', available_at: '2029-12-31T09:00:00Z', status: 'ok',
      reference: 'baibai-serving/views/world.json#generation=' + 'c'.repeat(64) + '&sha256=' + 'd'.repeat(64) },
    { input_id: 'public', observation_as_of: '2029-12-31', available_at: '2029-12-31T09:00:00Z', status: 'ok',
      reference: 'https://www.boj.or.jp/statistics/synthetic.html' },
    { input_id: 'saved', observation_as_of: null, available_at: '2029-12-31T09:00:00Z', status: 'missing', reference: null },
  ],
} satisfies NonNullable<StrategyView['market_assessment']>

describe('same authored market judgment on the strategy map', () => {
  it('shows the assessment date and actual research conditions without rerunning or changing the lab', () => {
    const view = parseStrategyView({ ...synthetic, market_assessment: marketJudgment })
    const html = render(createElement(StrategyMap, { view }))
    expect(html.indexOf('市場判断')).toBeLessThan(html.indexOf('現行の戦略'))
    expect(html).toContain('2029-12-31')
    expect(html).toContain(marketJudgment.summary)
    expect(html).toContain('次の銘柄調査で確認すること')
    expect(html).toContain(marketJudgment.implications[0]!.summary)
    expect(html).toContain(marketJudgment.counter_evidence[0]!.summary)
    expect(html).toContain('世界経済の固定観測版')
    expect(html).toContain('保存資料 · 未確認')
    expect(html).toContain('href="https://www.boj.or.jp/statistics/synthetic.html"')
    expect(html).not.toContain('href="baibai-serving/')
    expect(render(createElement(StrategyLab, { view }))).toBe(render(createElement(StrategyLab, { view: parseStrategyView(synthetic) })))
    expect(render(createElement(StrategyMap, { view: parseStrategyView(synthetic) }))).not.toContain('市場判断')
  })
  it('lets the reader open sources and clocks independently of the evidence claims', () => {
    const draw = (assessment: NonNullable<StrategyView['market_assessment']>) =>
      render(createElement(StrategyMap, { view: parseStrategyView({ ...synthetic, market_assessment: assessment }) }))
    const html = draw(marketJudgment)
    const blocks = html.match(/<details\b[\s\S]*?<\/details>/g) ?? []
    const evidence = blocks.find(block => block.includes('根拠・反証</summary>'))!
    const sources = blocks.find(block => block.includes('出典・情報時点（3件）</summary>'))!
    expect(evidence).toBeDefined()
    expect(sources).toBeDefined()
    expect(html.indexOf(evidence)).toBeLessThan(html.indexOf(sources))
    expect(evidence).toContain(marketJudgment.changes[0]!.summary)
    expect(evidence).toContain(marketJudgment.counter_evidence[0]!.summary)
    expect(evidence).toContain(marketJudgment.uncertainties[0]!.summary)
    expect(evidence).not.toContain('世界経済の固定観測版')
    expect(evidence).not.toContain('情報締切')
    expect(sources).toContain('出典1 · 世界経済の固定観測版 · 2029-12-31')
    expect(sources).toContain('出典3 · 保存資料 · 未確認')
    expect(sources).toContain('dateTime="2029-12-31T09:00:00Z">2029-12-31 18:00 JST')
    expect(sources).toContain('情報締切 <time dateTime="2029-12-31T10:00:00Z">2029-12-31 19:00 JST')
    expect(sources).toContain('判断受付 <time dateTime="2029-12-31T12:00:00Z">2029-12-31 21:00 JST')
    expect(sources).not.toContain(marketJudgment.changes[0]!.summary)
    expect(html.indexOf(marketJudgment.implications[0]!.summary)).toBeLessThan(html.indexOf(evidence))
    expect(evidence).toMatch(/^<details class=/)
    expect(sources).toMatch(/^<details class=/)
    const noClaims = draw({ ...marketJudgment, changes: [], counter_evidence: [], uncertainties: [], implications: [], sources: [] })
    expect(noClaims).not.toContain('根拠・反証</summary>')
    expect(noClaims).toContain('情報時点</summary>')
    expect(noClaims).toContain('情報締切')
  })
  it('matches each claim to its already validated source instead of implying all sources support all claims', () => {
    const html = render(createElement(StrategyMap, { view: parseStrategyView({ ...synthetic, market_assessment: marketJudgment }) }))
    expect(html).toMatch(/名目と数量を分ける。<span[^>]*> ［<span>出典1<\/span>］/)
    expect(html).toMatch(/企業の受注と費用は未確認。<span[^>]*> ［<span>出典3（未確認）<\/span>］/)
    expect(html).toMatch(/受注・回収・普通株主現金を確認する。<span[^>]*> ［<span>出典1<\/span><span>・<a[^>]*href="https:\/\/www.boj.or.jp\/statistics\/synthetic.html"[^>]*>出典2<\/a>/)
    expect(html).toContain('出典1 · 世界経済の固定観測版')
    expect(html).toMatch(/出典2 · <a[^>]*href="https:\/\/www.boj.or.jp\/statistics\/synthetic.html"[^>]*>www.boj.or.jp<\/a>/)
    expect(html).toContain('出典3 · 保存資料 · 未確認')
    expect(html).not.toContain('href="baibai-serving/')
  })
  it('renders different selections from one exact fixed World original as one unnumbered reference', () => {
    const first = marketJudgment.sources[0]!
    const single = {
      ...marketJudgment, sources: [first],
      changes: [{ summary: '観測', source_ids: [first.input_id] }],
      counter_evidence: [{ summary: '反証', source_ids: [first.input_id] }],
      uncertainties: [], implications: [{ summary: '次の条件', source_ids: [first.input_id] }],
    }
    const two = {
      ...single, sources: [first, { ...first, input_id: 'world-market-observation' }],
      changes: [{ summary: '観測', source_ids: [first.input_id, 'world-market-observation'] }],
      counter_evidence: [{ summary: '反証', source_ids: ['world-market-observation'] }],
    }
    const draw = (assessment: NonNullable<StrategyView['market_assessment']>) =>
      render(createElement(StrategyMap, { view: parseStrategyView({ ...synthetic, market_assessment: assessment }) }))
    const html = draw(two)
    expect(html).toBe(draw(single))
    expect(html.match(/世界経済の固定観測版/g)).toHaveLength(1)
    expect(html).not.toMatch(/出典[12]/)
  })
  it('does not collapse distinct observation dates, availability clocks, missing statuses or unlinked sources', () => {
    const first = marketJudgment.sources[0]!
    const privateSource = marketJudgment.sources[2]!
    const all = {
      ...marketJudgment,
      sources: [
        first, { ...first, input_id: 'other-date', observation_as_of: '2029-12-30' },
        { ...first, input_id: 'earlier-clock', available_at: '2029-12-31T08:00:00Z' },
        { ...first, input_id: 'failed', status: 'failed' as const },
        privateSource, { ...privateSource, input_id: 'other-private' },
      ],
      changes: [{ summary: '実観測', source_ids: ['world', 'other-date', 'earlier-clock'] }],
      counter_evidence: [{ summary: '別説明', source_ids: [] }],
      uncertainties: [{ summary: '未確認項目', source_ids: ['failed', 'saved', 'other-private'] }],
      implications: [{ summary: '調査条件', source_ids: [] }],
    }
    const html = render(createElement(StrategyMap, { view: parseStrategyView({ ...synthetic, market_assessment: all }) }))
    expect(html.match(/世界経済の固定観測版/g)).toHaveLength(4)
    expect(html.match(/保存資料 · 未確認/g)).toHaveLength(2)
    expect(html).toContain('出典4（取得失敗）')
    expect(html).toContain('出典5（未確認）')
    expect(html).toContain('出典6（未確認）')
    expect(html).toContain('出典2 · 世界経済の固定観測版 · 2029-12-30')
    expect(html).toContain('dateTime="2029-12-31T08:00:00Z">2029-12-31 17:00 JST')
    expect(html).toContain('別説明</li>')
    expect(html).toContain('調査条件</li>')
    expect(html).not.toContain('other-private')
  })
  it('rejects an impossible source or assessment clock, dangling citation, or private link', () => {
    for (const market_assessment of [
      { ...marketJudgment, recorded_at: '2030-01-01T01:00:00Z' },
      { ...marketJudgment, implications: [{ summary: '不明な出典', source_ids: ['unknown'] }] },
      { ...marketJudgment, sources: [{ ...marketJudgment.sources[0]!, available_at: '2030-01-01T01:00:00Z' }, ...marketJudgment.sources.slice(1)] },
      { ...marketJudgment, sources: [{ ...marketJudgment.sources[0]!, reference: '/private/path' }, ...marketJudgment.sources.slice(1)] },
    ]) expect(() => parseStrategyView({ ...synthetic, market_assessment })).toThrow('Invalid strategy view')
  })
})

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

const priceObservation = {
  source: {
    market: 'JP', method: 'opportunity-discovery-v3', as_of: '2031-01-02',
    selection_published_at: '2031-01-02T01:00:00Z', first_verified_readback_at: '2031-01-02T02:00:00Z',
    first_session: '2031-01-06', last_session: '2031-01-10', session_count: 5,
    population_count: 12, outcome_received_through: '2031-01-10T07:00:00Z',
  },
  basis: 'raw_first_open_to_raw_last_close_no_share_or_rights_change',
  dividends_excluded: true,
  groups: [
    { lane: 'growth_research', population: 4, observed: 3, unresolved: 1, p25: '-0.01', median: '0.035', p75: '0.12' },
    { lane: 'alternative_financial_research', population: 4, observed: 3, unresolved: 1, p25: '-0.05', median: '0', p75: '0.05' },
    { lane: 'input_review', population: 2, observed: 2, unresolved: 0, p25: '-0.08', median: '-0.02', p75: '0.015' },
    { lane: 'no_current_hypothesis', population: 2, observed: 0, unresolved: 2, p25: null, median: null, p75: null },
  ],
  coverage: {
    population: 12, observed: 8, unresolved: 4, old_only_current: 1, current_only_excluded: 2,
    unresolved_reasons: { reported_no_trade: 2, missing_primary_row: 1, invalid_or_nontraded_ohlcv: 1,
      action_or_unproved_share_unit: 1, conflicting_or_invalid_primary_identity: 0 },
  },
  input_sha256: 'a7'.repeat(32),
} satisfies HistoricalPriceObservation

const observationReview = {
  comparison_sha256: '03'.repeat(32), conclusion: '調査の入口は残す。',
  reason: '短い価格観測だけで買付の条件は決めない。', next_action: '別の期間でも価格と財務を確かめる。',
} satisfies TrialReview

function render(node: ReturnType<typeof createElement>) {
  return renderToStaticMarkup(createElement(TooltipProvider, null, createElement(MemoryRouter, null, node)))
}

describe('strategy publication display', () => {
  it('keeps original dividend conditions distinct from the stock-by-stock price-only returns', () => {
    const experiment = {
      ...synthetic.experiment,
      rows: [{ ...first, usual_label: '通常例（予想配当受領）', recession_label: '弱気例（予想配当受領）' }, dropped, unknown],
    }
    const info = vi.spyOn(infoHint, 'InfoHint')
    try {
      const html = render(createElement(StrategyLab, { view: parseStrategyView({ ...synthetic, experiment }) }))
      const start = html.indexOf('銘柄別の比較（配当抜き・費用後）')
      expect(start).toBeGreaterThan(-1)
      const detail = html.slice(start)
      const visible = detail.replace(/<[^>]*>/g, '')
      expect(visible).toContain('14.3%通常例（予想配当受領）')
      expect(visible).toContain('-2.6%弱気例（予想配当受領）')
      expect(visible).toContain('ケースの対応付け未確認')
      expect(detail).toContain('/opportunities/jp?ticker=TEST1&amp;assessment=' + first.assessment_id)
      const hints = info.mock.calls.filter(([props]) => props.label === '銘柄別の比較（配当抜き・費用後）')
        .map(([props]) => renderToStaticMarkup(createElement('div', null, props.children))).join('')
      expect(hints).toContain('条件名に配当があっても比較収益率には含めません。売買費用控除後・税引前です。')
      expect(hints).toContain('期末試算・収益率は表示用に丸め、条件適否は丸め前の値で判定します。')
      expect(hints).toContain('同じ銘柄コードの公開レポートだけを一覧に示します。')
    } finally { info.mockRestore() }
  })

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
      expect(hints).toContain('期末試算・収益率は表示用に丸め、条件適否は丸め前の値で判定します。')
      expect(html).toMatch(/今回の判断<\/p>[\s\S]*検証用の条件はまだ採用しない。[\s\S]*単一条件では比較の幅が狭くなる例。[\s\S]*試案で外れる1件のうち、元の評価で「割安の根拠あり」だったのは1件です。[\s\S]*条件適合数（両案の適否判定/)
      expect(html).toMatch(/次に確かめること<\/h3>[\s\S]*異なる想定の根拠を次の資料で確かめる。[\s\S]*条件適合数（両案の適否判定/)
      expect(html.split(policyReview.next_action)).toHaveLength(2)
      expect(html).not.toContain(policyReview.comparison_sha256)
      expect(html).toContain('両案の適否を判定できた銘柄の適合数：2件から1件')
      expect(html).toContain('条件適合数（両案の適否判定 2/3件）')
      expect(hints).toContain('既刊の正式評価（参照のみ）：支持 ')
      expect(html).toContain('固定時の公開一覧3件中')
      expect(html.indexOf('固定時の公開一覧3件中')).toBeLessThan(html.indexOf('今回の判断'))
      expect(html.indexOf('期末 <time dateTime="2030-12-31">2030-12-31</time>')).toBeLessThan(html.indexOf('今回の判断'))
      expect(html.split('固定時の公開一覧3件中')).toHaveLength(2)
      expect(html).toContain('将来の運用実績は未検証です。')
      expect(html).toContain('変更で外れた · 1件')
      expect(html).toContain('変更後も適合する例')
      expect(html).toContain('通常想定の高い脱落例')
      expect(html).toContain('比較不能 · 1件')
      expect(html).toContain('両想定を確認 2/3件（未確認 1件はグラフに含めない）')
      expect(html).toContain('ケースの対応付け未確認')
      expect(html).toContain('変更案 不明')
      // Both the representative example and its comparison row keep the frozen report and issuer.
      expect(html.split('href="/opportunities/jp?ticker=TEST1&amp;assessment=' + first.assessment_id + '"')).toHaveLength(3)
      expect(html).toContain('TEST1 · 元の評価：割安の根拠あり')
      expect(html).toContain('TEST2 · 元の評価：割安の根拠あり')
      expect(html).toContain('TEST3 · 元の評価：割安の判断は保留')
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

  it('distinguishes no paired verdict from paired verdicts with no qualifying reports', () => {
    // Both fixtures have an unbound recession role; only the known usual shortfall
    // decides both policies. A lack of scatter points is independent of this count.
    const neither: StrategyRow = {
      ...unknown, usual_terminal_value: '108', usual_return: '0.0735393818544367',
      baseline_status: 'not_meet', proposal_status: 'not_meet', cohort: 'neither',
    }
    function renderSingle(item: StrategyRow, paired: number) {
      const experiment = {
        ...synthetic.experiment,
        source: { ...synthetic.experiment.source, report_count: 1 },
        reference: { supported: 0, undetermined: 1, not_supported: 0 },
        counts: { both: 0, baseline_only: 0, proposal_only: 0, neither: paired, unknown: 1 - paired },
        coverage: { total: 1, usual_bound: 1, recession_bound: 0, paired_decidable: paired },
        rows: [item],
      }
      const view = parseStrategyView({ ...synthetic, experiment,
        source_receipt: { ...synthetic.source_receipt, public_report_count: 1, selected_report_count: 1 } })
      return render(createElement(StrategyLab, { view }))
    }
    const unavailable = renderSingle(unknown, 0)
    expect(unavailable).toContain('両案を比較できる銘柄は未確認（0/1件）')
    expect(unavailable).not.toContain('条件適合数（両案の適否判定')
    expect(unavailable).not.toContain('両案の適否を判定できた銘柄の適合数：')
    expect(unavailable).not.toContain('style="width:0%"')
    expect(unavailable).toContain('比較不能 · 1件')
    const noneQualify = renderSingle(neither, 1)
    expect(noneQualify).not.toContain('両案を比較できる銘柄は未確認')
    expect(noneQualify).toContain('条件適合数（両案の適否判定 1/1件）')
    expect(noneQualify).toContain('両案の適否を判定できた銘柄の適合数：0件から0件')
    expect(noneQualify).toContain('両方で非適合 · 1件')
    for (const html of [unavailable, noneQualify]) {
      expect(html).toContain('通常・景気悪化の両方を確認できる銘柄がありません。')
      expect(html).not.toContain('data-strategy-point=')
      expect(html).toContain('比較する期末収益率の条件')
    }
  })

  it('links a report newly admitted by a relaxed condition even when the scatter has no adverse value', () => {
    // Same condition and price basis as the engine's single-row relaxation case.
    const added: StrategyRow = {
      ...unknown, assessment_id: '9'.repeat(64), ticker: '1001', company_name: '検証会社D',
      usual_terminal_value: '108', usual_return: '0.0735393818544367',
      baseline_status: 'not_meet', proposal_status: 'meets', cohort: 'proposal_only',
      proposal_entry_bound: { status: 'bounded', maximum_price: '102' },
    }
    const experiment = {
      ...synthetic.experiment,
      source: { ...synthetic.experiment.source, report_count: 1 },
      proposal: { label: '通常条件の緩和例', usual_minimum_return: '0.05', recession_minimum_return: null },
      reference: { supported: 0, undetermined: 1, not_supported: 0 },
      counts: { both: 0, baseline_only: 0, proposal_only: 1, neither: 0, unknown: 0 },
      coverage: { total: 1, usual_bound: 1, recession_bound: 0, paired_decidable: 1 },
      rows: [added],
    }
    const view = parseStrategyView({ ...synthetic, experiment,
      source_receipt: { ...synthetic.source_receipt, public_report_count: 1, selected_report_count: 1 } })
    const html = render(createElement(StrategyLab, { view }))
    const details = html.indexOf('銘柄別の比較（配当抜き・費用後）')
    expect(details).toBeGreaterThan(-1)
    const summary = html.slice(0, details)
    expect(summary).toContain('条件適合数（両案の適否判定 1/1件）')
    expect(summary).toContain('両案の適否を判定できた銘柄の適合数：0件から1件')
    expect(summary).toContain('通常・景気悪化の両方を確認できる銘柄がありません。')
    expect(summary).not.toContain('data-strategy-point=')
    const href = 'href="/opportunities/jp?ticker=1001&amp;assessment=' + added.assessment_id + '"'
    const exampleStart = summary.indexOf(href)
    expect(exampleStart).toBeGreaterThan(-1)
    const example = summary.slice(exampleStart, summary.indexOf('</a>', exampleStart)).replace(/<[^>]*>/g, '')
    expect(example).toContain('変更後に加わった例 · 元の評価：割安の判断は保留')
    expect(example).toContain('検証会社D')
    expect(example).toContain('通常想定7.4%')
    expect(example).toContain('景気悪化想定未確認')
    expect(summary).not.toMatch(/通常想定の高い脱落例|変更後も適合する例|試案で外れる/)
    expect(html.slice(details)).toContain(href)
  })

  it('shows the computed reference ceiling without calculating a second policy in the UI', () => {
    const rows = [
      { ...first, proposal_entry_bound: { status: 'bounded', maximum_price: '103' } },
      { ...dropped, proposal_entry_bound: { status: 'unbounded', maximum_price: null } },
      { ...unknown, proposal_entry_bound: { status: 'unavailable', maximum_price: null } },
    ]
    const withRows = (current: unknown[]) => ({ ...synthetic, experiment: { ...synthetic.experiment, rows: current } })
    const visible = render(createElement(StrategyLab, { view: parseStrategyView(withRows(rows)) })).replace(/<[^>]*>/g, '')
    expect(visible).toContain('試案買値上限 103')
    expect(visible).toContain('試案買値上限 制限なし')
    expect(visible).toContain('試案買値上限 未確認')
    expect(render(createElement(StrategyLab, { view: parseStrategyView(synthetic) }))).toContain('試案買値上限')
    for (const bad of [
      undefined,
      null,
      { status: 'bounded', maximum_price: null },
      { status: 'bounded', maximum_price: '-1' },
      { status: 'below_display_unit', maximum_price: '0' },
      { status: 'unbounded', maximum_price: '100' },
      { status: 'unavailable', maximum_price: '0' },
    ]) {
      expect(() => parseStrategyView(withRows([{ ...first, proposal_entry_bound: bad }, ...rows.slice(1)]))).toThrow('Invalid strategy view')
    }
    const zero = render(createElement(StrategyLab, { view: parseStrategyView(withRows([{ ...first, proposal_entry_bound: { status: 'bounded', maximum_price: '0' } }, ...rows.slice(1)])) })).replace(/<[^>]*>/g, '')
    expect(zero).toContain('試案買値上限 成立する買値なし')
    const below = { ...first, proposal_entry_bound: { status: 'below_display_unit', maximum_price: null } }
    const belowJP = render(createElement(StrategyLab, { view: parseStrategyView(withRows([below, ...rows.slice(1)])) })).replace(/<[^>]*>/g, '')
    expect(belowJP).toContain('試案買値上限 1未満')
    const us = withRows([{ ...first, proposal_entry_bound: { status: 'bounded', maximum_price: '11.48' } }, ...rows.slice(1)])
    const usd = { ...us, source_receipt: { ...synthetic.source_receipt, market: 'US' }, experiment: { ...us.experiment, source: { ...us.experiment.source, market: 'US' } } }
    const usdHtml = render(createElement(StrategyLab, { view: parseStrategyView(usd) }))
    expect(usdHtml).toContain('11.<span class="numeric-fraction">48</span>')
    const belowUS = render(createElement(StrategyLab, { view: parseStrategyView({ ...usd, experiment: { ...usd.experiment, rows: [below, ...rows.slice(1)] } }) })).replace(/<[^>]*>/g, '')
    expect(belowUS).toContain('試案買値上限 0.01未満')
  })

  it('shows the fixed quote and its original terminal prices without turning them into a new quote', () => {
    const rows = [
      { ...first, quote_price: '347.25', usual_terminal_value: '399.6123', recession_terminal_value: '311.4812' },
      dropped,
      unknown,
    ]
    const html = render(createElement(StrategyLab, { view: parseStrategyView({ ...synthetic, experiment: { ...synthetic.experiment, rows } }) }))
    const visible = html.replace(/<[^>]*>/g, '')
    expect(visible).toContain('基準株価 347.25 JPY · 期末試算（通常／悪化） 約400／約311')
    expect(visible).toContain('基準株価 100 JPY · 期末試算（通常／悪化） 115／未確認')
    expect(visible).not.toContain('399.6123')

    const usd = {
      ...synthetic,
      source_receipt: { ...synthetic.source_receipt, market: 'US' },
      experiment: {
        ...synthetic.experiment,
        source: { ...synthetic.experiment.source, market: 'US' },
        rows: [{ ...first, quote_price: '12.543', usual_terminal_value: '15.254444444444444444', recession_terminal_value: '10.4' }, dropped, unknown],
      },
    }
    const usdVisible = render(createElement(StrategyLab, { view: parseStrategyView(usd) })).replace(/<[^>]*>/g, '')
    expect(usdVisible).toContain('基準株価 12.543 USD · 期末試算（通常／悪化） 約15.25／10.4')
  })

  it('distinguishes decidable policy outcomes from rows with both scenario values', () => {
    // The published v15 7544 case has a known non-fit policy verdict despite the missing
    // adverse axis. Preserve its actual economic reason but use a synthetic assessment ID.
    const knownIneligible: StrategyRow = { ...unknown, ticker: '7544', company_name: '株式会社スリーエフ',
      quote_price: '540', usual_label: '契約後CF半分が継続（予想配当受領）',
      usual_terminal_value: '581.96', usual_return: '0.071256822126213950740371478158118237878955725416344',
      recession_unavailable_reason: '中心の2034年後契約条件 a=0.5 に対し景気後退ケースは a=0/1 の条件のみ。契約条件を固定した主たる景気後退ケースを特定できない。',
      baseline_status: 'not_meet', proposal_status: 'not_meet', cohort: 'neither' }
    const experiment = {
      ...synthetic.experiment,
      rows: [first, dropped, knownIneligible],
      counts: { ...synthetic.experiment.counts, neither: 1, unknown: 0 },
      coverage: { ...synthetic.experiment.coverage, paired_decidable: 3 },
    }
    const info = vi.spyOn(infoHint, 'InfoHint')
    try {
      const html = render(createElement(StrategyLab, { view: parseStrategyView({ ...synthetic, experiment }) }))
      const hints = info.mock.calls.filter(([props]) => props.label === '買付条件の比較')
        .map(([props]) => renderToStaticMarkup(createElement('div', null, props.children))).join('')
      expect(html).toContain('条件適合数（両案の適否判定 3/3件）')
      expect(html).toContain('両案の適否を判定できた銘柄の適合数：2件から1件')
      expect(html).toContain('両想定を確認 2/3件（未確認 1件はグラフに含めない）')
      const detailStart = html.indexOf('銘柄別の比較（配当抜き・費用後）')
      expect(detailStart).toBeGreaterThan(-1)
      const summary = html.slice(0, detailStart)
      expect(summary).toMatch(/<details[^>]*><summary[^>]*>両想定を確認 2\/3件（未確認 1件はグラフに含めない）：7544<\/summary>/)
      const href = 'href="/opportunities/jp?ticker=7544&amp;assessment=' + knownIneligible.assessment_id + '"'
      expect(summary).toContain(href)
      expect(summary).toContain(knownIneligible.recession_unavailable_reason)
      expect(html.slice(detailStart)).toContain('両方で非適合 · 1件')
      expect(html.slice(detailStart)).toContain(href)
      expect(html).not.toContain('比較不能 ·')
      expect(html).toContain('変更案 非適合')
      expect(html.match(/data-strategy-point=/g)).toHaveLength(2)
      expect(hints).toContain('通常想定が条件を満たさなければ、景気悪化想定が未確認でも非適合と判定します。')
    } finally { info.mockRestore() }
  })

  it.each([
    ['undetermined', '割安の判断は保留'],
    ['not_supported', '割安の仮説を支持せず'],
  ] as const)('preserves the original %s verdict on a dropped report', (conclusion, label) => {
    const excluded: StrategyRow = { ...dropped, conclusion }
    const experiment = {
      ...synthetic.experiment, rows: [first, excluded, unknown],
      reference: { supported: 1, undetermined: conclusion === 'undetermined' ? 2 : 1, not_supported: conclusion === 'not_supported' ? 1 : 0 },
    }
    const html = render(createElement(StrategyLab, { view: parseStrategyView({ ...synthetic, experiment }) }))
    expect(html).toContain('試案で外れる1件のうち、元の評価で「割安の根拠あり」だったのは0件です。')
    expect(html).toContain('TEST2 · 元の評価：' + label)
    expect(html).not.toContain('TEST2 · 元の評価：割安の根拠あり')
  })

  it('omits the exclusion fact if the proposed condition excludes no reports', () => {
    const retained: StrategyRow = { ...dropped, recession_terminal_value: '95', recession_return: '-0.055', proposal_status: 'meets', cohort: 'both' }
    const experiment = {
      ...synthetic.experiment, rows: [first, retained, unknown],
      counts: { ...synthetic.experiment.counts, both: 2, baseline_only: 0 },
    }
    const html = render(createElement(StrategyLab, { view: parseStrategyView({ ...synthetic, experiment }) }))
    expect(html).not.toContain('試案で外れる')
  })

  it('shows the actual method comparison before the existing threshold trial without mixing their meanings', () => {
    const view = parseStrategyView({ ...synthetic, discovery_comparison: discovery, reviews: { policy: policyReview, discovery: discoveryReview, price_observation: null } })
    const info = vi.spyOn(infoHint, 'InfoHint')
    try {
      const html = render(createElement(StrategyLab, { view }))
      const card = html.slice(html.indexOf('発掘方法の比較'),html.indexOf('買付条件の比較'))
      const hints = info.mock.calls.filter(([props]) => props.label === '発掘方法の比較').map(([props]) => render(createElement('div', null, props.children))).join('')
      expect(card).toContain('年次の営業CFから設備取得を引いた額も探索に使う')
      expect(card).toMatch(/今回の判断<\/p>[\s\S]*試験の発掘方法は調査に残す。[\s\S]*以前の指標で見えない根拠を調べられる例。[\s\S]*年次CF比較を追加/)
      expect(card).toContain('同じ日本株 ')
      expect(card).toContain('120')
      expect(card).toMatch(/年次CF比較を追加<\/dt>[\s\S]*>17<\/span>.*件[\s\S]*うち従来の財務経路なし<\/dt>[\s\S]*>5<\/span>.*件[\s\S]*そのうち主な調査経路変更<\/dt>[\s\S]*>3<\/span>/)
      expect(card).toMatch(/そのうち主な調査経路変更<\/dt>[\s\S]*?別の財務調査 2件・資料確認 1件<\/span><\/dd>/)
      expect(hints).not.toContain('資料の確認')
      expect(hints).toContain('通常の探索 ')
      expect(hints).toContain('非公開化関連の別枠との重複 ')
      expect(hints).toContain('追加した銘柄のうち従来の財務経路がなかったもの、その中で主な調査経路が変わったものを数えます。買付件数や投資成績ではありません。')
      expect(card).toContain('個社の研究例（正式評価ではない）')
      expect(card).toContain('研究用の会社 · 123A')
      expect(card).toContain('従来：主な発掘経路なし')
      expect(card).toContain('変更後：財務の別の根拠から調査')
      expect(card).toContain('報告年次CF（設備取得後）')
      const cashChart = card.match(/<figure[^>]*><figcaption[^>]*>[^<]*調整感応<\/figcaption>[\s\S]*?<\/figure>/)?.[0] ?? ''
      expect(cashChart).toContain('調整後の参考額（前年度）')
      expect(cashChart).toContain('調整後の参考額（当年度）')
      expect(cashChart).toContain('0.<span class="numeric-fraction">80</span>億円')
      expect(cashChart).toContain('width:20%')
      expect(card).toContain('4.<span class="numeric-fraction">00</span>億円')
      expect(card).toContain('1.<span class="numeric-fraction">00</span>億円')
      expect(card).toContain('width:100%')
      expect(card).toContain('width:25%')
      expect(card).toContain(discovery.research_case.interpretation.research_conclusion)
      expect(card).toMatch(/この企業で確かめること<\/p>[\s\S]*来期の回収を確認する。[\s\S]*<details class="type-body"><summary[^>]*>調整の根拠<\/summary>[\s\S]*運転資金の調整例。/)
      expect(card).toMatch(/同じ日本株 [\s\S]*調査の比較<\/p>[\s\S]*今回の判断<\/p>/)
      expect(card).toMatch(/次に確かめること<\/h3>[\s\S]*追加した調査の原典を次回確認する。[\s\S]*年次CF比較を追加/)
      expect(card.split('同じ日本株 ')).toHaveLength(2)
      expect(card).toContain('href="https://disclosure2dl.edinet-fsa.go.jp/searchdocument/pdf/S100ABCD.pdf"')
      expect(card).not.toMatch(/勝率|利益確率|購入する|採用する|href="\/opportunities|opportunity-discovery-v[34]/)
      expect(card).not.toContain(discovery.input_sha256)
      expect(card.split(discoveryReview.next_action)).toHaveLength(2)
      expect(card).not.toContain(discoveryReview.comparison_sha256)
      const unchanged = render(createElement(StrategyLab, { view: parseStrategyView(synthetic) }))
      expect(html.slice(html.indexOf('買付条件の比較')).replace(/:R[0-9a-z]+:/g, '')).toEqual(unchanged.slice(unchanged.indexOf('買付条件の比較')).replace(/:R[0-9a-z]+:/g, ''))
    } finally { info.mockRestore() }
  })

  it.each([
    [-50_000_000, '-0.<span class="numeric-fraction">50</span>億円'],
    [0, '0.<span class="numeric-fraction">00</span>億円'],
  ] as const)('shows prior adjustment %s on the same zero scale instead of omitting it', (prior, amount) => {
    const comparison = {
      ...discovery,
      research_case: {
        ...discovery.research_case,
        interpretation: { ...discovery.research_case.interpretation, prior_year_cash_after_adjustments_yen: prior },
      },
    }
    const html = render(createElement(StrategyDiscoveryCard, { comparison, review: discoveryReview }))
    const chart = html.match(/<figure[^>]*><figcaption[^>]*>[^<]*調整感応<\/figcaption>[\s\S]*?<\/figure>/)?.[0] ?? ''
    expect(chart).toContain('調整後の参考額（前年度）')
    expect(chart).toContain(amount)
    expect(chart.match(/bg-foreground/g) ?? []).toHaveLength(prior < 0 ? 3 : 0)
  })

  it.each([null, undefined, 1.5])('rejects an invalid prior adjustment when a research case is supplied (%s)', prior => {
    const comparison = {
      ...discovery,
      research_case: {
        ...discovery.research_case,
        interpretation: { ...discovery.research_case.interpretation, prior_year_cash_after_adjustments_yen: prior },
      },
    }
    const reviews = { ...synthetic.reviews, discovery: discoveryReview }
    // Undefined is omitted from the actual JSON wire body, not a valid missing amount.
    const wire = JSON.parse(JSON.stringify({ ...synthetic, reviews, discovery_comparison: comparison }))
    expect(() => parseStrategyView(wire)).toThrow('Invalid strategy view')
  })

  it('keeps the three nested discovery measures distinct, explaining the change beside its count', () => {
    const comparison = {
      ...discovery, research_case: null,
      source: { ...discovery.source, population_count: 3690 },
      counts: { reported_cash_added: 289, ordinary_added: 285, nonpublic_event_overlap: 4,
        prior_finance_paths_absent: 11, lane_changed: 6, changed_to_research: 4, changed_to_input_review: 2 },
    }
    const base = { ...synthetic, experiment: null, source_receipt: null, input_seed_sha256: null,
      reviews: { policy: null, discovery: discoveryReview, price_observation: null } }
    const html = render(createElement(StrategyLab, { view: parseStrategyView({ ...base, discovery_comparison: comparison }) }))
    expect(html).toMatch(/年次CF比較を追加<\/dt>[\s\S]*>289<\/span>[\s\S]*うち従来の財務経路なし<\/dt>[\s\S]*>11<\/span>[\s\S]*そのうち主な調査経路変更<\/dt>[\s\S]*>6<\/span>[\s\S]*別の財務調査 4件・資料確認 2件<\/span><\/dd>/)
    expect(html).not.toMatch(/買付推奨|投資成績|研究用の会社/)
    const zero = { ...comparison, counts: { ...comparison.counts, lane_changed: 0, changed_to_research: 0, changed_to_input_review: 0 } }
    const zeroHtml = render(createElement(StrategyLab, { view: parseStrategyView({ ...base, discovery_comparison: zero }) }))
    expect(zeroHtml).toContain('別の財務調査 0件・資料確認 0件')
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
    expect(chart.missingRows).toEqual([unknown])
    expect(chart.usualMinimum).toBe(0.1)
    expect(chart.recessionMinimum).toBe(-0.2)
    expect(chart.limit).toBeGreaterThan(0.30419)
    expect(render(createElement(StrategyScatter, { experiment: { ...experiment, rows: [unknown] } }))).toContain('両方を確認できる銘柄がありません。')
    const noWeakCutoff = { ...experiment, proposal: { ...experiment.proposal, recession_minimum_return: null } }
    expect(render(createElement(StrategyScatter, { experiment: noWeakCutoff }))).not.toContain('data-strategy-threshold="recession"')
  })

  it('counts only plotted rows in each scatter legend group', () => {
    const neutral = {
      ...first, assessment_id: '1'.repeat(64), ticker: 'TEST4',
      usual_terminal_value: '108', usual_return: '0.07353', recession_terminal_value: '90', recession_return: '-0.10538',
      baseline_status: 'not_meet', proposal_status: 'not_meet', cohort: 'neither',
      proposal_entry_bound: { status: 'bounded', maximum_price: '97' },
    } satisfies StrategyRow
    const missingNeutral = {
      ...neutral, assessment_id: '2'.repeat(64), ticker: 'TEST5',
      recession_label: null, recession_terminal_value: null, recession_return: null,
      recession_unavailable_reason: '景気悪化の試算なし',
      proposal_entry_bound: { status: 'unavailable', maximum_price: null },
    } satisfies StrategyRow
    const experiment = {
      ...synthetic.experiment, rows: [first, dropped, neutral, missingNeutral],
      counts: { both: 1, baseline_only: 1, proposal_only: 0, neither: 2, unknown: 0 },
      coverage: { total: 4, usual_bound: 4, recession_bound: 3, paired_decidable: 4 },
    }
    const html = render(createElement(StrategyScatter, { experiment }))
    const legend = html.match(/<figcaption[^>]*>([\s\S]*?)<\/figcaption>/)?.[1]
    expect(legend).toContain('変更後も適合 · 1件')
    expect(legend).toContain('変更で外れた · 1件')
    expect(legend).toContain('両方で非適合 · 1件')
    expect(legend).not.toMatch(/両方で非適合 · 2件|比較不能|変更で追加/)
    expect(legend).toContain('両想定を確認 3/4件（未確認 1件はグラフに含めない）')
    expect(html.match(/data-strategy-point=/g)).toHaveLength(3)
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
      { ...synthetic, reviews: { policy: { ...policyReview, next_action: ' ' }, discovery: null, price_observation: null } },
      { ...synthetic, reviews: { policy: { ...policyReview, comparison_sha256: 'bad' }, discovery: null, price_observation: null } },
      { ...synthetic, reviews: { policy: policyReview, discovery: discoveryReview, price_observation: null } },
      { ...synthetic, discovery_comparison: discovery, reviews: { policy: policyReview, discovery: null, price_observation: null } },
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

  it('shows a distinct historical price observation with a common range and excludes unobserved prices', () => {
    const view = parseStrategyView({
      ...synthetic, published_at: '2031-01-15T00:00:00Z', price_observation: priceObservation,
      discovery_comparison: discovery, reviews: { policy: policyReview, discovery: discoveryReview, price_observation: observationReview },
    })
    const info = vi.spyOn(infoHint, 'InfoHint')
    try {
      const html = render(createElement(StrategyLab, { view }))
      const card = html.slice(html.indexOf('発掘経路のその後の値動き'), html.indexOf('買付条件の比較'))
      const hints = info.mock.calls.filter(([props]) => props.label === '発掘経路のその後の値動き')
        .map(([props]) => render(createElement('div', null, props.children))).join('')
      expect(html.indexOf('発掘方法の比較')).toBeLessThan(html.indexOf('発掘経路のその後の値動き'))
      expect(card).toMatch(/今回の判断<\/p>[\s\S]*調査の入口は残す。[\s\S]*短い価格観測だけで買付の条件は決めない。[\s\S]*価格を観測/)
      expect(card).toContain('年次CF追加前（<time dateTime="2031-01-02">2031-01-02</time>）の調査分類と公開後の株価を比較')
      expect(card).toContain('2031-01-06 寄')
      expect(card).toContain('2031-01-10 終値')
      expect(card).toContain('5取引日')
      expect(card.indexOf('2031-01-06 寄')).toBeLessThan(card.indexOf('今回の判断'))
      expect(card).toContain('株価の変化率（配当・売買費用を含まない）。')
      expect(card.indexOf('株価の変化率（配当・売買費用を含まない）。')).toBeLessThan(card.indexOf('中央50%の範囲'))
      expect(card).toContain('/12件')
      expect(card).toContain('価格未観測 4件')
      expect(card).toContain('66.<span class="numeric-fraction">7</span>%')
      expect(card).toContain('中央50%の範囲')
      expect(card).toContain('3.<span class="numeric-fraction">5</span>%')
      expect(card).toContain('-1.<span class="numeric-fraction">0</span>%')
      expect(card).toContain('12.<span class="numeric-fraction">0</span>%')
      expect(card).toContain('成長を調査')
      expect(card).toContain('財務の別の根拠から調査')
      expect(card).toContain('資料を確認')
      expect(card).toContain('主な発掘経路なし')
      expect(card).toContain('観測 0/2件（分布未観測）')
      expect(card.match(/data-price-observation-range=/g)).toHaveLength(3)
      expect(card).not.toContain('data-price-observation-range="no_current_hypothesis"')
      expect(card.match(/left-1\/2 w-px bg-border-strong/g)).toHaveLength(3)
      expect(card).not.toContain('価格未観測の銘柄は')
      expect(card).toMatch(/次に確かめること<\/h3>[\s\S]*別の期間でも価格と財務を確かめる。[\s\S]*価格を観測/)
      expect(card.split(observationReview.next_action)).toHaveLength(2)
      expect(hints).toContain('途中に原表で取引なしと確認できた日があっても、この二つの価格と期間を通じた株式単位・権利の同一性が確認できれば含めます。')
      expect(hints).toContain('原表の欠落や単位・権利の変化・未確認は分布に含めません。')
      expect(hints).toContain('価格未観測の銘柄は横ばいとみなしません。')
      expect(hints).toContain('期間中に取引なしの日あり 2件')
      expect(hints).toContain('原表で行を確認できない日あり 1件')
      expect(hints).toContain('理由（重複あり）')
      expect(hints).toContain('比較時点だけの 2件は加えていません。')
      expect(hints).toContain('約定・運用損益・現行方式や長期の投資成績・分類の因果効果ではありません。')
      expect(card).not.toContain(priceObservation.input_sha256)
      expect(card).not.toContain(observationReview.comparison_sha256)
      expect(card).not.toMatch(/勝率|売買注文|採用する|href="\/opportunities/)
      const only = parseStrategyView({ ...view, experiment: null, discovery_comparison: null, source_receipt: null, input_seed_sha256: null,
        reviews: { policy: null, discovery: null, price_observation: observationReview } })
      expect(render(createElement(StrategyMap, { view: only }))).toContain('>過去の値動き</span>')
      const onlyHtml = render(createElement(StrategyLab, { view: only }))
      expect(onlyHtml).toContain('発掘経路のその後の値動き')
      expect(onlyHtml).not.toMatch(/まだ公開されていません|買付条件の比較|発掘方法の比較/)
    } finally { info.mockRestore() }
  })

  it('requires a paired observation review and explicitly nullable complete distribution fields', () => {
    const view = { ...synthetic, price_observation: priceObservation, reviews: { policy: policyReview, discovery: null, price_observation: observationReview } }
    for (const change of [
      { ...view, price_observation: undefined },
      { ...view, price_observation: null },
      { ...view, reviews: { ...view.reviews, price_observation: undefined } },
      { ...view, reviews: { ...view.reviews, price_observation: null } },
      { ...view, price_observation: { ...priceObservation, basis: 'adjusted_close' } },
      { ...view, price_observation: { ...priceObservation, dividends_excluded: false } },
      { ...view, price_observation: { ...priceObservation, source: { ...priceObservation.source, outcome_received_through: null } } },
      { ...view, price_observation: { ...priceObservation, groups: [...priceObservation.groups].reverse() } },
      { ...view, price_observation: { ...priceObservation, groups: [{ ...priceObservation.groups[0], p25: null }, ...priceObservation.groups.slice(1)] } },
      { ...view, price_observation: { ...priceObservation, groups: [...priceObservation.groups.slice(0,3), { ...priceObservation.groups[3], median: '0' }] } },
      { ...view, price_observation: { ...priceObservation, coverage: { ...priceObservation.coverage, unresolved: undefined } } },
    ]) expect(() => parseStrategyView(change)).toThrow('Invalid strategy view')
  })

  it('keeps the raw price chart and shows a separate reviewed fee and cash comparison with missing bounds', () => {
    const priceCash = {
      input_sha256: priceObservation.input_sha256,
      assumptions: { cash_annual_return: '0.006', cost: { buy_fraction: '0.003', sell_fraction: '0.003' } },
      period_days: 4, cash_period_return: '0.00006575342465753425', minimum_price_return: '0.006084',
      groups: [
        { lane: 'growth_research', median_cash_excess: '0.027', cash_meets_observed: 2, possible_cash_meets_population_max: 3 },
        { lane: 'alternative_financial_research', median_cash_excess: '-0.006', cash_meets_observed: 1, possible_cash_meets_population_max: 2 },
        { lane: 'input_review', median_cash_excess: '-0.025', cash_meets_observed: 1, possible_cash_meets_population_max: 1 },
        { lane: 'no_current_hypothesis', median_cash_excess: null, cash_meets_observed: 0, possible_cash_meets_population_max: 2 },
      ],
    } satisfies HistoricalPriceCashComparison
    const cashReview = { ...observationReview, comparison_sha256: '08'.repeat(32), conclusion: '固定価格での現金比較も調査材料に残す。' }
    const old = { ...synthetic, published_at: '2031-01-15T00:00:00Z', price_observation: priceObservation,
      reviews: { policy: policyReview, discovery: null, price_observation: observationReview } }
    expect(render(createElement(StrategyLab, { view: parseStrategyView(old) }))).not.toContain('data-historical-price-cash-benchmark')
    const added = { ...old, historical_price_cash_comparison: priceCash, reviews: { ...old.reviews, price_cash: cashReview } }
    const html = render(createElement(StrategyLab, { view: parseStrategyView(added) }))
    expect(html.indexOf('中央50%の範囲')).toBeLessThan(html.indexOf('費用・円現金との差（参考）'))
    expect(html.match(/data-price-observation-range=/g)).toHaveLength(3)
    expect(html).toContain('固定価格での現金比較も調査材料に残す。')
    expect(html).toContain('2/3件')
    expect(html).toContain('全固定母集団の範囲')
    expect(html).toContain('配当・税・実際の約定は含まず、因果効果や今後の勝率ではありません。')
    expect(() => parseStrategyView({ ...added, reviews: old.reviews })).toThrow('Invalid strategy view')
    expect(() => parseStrategyView({ ...added, historical_price_cash_comparison: { ...priceCash, input_sha256: '0'.repeat(64) } })).toThrow('Invalid strategy view')
    expect(() => parseStrategyView({ ...added, historical_price_cash_comparison: { ...priceCash, groups: [
      { ...priceCash.groups[0], possible_cash_meets_population_max: 4 }, ...priceCash.groups.slice(1),
    ] } })).toThrow('Invalid strategy view')
  })

  it('differentiates no publication, authorization failure and read error', () => {
    expect(strategyReadFailure(new UnpublishedViewError(404, 'Not Found'))).toBe('unpublished')
    expect(strategyReadFailure(new ApiError(401, 'Unauthorized'))).toBe('unauthorized')
    expect(strategyReadFailure(new ApiError(404, 'Not Found'))).toBe('error')
    expect(strategyReadFailure(new TypeError('Invalid strategy view'))).toBe('error')
  })
})

describe('world country observation cards, separate from the stress hypothesis', () => {
  function WorldObservationExample({ view }: { view: StrategyView }) {
    return createElement(Fragment, null,
      createElement(WorldMarketObservations, { areaId: 'JP', observation: view.market_observation }),
      createElement(WorldMarketObservations, { areaId: 'US', observation: view.market_observation }))
  }
  const received = '2029-12-31T23:00:00Z'
  const point = (observed_at: string, value: number) => ({ observed_at, value, received_at: received })
  const market = {
    as_of: '2029-12-31', economic_sha256: 'f'.repeat(64),
    household_consumption: null,
    existing_housing_volume: null,
    series: [
      { series_id: 'jp.real_consumption', unit: 'index', points: [point('2029-01-01', 105.5), point('2029-03-01', 106.5)] },
      { series_id: 'jp.policy_rate', unit: 'percent', points: [point('2029-01-30', .727), point('2029-12-23', 1.477)] },
      { series_id: 'jp.10y', unit: 'percent', points: [point('2029-01-30', 2.247), point('2029-12-24', 2.774)] },
      { series_id: 'jp.consumer_confidence', unit: 'pt', points: [] },
      { series_id: 'jp.real_wage_index', unit: 'index', points: [] },
      { series_id: 'jp.unemployment', unit: 'percent', points: [] },
      { series_id: 'us.fed_funds.lower', unit: 'percent', points: [] },
      { series_id: 'us.fed_funds.upper', unit: 'percent', points: [] },
      { series_id: 'us.10y', unit: 'percent', points: [] },
      { series_id: 'credit.us_hy_oas', unit: 'percent', points: [] },
      { series_id: 'credit.us_ccc_oas', unit: 'percent', points: [] },
      { series_id: 'usd_jpy', unit: 'jpy-per-usd', points: [] },
    ],
    housing_starts: {
      unit: 'dwellings',
      latest: { months: [point('2029-09-01', 61826), point('2029-10-01', 64695), point('2029-11-01', 62434)], total_dwellings: 188955 },
      previous_year: { months: [point('2028-09-01', 63570), point('2028-10-01', 71871), point('2028-11-01', 59524)], total_dwellings: 194965 },
      year_on_year_pct: -3.0826045700510396,
    },
    residential_price: { unit: 'nominal_index_2010_100', latest: point('2029-04-01', 149.9458), previous_year: point('2028-04-01', 143.612), year_on_year_pct: 4.4103556805837885 },
    new_long_term_loan_rate: { unit: 'annual_percent', latest: point('2029-10-01', 2.209), previous_year: point('2028-10-01', 1.554), year_on_year_pp: 0.655 },
    us_real_consumption: null,
  } as const

  const activityPoints = [106.58133967231916, 107.64375092781124, 106.53053034521231, 106.87426616717642, 106.28745559551874, 106.21622065715188, 106.52613194219015]
    .map((value, i) => point(`2029-${String(i + 4).padStart(2, '0')}-01`, value))
  const householdPoints = [100.0, 100.2, 97.5, 98.0, 97.6, 95.7, 96.3]
    .map((value, i) => point(`2029-${String(i + 4).padStart(2, '0')}-01`, value))
  const paired = {
    ...market,
    series: [{ ...market.series[0], points: [point('2029-03-01', 105.3542), ...activityPoints] }, ...market.series.slice(1)],
    household_consumption: {
      household: { series_id: 'estat-dashboard-cti-household-real-2025', unit: 'index', points: householdPoints },
      common_base_month: '2029-04-01',
      recent_change: { period_start: '2029-08-01', period_end: '2029-10-01', activity_pct: -0.6287956327586941, household_pct: -2.0629015894487512 },
    },
  }

  const volumePoints = (year: number, values: number[]) => values.map((value, index) => point(`${year}-0${index + 7}-01`, value))
  const volume = {
    source_id: 'mlit-existing-housing-volume', unit: 'index_2010_average_100_seasonally_adjusted',
    published_on: '2029-12-25', received_at: received, source_url: 'https://www.mlit.go.jp/totikensangyo/content/000000001.xlsx',
    body_sha256: 'a'.repeat(64), landing_sha256: 'b'.repeat(64), latest_month: '2029-09-01',
    series: [
      { series_id: 'national_total', latest: volumePoints(2029, [99, 99, 99.9]), previous_year: volumePoints(2028, [100, 100, 100]), year_on_year_pct: -0.7 },
      { series_id: 'national_condominium_ge30', latest: volumePoints(2029, [97, 96, 96.8]), previous_year: volumePoints(2028, [100, 100, 100]), year_on_year_pct: -3.4 },
      { series_id: 'south_kanto_condominium_ge30', latest: volumePoints(2029, [94, 93, 93.8]), previous_year: volumePoints(2028, [100, 100, 100]), year_on_year_pct: -6.4 },
    ],
  }

  const renovationRows = [
    ['estat-renovation-orders-housing-association-remodeling', 2373, 1253],
    ['estat-renovation-orders-housing-association-repair', 253, 183],
    ['estat-renovation-orders-nonhousing-private-remodeling', 19608, 20872],
    ['estat-renovation-orders-nonhousing-private-repair', 3686, 8062],
  ] as const
  const renovation = {
    unit: 'nominal_oku_yen', latest_quarter: '2029-07-01',
    series: renovationRows.map(([series_id, prior, current]) => ({
      series_id, latest: point('2029-07-01', current), previous_year: point('2028-07-01', prior),
      year_on_year_pct: 100 * (current / prior - 1),
    })),
  }
  const onlyRenovation = {
    ...market, series: market.series.map(series => ({ ...series, points: [] })),
    housing_starts: null, residential_price: null, new_long_term_loan_rate: null,
    renovation_orders: renovation,
  }

  const usReceived = '2029-12-30T03:04:48.737544Z'
  const cardReceived = '2029-12-30T03:12:29.051093Z'
  const usQuarter = (observed_at: string, value: number, received_at = usReceived) => ({ observed_at, value, received_at })
  const quarters = ['2028-07-01', '2028-10-01', '2029-01-01', '2029-04-01', '2029-07-01']
  const usCredit = {
    unit: 'percent',
    series: [
      { series_id: 'fred-drblacbs', points: [1.33, 1.34, 1.33, 1.28, 1.27].map((value, index) => usQuarter(quarters[index], value)), year_on_year_pp: -.06 },
      { series_id: 'fred-drcclacbs', points: [2.98, 2.94, 2.91, 2.85, 2.83].map((value, index) => usQuarter(quarters[index], value, cardReceived)), year_on_year_pp: -.15 },
    ],
  }
  const withUsCredit = (credit: unknown) => ({ ...synthetic, market_observation: { ...market, us_bank_delinquency: credit } })

  it('renders a separate US bank credit card with the actual quarter and a one-decimal same-receipt change', () => {
    const view = parseStrategyView(withUsCredit(usCredit))
    const existing = parseStrategyView({ ...synthetic, market_observation: market })
    const info = vi.spyOn(infoHint, 'InfoHint')
    try {
      const html = render(createElement(WorldObservationExample, { view }))
      const hints = info.mock.calls.filter(([props]) => props.label === '米国銀行貸出の延滞')
        .map(([props]) => render(createElement('div', null, props.children))).join('')
      expect(html.indexOf('国内景気の観測')).toBeLessThan(html.indexOf('米国銀行貸出の延滞'))
      expect(html).toContain('2029年7〜9月')
      expect(html).toContain('クレジットカード')
      expect(html).toMatch(/1\.<span class="numeric-fraction">3<\/span>%/)
      expect(html).toMatch(/2\.<span class="numeric-fraction">8<\/span>%/)
      expect(html).toMatch(/-0\.<span class="numeric-fraction">1<\/span>[\s\S]*?ポイント/)
      expect(html).toMatch(/-0\.<span class="numeric-fraction">2<\/span>[\s\S]*?ポイント/)
      expect(html).toContain('2027 Q4')
      expect(html).toContain('2029 Q3')
      expect(hints).toContain('30日以上延滞')
      expect(hints).toContain(usReceived)
      expect(hints).toContain(cardReceived)
      expect(hints).toContain('https://fred.stlouisfed.org/series/DRBLACBS')
      expect(render(createElement(StrategyLab, { view }))).toBe(render(createElement(StrategyLab, { view: existing })))
      expect(render(createElement(WorldObservationExample, { view: existing }))).not.toContain('米国銀行貸出の延滞')
    } finally { info.mockRestore() }
  })

  it('keeps zero, truly missing series, quarter gaps and sub-millisecond receipt differences distinct', () => {
    const revised = '2029-12-30T03:04:48.737545Z'
    const credit = { ...usCredit, series: [
      { ...usCredit.series[0], points: [
        usQuarter('2028-07-01', 1.33), usQuarter('2028-10-01', 1.34),
        usQuarter('2029-04-01', 1.28), usQuarter('2029-07-01', 0, revised),
      ], year_on_year_pp: null },
      { ...usCredit.series[1], points: [], year_on_year_pp: null },
    ] }
    const view = parseStrategyView({ ...withUsCredit(credit), market_observation: { ...onlyRenovation, renovation_orders: null, us_bank_delinquency: credit } })
    const html = render(createElement(WorldObservationExample, { view }))
    expect(html).not.toContain('国内景気の観測')
    expect(html).toContain('米国銀行貸出の延滞')
    expect(html).toContain('未観測')
    expect(html).toMatch(/0\.<span class="numeric-fraction">0<\/span>%/)
    expect(html).not.toContain('前年同期差')
    const chart = html.match(/<svg role="img" aria-label="米国銀行貸出の延滞率の四半期推移"[\s\S]*?<\/svg>/)?.[0]
    expect(chart).toBeDefined()
    const path = chart?.match(/<path d="([^"]+)"/)?.[1]
    expect(path?.match(/M/g)).toHaveLength(3)
    expect(path?.match(/L/g)).toHaveLength(1)
  })

  it('connects consecutive quarters in one confirmed edition without rewriting their original receipts', () => {
    const revised = '2029-12-30T03:04:48.737545Z'
    const [first, second] = usCredit.series
    const confirmed = { ...first, points: [
      usQuarter('2028-07-01', 1.33), usQuarter('2028-10-01', 1.34),
      usQuarter('2029-04-01', 1.28), usQuarter('2029-07-01', 0, revised),
    ], year_on_year_pp: -1.33, collection_checked_at: revised, collection_sha256: 'a'.repeat(64) }
    const credit = { ...usCredit, series: [confirmed, { ...second, points: [], year_on_year_pp: null }] }
    const view = parseStrategyView(withUsCredit(credit))
    expect(view.market_observation?.us_bank_delinquency?.series[0].points).toEqual(confirmed.points)
    const html = render(createElement(WorldObservationExample, { view }))
    expect(html).toContain('前年同期差')
    const chart = html.match(/<svg role="img" aria-label="米国銀行貸出の延滞率の四半期推移"[\s\S]*?<\/svg>/)?.[0]
    const path = chart?.match(/<path d="([^"]+)"/)?.[1]
    expect(path?.match(/M/g)).toHaveLength(2)
    expect(path?.match(/L/g)).toHaveLength(2)
    expect(() => parseStrategyView(withUsCredit({ ...credit, series: [
      { ...confirmed, collection_sha256: undefined }, credit.series[1],
    ] }))).toThrow()
  })

  it('rejects invalid US credit series identity, quarter coordinates, missing comparison evidence and empty observations', () => {
    const [first, second] = usCredit.series
    for (const rows of [
      [second, first],
      [{ ...first, points: [usQuarter('2029-02-01', 1.27)], year_on_year_pp: null }, second],
      [{ ...first, points: [usQuarter('2029-07-01', 101)], year_on_year_pp: null }, second],
      [{ ...first, points: [usQuarter('2029-07-01', 1.27)] }, second],
      [{ ...first, points: [], year_on_year_pp: null }, { ...second, points: [], year_on_year_pp: null }],
    ]) expect(() => parseStrategyView(withUsCredit({ ...usCredit, series: rows }))).toThrow()
  })


  it('shows actual JP demand evidence and separate US funding, credit and FX with company checks', () => {
    const values: Record<string, number> = {
      'jp.consumer_confidence': 34.5,
      'jp.real_wage_index': 99.8,
      'jp.unemployment': 2.5,
      'us.fed_funds.lower': 4.0,
      'us.fed_funds.upper': 4.25,
      'us.10y': 5.04,
      'credit.us_hy_oas': 3.51,
      'credit.us_ccc_oas': 13.35,
      'usd_jpy': 162.53,
    }
    const changed = {
      ...market,
      series: market.series.map(series => values[series.series_id] === undefined ? series : {
        ...series, points: [point(series.series_id === 'usd_jpy' ? '2029-11-28' : '2029-11-01', values[series.series_id])],
      }),
      us_real_consumption: { unit: 'real_billions_2017_usd_saar', collection_checked_at: received, collection_sha256: 'e'.repeat(64), latest: point('2029-11-01', 17037.7), previous_year: point('2028-11-01', 16615.4), year_on_year_pct: 2.541 },
    }
    const view = parseStrategyView({ ...synthetic, market_observation: changed })
    const html = render(createElement(WorldObservationExample, { view }))
    for (const label of ['消費者態度指数', '実質賃金指数', '失業率', '実質個人消費', 'FF目標下限', 'FF目標上限', 'HY全体 OAS', 'CCC以下 OAS', 'USD/JPY', '借換必要額', '受取・支払通貨']) {
      expect(html).toContain(label)
    }
    expect(html).toMatch(/<time[^>]+dateTime="2029-11-28"[^>]*>2029-11-28<\/time>/)
    expect(html).toMatch(/<time[^>]+dateTime="2029-11-01"[^>]*>2029\/11<\/time>/)
    expect(render(createElement(StrategyLab, { view }))).toBe(render(createElement(StrategyLab, { view: synthetic })))
    const incorrect = { ...changed, series: changed.series.map(item => item.series_id === 'usd_jpy' ? { ...item, unit: 'percent' } : item) }
    expect(() => parseStrategyView({ ...synthetic, market_observation: incorrect })).toThrow('Invalid strategy view')
  })

  it('shows one quarter of four named nominal renovation order comparisons using raw amounts', () => {
    const view = parseStrategyView({ ...synthetic, market_observation: onlyRenovation })
    const info = vi.spyOn(infoHint, 'InfoHint')
    try {
      const html = render(createElement(WorldObservationExample, { view }))
      const hints = info.mock.calls.filter(([props]) => props.label === '国内景気の観測')
        .map(([props]) => render(createElement('div', null, props.children))).join('')
      expect(html).toContain('リフォーム・修繕受注額')
      expect(html).toContain('2029年7〜9月')
      expect(html).toContain('前年同期比')
      expect(html).toMatch(/住宅・管理組合：改装・改修<\/dt>[\s\S]*?1,253<\/span>億円[\s\S]*?-47\.<span class="numeric-fraction">2<\/span>%/)
      expect(html).toMatch(/住宅・管理組合：維持・修理<\/dt>[\s\S]*?183<\/span>億円[\s\S]*?-27\.<span class="numeric-fraction">7<\/span>%/)
      expect(html).toMatch(/非住宅・民間企業等：改装・改修<\/dt>[\s\S]*?20,872<\/span>億円[\s\S]*?\+6\.<span class="numeric-fraction">4<\/span>%/)
      expect(html).toMatch(/非住宅・民間企業等：維持・修理<\/dt>[\s\S]*?8,062<\/span>億円[\s\S]*?\+118\.<span class="numeric-fraction">7<\/span>%/)
      expect(hints).toContain('公表増減率と丸めにより異なる場合があります')
      expect(hints).toContain('完成工事高や企業の売上・長期傾向')
      expect(hints).toContain(received)
      const existing = parseStrategyView({ ...synthetic, market_observation: market })
      expect(render(createElement(StrategyLab, { view }))).toBe(render(createElement(StrategyLab, { view: existing })))
      expect(render(createElement(WorldObservationExample, { view: existing }))).not.toContain('リフォーム・修繕受注額')
    } finally { info.mockRestore() }
  })

  it('keeps missing current and prior renovation amounts distinct from zero and rejects mixed quarters', () => {
    const withSeries = (series: unknown[]) => ({ ...synthetic, market_observation: {
      ...onlyRenovation, renovation_orders: { ...renovation, series },
    } })
    const [first, second, ...others] = renovation.series
    const view = parseStrategyView(withSeries([
      { ...first, latest: null, year_on_year_pct: null },
      { ...second, previous_year: point('2028-07-01', 0), year_on_year_pct: null },
      ...others,
    ]))
    const html = render(createElement(WorldObservationExample, { view }))
    expect(html).toMatch(/管理組合：改装・改修<\/dt><dd[^>]*>未観測<\/dd>/)
    expect(html).toMatch(/管理組合：維持・修理<\/dt>[\s\S]*?183<\/span>億円[\s\S]*?未確認/)
    for (const change of [
      { ...first, latest: point('2029-04-01', 1253) },
      { ...first, latest: point('2029-07-01', -1) },
      { ...first, previous_year: point('2028-07-01', 0) },
      { ...first, series_id: second.series_id },
    ]) expect(() => parseStrategyView(withSeries([change, second, ...others]))).toThrow('Invalid strategy view')
  })

  it('compares the three existing-home volume series for one period, apart from prices and starts', () => {
    const view = parseStrategyView({ ...synthetic, market_observation: { ...paired, existing_housing_volume: volume } })
    const info = vi.spyOn(infoHint, 'InfoHint')
    try {
      const html = render(createElement(WorldObservationExample, { view }))
      const hints = info.mock.calls.filter(([props]) => props.label === '国内景気の観測')
        .map(([props]) => render(createElement('div', null, props.children))).join('')
      expect(html.indexOf('住宅着工')).toBeLessThan(html.indexOf('既存住宅取引量'))
      expect(html.indexOf('既存住宅取引量')).toBeLessThan(html.indexOf('住宅価格（全国・名目）'))
      expect(html).toMatch(/既存住宅取引量<\/h3>[\s\S]*?2029\/07<\/time>〜<time dateTime="2029-09-01">09<\/time>[\s\S]*?前年同期比/)
      expect(html).toMatch(/全国・全体<\/dt>[\s\S]*?-0\.<span class="numeric-fraction">7<\/span>%<\/span><\/dd>/)
      expect(html).toMatch(/全国・マンション（30㎡以上）<\/dt>[\s\S]*?-3\.<span class="numeric-fraction">4<\/span>%<\/span><\/dd>/)
      expect(html).toMatch(/南関東圏・マンション（30㎡以上）<\/dt>[\s\S]*?-6\.<span class="numeric-fraction">4<\/span>%<\/span><\/dd>/)
      expect(html.match(/role="img" aria-label="[^"]+の観測推移"/g)).toHaveLength(2)
      expect(hints).toContain('季調指数（2010年平均＝100）')
      expect(hints).toContain('同じ公表版の最新連続3か月平均を前年同期平均と比べます')
      expect(hints).toContain('標本件数・取引価格・前期比ではなく')
      expect(hints).not.toMatch(/-3\.<span class="numeric-fraction">4<\/span>%|-6\.<span class="numeric-fraction">4<\/span>%/)
      expect(hints).toContain('公表 <time dateTime="2029-12-25">2029-12-25</time>')
      expect(hints).toContain(received)
      expect(render(createElement(StrategyLab, { view }))).toBe(render(createElement(StrategyLab, { view: parseStrategyView({ ...synthetic, market_observation: paired }) })))
    } finally { info.mockRestore() }
  })

  it('does not invent missing volume or compare a different month or receipt', () => {
    const changed = (series: unknown[]) => ({ ...volume, series })
    const withVolume = (existing_housing_volume: unknown) => ({ ...synthetic, market_observation: { ...market, existing_housing_volume } })
    const incomplete = changed([{ ...volume.series[0], previous_year: null, year_on_year_pct: null }, ...volume.series.slice(1)])
    const html = render(createElement(WorldObservationExample, { view: parseStrategyView(withVolume(incomplete)) }))
    expect(html).toMatch(/全国・全体<\/dt><dd[^>]*><span>未確認<\/span><\/dd>/)
    expect(html).toMatch(/南関東圏・マンション（30㎡以上）<\/dt>[\s\S]*?-6\.<span class="numeric-fraction">4<\/span>%/)
    const missing = changed([{ ...volume.series[0], latest: null, year_on_year_pct: null }, ...volume.series.slice(1)])
    const regionalOnly = render(createElement(WorldObservationExample, { view: parseStrategyView(withVolume(missing)) }))
    expect(regionalOnly).toContain('既存住宅取引量')
    expect(regionalOnly).toMatch(/全国・全体<\/dt><dd[^>]*><span>未観測<\/span><\/dd>/)
    expect(regionalOnly).toMatch(/既存住宅取引量<\/h3>[\s\S]*?2029\/07<\/time>〜<time dateTime="2029-09-01">09<\/time>/)
    expect(regionalOnly).toContain('全国・マンション（30㎡以上）')
    expect(regionalOnly).toContain('南関東圏・マンション（30㎡以上）')
    const allMissing = changed(volume.series.map(item => ({ ...item, latest: null, year_on_year_pct: null })))
    expect(render(createElement(WorldObservationExample, { view: parseStrategyView(withVolume(allMissing)) }))).not.toContain('既存住宅取引量')
    const regionalUnknown = changed(volume.series.map((item, index) => index === 2
      ? { ...item, previous_year: null, year_on_year_pct: null } : item))
    const partialHtml = render(createElement(WorldObservationExample, { view: parseStrategyView(withVolume(regionalUnknown)) }))
    expect(partialHtml).toMatch(/南関東圏・マンション（30㎡以上）<\/dt><dd[^>]*><span>未確認<\/span><\/dd>/)
    const mixed = changed(volume.series.map((item, index) => index === 0
      ? { ...item, latest: item.previous_year.map(point => ({ ...point, observed_at: point.observed_at.replace('2028', '2029') })), year_on_year_pct: 0 }
      : index === 1 ? { ...item, latest: volumePoints(2029, [101, 101, 101]), year_on_year_pct: 1 } : item))
    const mixedHtml = render(createElement(WorldObservationExample, { view: parseStrategyView(withVolume(mixed)) }))
    expect(mixedHtml).toMatch(/全国・全体<\/dt>[\s\S]*?>0\.<span class="numeric-fraction">0<\/span>%/)
    expect(mixedHtml).toMatch(/全国・マンション（30㎡以上）<\/dt>[\s\S]*?\+1\.<span class="numeric-fraction">0<\/span>%/)
    // A same-edition revision can retain a real zero change, lose a current
    // three-month window, and retain a prior period with a zero denominator.
    const revised = changed([mixed.series[0],
      { ...volume.series[1], latest: null, year_on_year_pct: null },
      { ...volume.series[2], previous_year: volumePoints(2028, [0, 0, 0]), year_on_year_pct: null },
    ])
    const revisedHtml = render(createElement(WorldObservationExample, { view: parseStrategyView(withVolume(revised)) }))
    expect(revisedHtml).toMatch(/全国・全体<\/dt>[\s\S]*?>0\.<span class="numeric-fraction">0<\/span>%/)
    expect(revisedHtml).toMatch(/全国・マンション（30㎡以上）<\/dt><dd[^>]*><span>未観測<\/span><\/dd>/)
    expect(revisedHtml).toMatch(/南関東圏・マンション（30㎡以上）<\/dt><dd[^>]*><span>未確認<\/span><\/dd>/)
    for (const invalid of [
      undefined, { ...volume, unit: 'dwellings' }, { ...volume, source_id: 'other' }, { ...volume, latest_month: '2029-10-01' },
      changed([...volume.series].reverse()),
      changed([{ ...volume.series[0], latest: volume.series[0].latest.slice(1) }, ...volume.series.slice(1)]),
      changed([{ ...volume.series[0], latest: [point('2029-07-01', 99), point('2029-07-01', 99), point('2029-09-01', 99.9)] }, ...volume.series.slice(1)]),
      changed([{ ...volume.series[0], latest: [{ ...volume.series[0].latest[0], received_at: '2029-12-26T01:00:00Z' }, ...volume.series[0].latest.slice(1)] }, ...volume.series.slice(1)]),
      changed([{ ...volume.series[0], previous_year: null }, ...volume.series.slice(1)]),
    ]) expect(() => parseStrategyView(withVolume(invalid))).toThrow('Invalid strategy view')
  })

  it('compares household demand and aggregate activity in the same visual scale and period', () => {
    const view = parseStrategyView({ ...synthetic, market_observation: paired })
    const info = vi.spyOn(infoHint, 'InfoHint')
    try {
      const html = render(createElement(WorldObservationExample, { view }))
      const hints = info.mock.calls.filter(([props]) => props.label === '国内景気の観測')
        .map(([props]) => render(createElement('div', null, props.children))).join('')
      expect(html).toContain('実質消費の動向')
      expect(html).toContain('2029/04</time>＝100（共通起点）')
      expect(html).toContain('2029/08</time>〜<time dateTime="2029-10-01">10</time> 前3か月比')
      expect(html).toContain('世帯消費')
      expect(html).toMatch(/-2\.<span class="numeric-fraction">1<\/span>%/)
      expect(html).toMatch(/-0\.<span class="numeric-fraction">6<\/span>%/)
      expect(html.match(/role="img" aria-label="[^"]+の観測推移"/g)).toHaveLength(2)
      expect(html).toContain('消費活動と世帯消費の共通起点の観測推移')
      expect(html.match(/2029-04-01：100\.0（原指数/g)).toHaveLength(2)
      expect(html).not.toContain('2029-03-01：')
      expect(hints).toContain('総世帯一世帯当たりの実質消費支出・季調値（2025年＝100）')
      expect(hints).toContain('原指数 106.5')
      expect(hints).toContain('原指数 96.3')
      expect(render(createElement(StrategyLab, { view }))).toBe(render(createElement(StrategyLab, { view: synthetic })))
    } finally { info.mockRestore() }
    const missing = { ...paired, household_consumption: { ...paired.household_consumption, household: { ...paired.household_consumption.household,
      points: householdPoints.filter(item => item.observed_at !== '2029-08-01') }, recent_change: null } }
    const html = render(createElement(WorldObservationExample, { view: parseStrategyView({ ...synthetic, market_observation: missing }) }))
    const chart = html.match(/<svg[^>]+aria-label="消費活動と世帯消費の共通起点の観測推移"[^>]*>(.*?)<\/svg>/)?.[1] ?? ''
    const path = chart.match(/<path d="([^"]+)" class="stroke-chart-3 fill-none"/)?.[1] ?? ''
    expect(path.match(/M/g)).toHaveLength(2)
    expect(html).not.toContain('前3か月比')
    for (const household_consumption of [
      { ...paired.household_consumption, common_base_month: '2029-03-01' },
      { ...paired.household_consumption, household: { ...paired.household_consumption.household, unit: 'percent' } },
      undefined,
    ]) expect(() => parseStrategyView({ ...synthetic, market_observation: { ...paired, household_consumption } })).toThrow('Invalid strategy view')
  })

  it('renders observed units/dates, not a scenario score, and leaves fixed lab unchanged', () => {
    const view = parseStrategyView({ ...synthetic, market_observation: market })
    const info = vi.spyOn(infoHint, 'InfoHint')
    try {
      const html = render(createElement(WorldObservationExample, { view }))
      const hints = info.mock.calls.filter(([props]) => props.label === '国内景気の観測')
        .map(([props]) => render(createElement('div', null, props.children))).join('')
      const strategy = render(createElement(StrategyMap, { view }))
      expect(strategy.match(/href="\/world"/g)).toHaveLength(1)
      expect(strategy.indexOf('世界経済の観測を見る')).toBeLessThan(strategy.indexOf('価値と買値を決める'))
      expect(strategy.indexOf('保有と出口を見直す')).toBeLessThan(strategy.indexOf('調査へ進む'))
      expect(strategy).toMatch(/href="\/opportunities\/jp"[^>]*>[\s\S]*?日本株の調査/)
      expect(strategy).toMatch(/href="\/opportunities\/us"[^>]*>[\s\S]*?米国株の調査/)
      expect(strategy).not.toContain('国内景気の観測')
      expect(strategy).not.toContain('米国景気・資金調達の観測')
      expect(html).toMatch(/観測基準日 <time dateTime="2029-12-31">2029-12-31<\/time>/i)
      expect(hints).toContain('観測期間・公表時期は系列ごとに異なり')
      expect(hints).toContain('当時の公表版の再現を意味しません')
      expect(html).toContain('住宅着工')
      expect(html).toContain('直近3か月・全国新設戸数')
      expect(html).toContain('188,955')
      expect(html).toContain('194,965')
      expect(html).not.toContain('62,434')
      expect(html).not.toContain('59,524')
      expect(html).toMatch(/dateTime="2029-09-01">2029\/09<\/time>〜<time dateTime="2029-11-01">11<\/time>/i)
      expect(html).toMatch(/dateTime="2028-09-01">2028\/09<\/time>〜<time dateTime="2028-11-01">11<\/time>/i)
      expect(html).toContain('2029-12-23')
      expect(html).toContain('2029-12-24')
      const rateAxes = html.split('aria-label="短期実効金利と10年国債利回りの観測推移"')[1]?.split('</svg>')[0] ?? ''
      expect(rateAxes).toContain('>0.<tspan class="numeric-fraction">0</tspan>%</text>')
      expect(rateAxes).toContain('>3.<tspan class="numeric-fraction">0</tspan>%</text>')
      expect(rateAxes).toContain('type-numeric')
      expect(rateAxes).toContain('>2029/12</text>')
      const indexAxes = html.split('aria-label="実質消費活動指数の観測推移"')[1]?.split('</svg>')[0] ?? ''
      expect(indexAxes).toContain('>100</text>')
      expect(indexAxes).not.toContain('numeric-fraction')
      expect(html).toMatch(/1\.<span class="numeric-fraction">5<\/span>%/)
      expect(html).toMatch(/2\.<span class="numeric-fraction">8<\/span>%/)
      expect(html).toMatch(/-3\.<span class="numeric-fraction">1<\/span>%/)
      expect(html).not.toMatch(/\+4\.<span class="numeric-fraction">9<\/span>%/)
      expect(html).toContain('住宅価格（全国・名目）')
      expect(html).toContain('2029年4〜6月')
      expect(html).toMatch(/\+4\.<span class="numeric-fraction">4<\/span>%/)
      expect(html).toContain('国内銀行の新規長期貸出')
      expect(html).toContain('2029/10')
      expect(html).toMatch(/2\.<span class="numeric-fraction">2<\/span>%/)
      expect(html).toMatch(/前年同月差 <span[^>]*>\+0\.<span class="numeric-fraction">7<\/span><\/span>ポイント/)
      expect(html.match(/role="img" aria-label="[^"]+の観測推移"/g)).toHaveLength(2)
      expect(hints).toContain('家計調査の消費支出とは異なります')
      expect(hints).toContain('成約価格や中古住宅の取引量ではありません')
      expect(hints).toContain('最後に観測できた月までの連続3か月と前年同期で合計')
      expect(hints).toContain('表示期間中の最終保存受領')
      expect(hints).toContain('誘導目標そのものではありません')
      expect(hints).toContain('最新月は途中までの場合があります')
      expect(hints).toContain('全国・名目・非季調（2010年＝100）の四半期値')
      expect(hints).toContain('公表が遅れるため')
      expect(hints).toContain('東京固有の価格や取引量とは区別')
      expect(hints).toContain('新規実行額による加重平均の年率')
      expect(hints).toContain('個社の借換条件、既存借入の適用金利とは異なり')
      expect(hints).toContain('BIS・住宅価格指数：最新観測の保存受領')
      expect(hints).toContain('日銀・新規長期貸出約定平均金利：最新観測の保存受領')
      expect(render(createElement(StrategyLab, { view }))).toBe(render(createElement(StrategyLab, { view: synthetic })))
    } finally { info.mockRestore() }
  })

  it('distinguishes same-month loan repricing, short/long retained rates and oppositely signed lender surveys', () => {
    // Source-shaped synthetic credit values and earlier JST-safe receipt.
    const creditPoint = (observed_at: string, value: number) => ({ observed_at, value, received_at: '2029-12-31T05:00:00Z' })
    const pairs = [
      ['boj-stock-short-loan-rate', 'annual_percent', '2029-11-01', 1.755, '2028-11-01', .958],
      ['boj-stock-long-loan-rate', 'annual_percent', '2029-10-01', 1.512, '2028-10-01', 1.1],
      ['boj-tankan-sme-funding-position', 'percentage_points', '2029-12-01', 8, '2028-12-01', 8],
      ['boj-tankan-sme-lending-attitude', 'percentage_points', '2029-12-01', 12, '2028-12-01', 12],
      ['fred-drtscilm', 'percentage_points', '2029-10-01', 1.7, '2029-07-01', 0],
    ] as const
    const credit_conditions = {
      series: pairs.map(([series_id, unit, current, v, before, prior]) => ({
        series_id, unit, latest: creditPoint(current, v), comparison: creditPoint(before, prior),
        comparison_months: series_id === 'fred-drtscilm' ? 3 : 12, change_pp: v - prior,
        collection_checked_at: series_id === 'fred-drtscilm' ? '2029-12-31T06:00:00Z' : null,
        collection_sha256: series_id === 'fred-drtscilm' ? 'd'.repeat(64) : null,
      })),
      common_loan_rates: { unit: 'annual_percent', new_long_term: creditPoint('2029-10-01', 2.209),
        stock_long_term: creditPoint('2029-10-01', 1.512), stock_short_term: creditPoint('2029-10-01', 1.666),
        new_minus_stock_long_pp: 2.209 - 1.512 },
    }
    const latestLoan = { ...market.new_long_term_loan_rate, latest: creditPoint('2029-11-01', 2.328) }
    const witness = { ...market, new_long_term_loan_rate: latestLoan, credit_conditions }
    const view = parseStrategyView({ ...synthetic, market_observation: witness })
    const html = render(createElement(WorldObservationExample, { view }))
    expect(html).toContain('国内銀行の貸出残高金利')
    expect(html).toContain('同月比較 · ')
    expect(html).toContain('新規長期−残高長期')
    expect(html).toContain('+0.<span class="numeric-fraction">7</span> pp')
    expect(html).toContain('1.<span class="numeric-fraction">8</span>%')
    expect(html).toContain('1.<span class="numeric-fraction">5</span>%')
    expect(html).toContain('2029/11')
    expect(html).toContain('2029/10')
    expect(html).toContain('資金繰りDI（楽−苦）')
    expect(html).toContain('貸出態度DI（緩い−厳しい）')
    expect(html).toContain('+8.<span class="numeric-fraction">0</span> pp')
    expect(html).toContain('+12.<span class="numeric-fraction">0</span> pp')
    expect(html).toContain('銀行の融資基準厳格化DI')
    expect(html).toContain('+1.<span class="numeric-fraction">7</span> pp')
    expect(html).toContain('前回差')
    expect(render(createElement(StrategyLab, { view }))).toBe(render(createElement(StrategyLab, { view: synthetic })))
    expect(render(createElement(StrategyMap, { view }))).not.toContain('国内銀行の貸出残高金利')
    const invalidRows = [
      { ...credit_conditions.series[0], unit: 'percentage_points' },
      { ...credit_conditions.series[0], comparison: creditPoint('2028-10-01', .958) },
      { ...credit_conditions.series[0], latest: { ...credit_conditions.series[0]!.latest, received_at: '2029-12-31T23:30:00Z' } },
      { ...credit_conditions.series[0], latest: null },
    ]
    for (const row of invalidRows) expect(() => parseStrategyView({ ...synthetic, market_observation: { ...witness,
      credit_conditions: { ...credit_conditions, series: [row, ...credit_conditions.series.slice(1)] },
    }})).toThrow('Invalid strategy view')
    for (const common_loan_rates of [
      { ...credit_conditions.common_loan_rates, stock_long_term: creditPoint('2029-11-01', 1.512) },
      { ...credit_conditions.common_loan_rates, new_minus_stock_long_pp: .816 },
    ]) expect(() => parseStrategyView({ ...synthetic, market_observation: { ...witness, credit_conditions: { ...credit_conditions, common_loan_rates } } })).toThrow('Invalid strategy view')
    const sparse = { ...credit_conditions, common_loan_rates: null, series: credit_conditions.series.map(row =>
      row.series_id === 'boj-stock-short-loan-rate' || row.series_id === 'fred-drtscilm' ? row
        : { ...row, latest: null, comparison: null, change_pp: null }) }
    const sparseHtml = render(createElement(WorldObservationExample, { view: parseStrategyView({ ...synthetic, market_observation: { ...witness, credit_conditions: sparse } }) }))
    expect(sparseHtml).toContain('貸出残高・長期')
    expect(sparseHtml).toContain('未観測')
    expect(sparseHtml).not.toContain('新規長期−残高長期')
    expect(sparseHtml).not.toContain('中小企業の資金調達（日銀短観）')
    expect(sparseHtml).toContain('銀行の融資基準厳格化DI')
  })

  it('shows each country’s native capital goods order growth without comparing different nominal units or filling missing months', () => {
    // Source-shaped synthetic monthly current/prior receipts.
    const orderPoint = (observed_at:string, value:number) => ({ observed_at, value, received_at:'2029-12-31T05:00:00Z',
      checked_at:'2029-12-31T06:00:00Z', adopted_payload_sha256:'e'.repeat(64) })
    const jp = {
      series_id:'jp.machinery_orders', source_id:'estat-machinery-orders-core', unit:'jpy-million',
      latest:orderPoint('2029-10-01',1050), previous_month:orderPoint('2029-09-01',1000), previous_year:orderPoint('2028-10-01',900),
      month_on_month_pct:100*(1050/1000-1), year_on_year_pct:100*(1050/900-1),
    }
    const us = {
      series_id:'us.core_capex_orders', source_id:'fred-neworder', unit:'usd-million',
      latest:orderPoint('2029-11-01',2200), previous_month:orderPoint('2029-10-01',2300), previous_year:orderPoint('2028-11-01',2000),
      month_on_month_pct:100*(2200/2300-1), year_on_year_pct:100*(2200/2000-1),
    }
    const capital_goods_orders = [jp,us]
    const witness = {...market,capital_goods_orders}
    const view = parseStrategyView({...synthetic,market_observation:witness})
    const html = render(createElement(WorldObservationExample,{view}))
    expect(html).toContain('設備投資の先行材料・機械受注')
    expect(html).toContain('民需（船舶・電力を除く）')
    expect(html).toContain('1,050')
    expect(html).toContain('百万円')
    expect(html).toContain('+5.<span class="numeric-fraction">0</span>%')
    expect(html).toContain('+16.<span class="numeric-fraction">7</span>%')
    expect(html).toContain('設備投資の先行材料・資本財受注')
    expect(html).toContain('非国防資本財（航空機を除く）')
    expect(html).toContain('-4.<span class="numeric-fraction">3</span>%')
    expect(html).toContain('+10.<span class="numeric-fraction">0</span>%')
    expect(html).toContain('2,200')
    expect(html).toContain('百万ドル')
    expect(render(createElement(StrategyMap,{view}))).not.toContain('設備投資の先行材料')
    expect(render(createElement(StrategyLab,{view}))).toBe(render(createElement(StrategyLab,{view:synthetic})))
    const sparse = { ...jp, previous_month:null, month_on_month_pct:null }
    expect(render(createElement(WorldObservationExample,{view:parseStrategyView({...synthetic,market_observation:{...witness,capital_goods_orders:[sparse,us]}})}))).toContain('未比較')
    for(const invalid of [
      {...jp,source_id:'fred-neworder'}, {...jp,unit:'usd-million'},
      {...jp,previous_month:orderPoint('2029-08-01',1000)}, {...jp,month_on_month_pct:0},
      {...jp,latest:orderPoint('2029-12-01',1050)}, {...jp,latest:{...jp.latest,adopted_payload_sha256:'invalid'}},
      {...jp,latest:{...jp.latest,checked_at:'2029-12-31T23:30:00Z'}}, {...jp,latest:null},
    ]) expect(()=>parseStrategyView({...synthetic,market_observation:{...witness,capital_goods_orders:[invalid,us]}})).toThrow('Invalid strategy view')
  })

  it('compares official nominal and real wage indices of the same month, and recent real purchasing power only for six actual months', () => {
    const wagePoint = (observed_at:string,value:number)=>({observed_at,value,received_at:'2029-12-31T05:00:00Z'})
    const wages = [98,98,97.8,96.5,97.1,95.6].map((v,index)=>wagePoint('2029-'+String(index+5).padStart(2,'0')+'-01',v))
    const real = wages.at(-1)!
    const nominal = wagePoint('2029-10-01',112.8), nominalPrior=wagePoint('2028-10-01',109.1), realPrior=wagePoint('2028-10-01',95)
    const series = market.series.map(row=>row.series_id==='jp.real_wage_index'?{...row,points:wages}:row)
    const wage_purchasing_power = {
      period_month:'2029-10-01', nominal_latest:nominal, nominal_previous_year:nominalPrior, nominal_yoy_pct:100*(nominal.value/nominalPrior.value-1),
      real_latest:real, real_previous_year:realPrior, real_yoy_pct:100*(real.value/realPrior.value-1),
      recent_real_change:{period_start:'2029-08-01',period_end:'2029-10-01',change_pct:100*((96.5+97.1+95.6)/(98+98+97.8)-1)},
    }
    const witness={...market,series,wage_purchasing_power}
    const view=parseStrategyView({...synthetic,market_observation:witness})
    const html=render(createElement(WorldObservationExample,{view}))
    expect(html).toContain('賃金・購買力')
    expect(html).toContain('名目賃金・前年同月比')
    expect(html).toContain('実質賃金・前年同月比')
    expect(html).toContain('+3.<span class="numeric-fraction">4</span>%')
    expect(html).toContain('+0.<span class="numeric-fraction">6</span>%')
    expect(html).toContain('実質賃金 2029/08〜10 前3か月比')
    expect(html).toContain('-1.<span class="numeric-fraction">6</span>%')
    expect(render(createElement(StrategyMap,{view}))).not.toContain('賃金・購買力')
    expect(render(createElement(StrategyLab,{view}))).toBe(render(createElement(StrategyLab,{view:synthetic})))
    for (const invalid of [
      {...wage_purchasing_power,period_month:'2029-11-01'},
      {...wage_purchasing_power,nominal_previous_year:wagePoint('2028-09-01',109.1)},
      {...wage_purchasing_power,real_latest:{...real,value:99}},
      {...wage_purchasing_power,real_latest:{...real,received_at:'2029-12-31T23:30:00Z'}},
      {...wage_purchasing_power,recent_real_change:{...wage_purchasing_power.recent_real_change,period_start:'2029-07-01'}},
    ]) expect(()=>parseStrategyView({...synthetic,market_observation:{...witness,wage_purchasing_power:invalid}})).toThrow('Invalid strategy view')
    const gapSeries=series.map(row=>row.series_id==='jp.real_wage_index'?{...row,points:wages.filter(row=>row.observed_at!=='2029-07-01')}:row)
    expect(()=>parseStrategyView({...synthetic,market_observation:{...witness,series:gapSeries}})).toThrow('Invalid strategy view')
    const gapView=parseStrategyView({...synthetic,market_observation:{...witness,series:gapSeries,wage_purchasing_power:{...wage_purchasing_power,recent_real_change:null}}})
    expect(render(createElement(WorldObservationExample,{view:gapView}))).not.toContain('前3か月比')
  })

  it('shows US real disposable personal income alongside consumption only with separate complete source receipts and month labels', () => {
    // Source-shaped synthetic BEA/FRED monthly values, not a reconstructed historical or live figure.
    const actual = (observed_at:string,value:number,received_at='2029-12-31T04:00:00Z')=>({observed_at,value,received_at})
    const us_real_consumption = { unit:'real_billions_2017_usd_saar',latest:actual('2029-11-01',103.5),previous_year:actual('2028-11-01',100),
      year_on_year_pct:100*(103.5/100-1),collection_checked_at:'2029-12-31T05:00:00Z',collection_sha256:'a'.repeat(64) }
    const us_real_disposable_income = { unit:'real_billions_2017_usd_saar',latest:actual('2029-11-01',101.5,'2029-12-31T06:00:00Z'),
      previous_year:actual('2028-11-01',100),year_on_year_pct:100*(101.5/100-1),collection_checked_at:'2029-12-31T07:00:00Z',collection_sha256:'b'.repeat(64) }
    const witness={...market,us_real_consumption,us_real_disposable_income}
    const view=parseStrategyView({...synthetic,market_observation:witness})
    const info=vi.spyOn(infoHint,'InfoHint')
    try {
      const html=render(createElement(WorldObservationExample,{view}))
      expect(html).toContain('実質消費・所得')
      expect(html).toContain('同じ観測月')
      expect(html).toContain('実質個人消費')
      expect(html).toContain('実質可処分個人所得')
      expect(html).toContain('+3.<span class="numeric-fraction">5</span>%')
      expect(html).toContain('+1.<span class="numeric-fraction">5</span>%')
      expect(html).toContain('2029/11')
      const hints=info.mock.calls.filter(([props])=>props.label==='米国景気・資金調達の観測').map(([props])=>render(createElement('div',null,props.children))).join('')
      expect(hints).toContain('https://fred.stlouisfed.org/series/PCEC96')
      expect(hints).toContain('https://fred.stlouisfed.org/series/DSPIC96')
      expect(hints).toContain('2029-12-31T05:00:00Z')
      expect(hints).toContain('2029-12-31T07:00:00Z')
      expect(hints).toContain('所得と消費の伸びの差から借入や貯蓄を推定しません')
      const mismatch={...us_real_disposable_income,latest:actual('2029-10-01',101.5),previous_year:actual('2028-10-01',100)}
      const diff=render(createElement(WorldObservationExample,{view:parseStrategyView({...synthetic,market_observation:{...witness,us_real_disposable_income:mismatch}})}))
      expect(diff).toContain('観測月が異なる')
      expect(diff).not.toContain('同じ観測月</span>')
      const only=render(createElement(WorldObservationExample,{view:parseStrategyView({...synthetic,market_observation:{...witness,us_real_consumption:null,us_real_disposable_income:{...us_real_disposable_income,previous_year:null,year_on_year_pct:null}}})}))
      expect(only).toContain('実質可処分個人所得')
      expect(only).toContain('101.<span class="numeric-fraction">5</span>')
      expect(only).toContain('十億ドル・年率')
      expect(only).not.toContain('同じ観測月</span>')
      const old=render(createElement(WorldObservationExample,{view:parseStrategyView({...synthetic,market_observation:{...witness,us_real_disposable_income:undefined}})}))
      expect(old).toContain('実質個人消費')
      expect(old).not.toContain('実質可処分個人所得')
      expect(render(createElement(StrategyMap,{view}))).not.toContain('実質可処分個人所得')
      expect(render(createElement(StrategyLab,{view}))).toBe(render(createElement(StrategyLab,{view:synthetic})))
      for (const invalid of [
        {...us_real_disposable_income,unit:'usd-million'},
        {...us_real_disposable_income,collection_sha256:'invalid'},
        {...us_real_disposable_income,collection_checked_at:'2029-12-31T23:30:00Z'},
        {...us_real_disposable_income,collection_checked_at:'2029-12-31T05:30:00Z'},
        {...us_real_disposable_income,latest:actual('2029-12-01',101.5)},
        {...us_real_disposable_income,previous_year:actual('2028-10-01',100)},
        {...us_real_disposable_income,previous_year:null},
        {...us_real_disposable_income,year_on_year_pct:2},
      ]) expect(()=>parseStrategyView({...synthetic,market_observation:{...witness,us_real_disposable_income:invalid}})).toThrow('Invalid strategy view')
    } finally { info.mockRestore() }
  })

  it('does not invent missing observations and refuses mismatched series units', () => {
    const empty = { ...market, series: market.series.map(series => ({ ...series, points: [] })), housing_starts: null, residential_price: null, new_long_term_loan_rate: null }
    const emptyHtml = render(createElement(WorldObservationExample, { view: parseStrategyView({ ...synthetic, market_observation: empty }) }))
    expect(emptyHtml).not.toContain('国内景気の観測')
    expect(emptyHtml).not.toContain('観測基準日')
    expect(() => parseStrategyView({ ...synthetic, market_observation: { ...market, series: [...market.series].reverse() } })).toThrow('Invalid strategy view')
    for (const changed of [
      { ...market, residential_price: undefined },
      { ...market, new_long_term_loan_rate: undefined },
      { ...market, residential_price: { ...market.residential_price, unit: 'dwellings' } },
      { ...market, new_long_term_loan_rate: { ...market.new_long_term_loan_rate, unit: 'percent' } },
      { ...market, housing_starts: { ...market.housing_starts, latest: { months: market.housing_starts.latest.months.slice(1), total_dwellings: 127129 } } },
      { ...market, housing_starts: { ...market.housing_starts, latest: point('2029-11-01', 188955) } },
    ]) expect(() => parseStrategyView({ ...synthetic, market_observation: changed })).toThrow('Invalid strategy view')
    expect(() => parseStrategyView({ ...synthetic, market_observation: undefined })).toThrow('Invalid strategy view')
    const noPrior = {
      ...empty,
      residential_price: { ...market.residential_price, previous_year: null, year_on_year_pct: null },
      new_long_term_loan_rate: { ...market.new_long_term_loan_rate, previous_year: null, year_on_year_pp: null },
    }
    const html = render(createElement(WorldObservationExample, { view: parseStrategyView({ ...synthetic, market_observation: noPrior }) }))
    expect(html).toContain('住宅価格（全国・名目）')
    expect(html).toMatch(/149\.<span class="numeric-fraction">9<\/span>/)
    expect(html).toContain('国内銀行の新規長期貸出')
    expect(html).not.toContain('前年同月差')
    expect(html).not.toContain('前年同期比')
    expect(html).not.toContain('短期実効金利と10年国債利回りの観測推移')
    const noPriorHousing = { ...empty, housing_starts: { ...market.housing_starts, previous_year: null, year_on_year_pct: null } }
    const onePeriodHtml = render(createElement(WorldObservationExample, { view: parseStrategyView({ ...synthetic, market_observation: noPriorHousing }) }))
    expect(onePeriodHtml).toContain('188,955')
    expect(onePeriodHtml).not.toContain('194,965')
    expect(onePeriodHtml).not.toContain('前年同期比')
  })

  it('refuses the retired v5 wire instead of manufacturing a household comparison', () => {
    const { household_consumption: _, ...previous } = market
    const v5 = { ...synthetic, schema_version: 5, market_observation: previous }
    expect(() => parseStrategyView(v5)).toThrow('Invalid strategy view')
    expect(() => parseStrategyView({ ...v5, market_observation: paired })).toThrow('Invalid strategy view')
    expect(() => parseStrategyView({ ...v5, market_observation: null })).toThrow('Invalid strategy view')
    expect(() => parseStrategyView({ ...v5, schema_version: 8 })).toThrow('Invalid strategy view')
  })

  it('refuses the retired v6 wire instead of manufacturing a transaction observation', () => {
    const { existing_housing_volume: _, ...previous } = paired
    const v6 = { ...synthetic, schema_version: 6, market_observation: previous }
    expect(() => parseStrategyView(v6)).toThrow('Invalid strategy view')
    expect(() => parseStrategyView({ ...v6, market_observation: paired })).toThrow('Invalid strategy view')
    expect(() => parseStrategyView({ ...v6, market_observation: null })).toThrow('Invalid strategy view')
    expect(() => parseStrategyView({ ...v6, market_observation: { ...paired, existing_housing_volume: volume } })).toThrow('Invalid strategy view')
    expect(() => parseStrategyView({ ...v6, schema_version: 8 })).toThrow('Invalid strategy view')
  })

  it('refuses the retired v4 wire instead of manufacturing a period', () => {
    const v4Housing = { unit: 'dwellings', latest: point('2029-11-01', 62434), previous_year: point('2028-11-01', 59524), year_on_year_pct: 4.888784355890063 }
    const v4 = { ...synthetic, schema_version: 4, market_observation: { ...market, housing_starts: v4Housing } }
    expect(() => parseStrategyView(v4)).toThrow('Invalid strategy view')
    expect(() => parseStrategyView({ ...v4, market_observation: market })).toThrow('Invalid strategy view')
    expect(() => parseStrategyView({ ...v4, market_observation: null })).toThrow('Invalid strategy view')
    expect(() => parseStrategyView({ ...v4, schema_version: 8 })).toThrow('Invalid strategy view')
  })

  it('refuses the retired v3 wire instead of manufacturing an observation', () => {
    const { residential_price: _, new_long_term_loan_rate: __, ...previous } = market
    const v3 = { ...synthetic, schema_version: 3, market_observation: previous }
    expect(() => parseStrategyView(v3)).toThrow('Invalid strategy view')
    expect(() => parseStrategyView({ ...v3, market_observation: market })).toThrow('Invalid strategy view')
    expect(() => parseStrategyView({ ...v3, market_observation: null })).toThrow('Invalid strategy view')
    expect(() => parseStrategyView({ ...v3, schema_version: 8 })).toThrow('Invalid strategy view')
  })

  it('refuses the retired v2 wire instead of manufacturing an observation', () => {
    const { market_observation: _, ...old } = { ...synthetic, schema_version: 2 }
    expect(() => parseStrategyView(old)).toThrow('Invalid strategy view')
  })
})

describe('fixed USD shares versus yen cash', () => {
  const row = {
    assessment_id: 'b1'.repeat(32), ticker: 'TESTUSA', company_name: '米国検証会社A', share_class: 'common',
    quote_price: '100', usual_label: '通常例', recession_label: '弱気例', usual_usd_return: '0.09',
    usual_neutral_yen_return: '0.08', usual_stressed_yen_return: '-0.03',
    recession_neutral_yen_return: '-0.13', recession_stressed_yen_return: '-0.22', recession_unavailable_reason: null,
    neutral_cash_meets: true, stressed_cash_meets: false,
    neutral_entry_bound: { status: 'bounded', maximum_price: '107.00' },
    stressed_entry_bound: { status: 'bounded', maximum_price: '96.00' },
  } as const
  const fx = {
    source: { market: 'US', as_of: '2030-01-01', quote_date: '2029-12-28', horizon_end: '2030-12-31', collection_sha256: 'e'.repeat(64), report_count: 2 },
    receipt: { ...synthetic.source_receipt, market: 'US', public_report_count: 3, selected_report_count: 2 },
    input_seed_sha256: 'b2'.repeat(32),
    assumptions: { cost: { buy_fraction: '0.005', sell_fraction: '0.005' }, cash_annual_return: '0.006', reference_jpy_per_usd: '100', fx_cost_jpy_per_usd: '0.5', yen_strengthening_fraction: '0.1' },
    period_days: 364, cash_period_return: '0.00598', neutral_fx_ratio: '0.99', stressed_fx_ratio: '0.89',
    neutral_cash_meets: 2, stressed_cash_meets: 1,
    rows: [row, { ...row, assessment_id: 'b3'.repeat(32), ticker: 'TESTUSB', company_name: null,
      usual_neutral_yen_return: '0.2', usual_stressed_yen_return: '0.07', stressed_cash_meets: true,
      recession_label: null, recession_neutral_yen_return: null, recession_stressed_yen_return: null, recession_unavailable_reason: '弱気の条件は未確認',
    }],
  } satisfies YenCashComparison
  const review = {
    comparison_sha256: 'b4'.repeat(32), conclusion: '円現金との比較は為替に左右される。',
    reason: 'これは固定した中心想定を比較する検証。買付の支持を示さない。', next_action: '事業の反証は別途確認する。',
  } satisfies TrialReview
  const withFx = { ...synthetic, yen_cash_comparison: fx, reviews: { ...synthetic.reviews, yen_cash: review } }

  it('shows only the additional fixed comparison and retains the original policy card', () => {
    const original = render(createElement(StrategyLab, { view: parseStrategyView(synthetic) }))
    expect(original).not.toContain('米国株と円現金の比較')
    const html = render(createElement(StrategyLab, { view: parseStrategyView(withFx) }))
    expect(html).toContain('買付条件の比較')
    expect(html).toContain('米国株と円現金の比較')
    expect(html).toContain('円現金に並ぶか上回る中心想定：2件から1件')
    expect(html).toContain('弱気の条件は未確認')
    expect(html.match(/>円現金以上<\/span>/g)).toHaveLength(3)
    expect(html.match(/>円現金未満<\/span>/g)).toHaveLength(1)
    expect(html).toContain('/opportunities/us?ticker=TESTUSA')
    const map = render(createElement(StrategyMap, { view: parseStrategyView(withFx) }))
    expect(map).toContain('米国株と円現金')
    const only = parseStrategyView({ ...withFx, experiment: null, source_receipt: null, input_seed_sha256: null,
      reviews: { ...withFx.reviews, policy: null } })
    expect(render(createElement(StrategyLab, { view: only }))).not.toContain('改善案はまだ公開されていません')
  })

  it('marks the recorded cash comparison even when rounded returns and ceilings coincide', () => {
    // Fixed synthetic inputs: quote 100.005 USD, 371 days, terminal
    // 102.133092 / 102.133093 straddles cash parity before display rounding.
    const below = {
      ...row, quote_price: '100.005',
      usual_usd_return: '0.0091985097310570129329410064115811059191063509601000',
      usual_neutral_yen_return: '0.0060986248873076057178871269226648351674196991878918',
      usual_stressed_yen_return: '-0.094666231843610625214654279744047461886906603319508',
      recession_neutral_yen_return: '-0.064168454194119350237636230011981235808420727898361',
      recession_stressed_yen_return: '-0.15789577804168515132580296869583179640988571378367',
      neutral_cash_meets: false, stressed_cash_meets: false,
      neutral_entry_bound: { status: 'bounded', maximum_price: '100.00' },
      stressed_entry_bound: { status: 'bounded', maximum_price: '89.98' },
    } as const
    const boundary = {
      ...fx, source: { ...fx.source, horizon_end: '2031-01-07' },
      assumptions: { ...fx.assumptions, cost: { buy_fraction: '0.00595', sell_fraction: '0.00595' },
        reference_jpy_per_usd: '162.53', fx_cost_jpy_per_usd: '0.25' },
      period_days: 371, cash_period_return: '0.0060986301369863013698630136986301369863013698630137',
      neutral_fx_ratio: '0.99692836957857230618012040791251996559773928000983',
      stressed_fx_ratio: '0.89708195109964369087111438751689396731785231600934',
      neutral_cash_meets: 1, stressed_cash_meets: 0,
      rows: [below, { ...below, assessment_id: 'b3'.repeat(32), ticker: 'TESTUSB', company_name: '米国検証会社B',
        usual_usd_return: '0.0091985196122668144638396590533811447506058018834731',
        usual_neutral_yen_return: '0.0060986347381659826218939665264939929360382696255683',
        usual_stressed_yen_return: '-0.094666222979355657232392714752499763948293933949884',
        neutral_cash_meets: true,
      }],
    } satisfies YenCashComparison
    const html = render(createElement(StrategyLab, { view: parseStrategyView({ ...withFx, yen_cash_comparison: boundary }) }))
    expect(html).toContain('円現金に並ぶか上回る中心想定：1件から0件')
    expect(html.match(/円現金以上（期間累計との比較）/g)).toHaveLength(1)
    const rows = html.slice(html.indexOf('銘柄別の円建て収益率')).match(/<li\b[^>]*>[\s\S]*?<\/li>/g) ?? []
    expect(rows).toHaveLength(2)
    const mark = 'class="size-2 shrink-0 rounded-full bg-primary-ink"'
    const space = 'class="size-2 shrink-0"'
    for (const item of rows) {
      const visible = item.replace(/<[^>]*>/g, '')
      expect(visible).toContain('0.6%')
      expect(visible).toContain('-9.5%')
      expect(visible).toContain('中心の参考買値上限 100.00 USD → 89.98 USD')
    }
    const belowHtml = rows[0]!, aboveHtml = rows[1]!
    expect(belowHtml).not.toContain(mark)
    expect(belowHtml.split(space)).toHaveLength(3)
    expect(belowHtml.match(/>円現金未満<\/span>/g)).toHaveLength(2)
    expect(aboveHtml.split(mark)).toHaveLength(2)
    expect(aboveHtml.split(space)).toHaveLength(2)
    expect(aboveHtml.match(/>円現金以上<\/span>/g)).toHaveLength(1)
    expect(aboveHtml.match(/>円現金未満<\/span>/g)).toHaveLength(1)
  })

  it('rejects a result without its independent review or fixed scope', () => {
    for (const invalid of [
      { ...withFx, reviews: synthetic.reviews },
      { ...synthetic, reviews: withFx.reviews },
      { ...withFx, yen_cash_comparison: { ...fx, source: { ...fx.source, market: 'JP' } } },
      { ...withFx, yen_cash_comparison: { ...fx, rows: [row] } },
      { ...withFx, yen_cash_comparison: { ...fx, rows: [{ ...row, recession_label: null }, fx.rows[1]] } },
    ]) expect(() => parseStrategyView(invalid)).toThrow('Invalid strategy view')
  })
})
