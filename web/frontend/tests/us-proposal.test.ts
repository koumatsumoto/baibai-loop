import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { afterEach, expect, it, vi } from 'vitest'

import { ApiError, fetchJson } from '../src/api/client'
import type { LatestUSProposalView, USProposalPerspectiveView, USProposalView } from '../src/api/types'
import { USProposal, USProposalPage } from '../src/pages/USProposalPage'
import { usProposalFixture as fixture } from './fixtures/us-proposal'

const hooks = vi.hoisted(() => ({
  effects: [] as (() => void | (() => void))[],
  params: new URLSearchParams(),
  setState: vi.fn(),
}))
vi.mock('react', async original => ({
  ...await original<typeof import('react')>(),
  useState: (initial: unknown) => [initial, hooks.setState],
  useEffect: (setup: () => void | (() => void)) => { hooks.effects.push(setup) },
}))
vi.mock('react-router', async original => ({
  ...await original<typeof import('react-router')>(),
  useSearchParams: () => [hooks.params],
}))
vi.mock('../src/api/client', async original => ({
  ...await original<typeof import('../src/api/client')>(),
  fetchJson: vi.fn(),
}))

afterEach(() => {
  vi.resetAllMocks()
  vi.unstubAllGlobals()
  hooks.effects = []
  hooks.params = new URLSearchParams()
})

it('renders the same saved ID and SHA, keeps USD price evidence distinct, and has no order controls', () => {
  const html = renderToStaticMarkup(createElement(USProposal, { state: { kind: 'loaded', data: fixture } }))
  expect(html).toContain('GOOGL · XNAS · USD')
  expect(html).toContain('見送り')
  expect(html).toContain('現金に比べ下振れの根拠が薄い。')
  expect(html).toContain('次回決算の確認後に見直す。')
  expect(html).toContain('取引所の無調整終値')
  expect(html).not.toContain('Alpaca SIP経由')
  expect(html).toContain('USD 100.50')
  expect(html).toContain('Alpaca IEXの分割調整済み観測')
  expect(html).toContain('2026-11-27（米東部時間）に19件の観測、USD 90.900〜125.03')
  expect(html).toContain('2027-02-15')
  expect(html).toContain('情報締切（JST）')
  expect(html).toContain('2026-11-29 01:00')
  expect(html).toContain('終値の取得時刻（JST）')
  expect(html).toContain('2026-11-28 03:05')
  expect(html).toContain('正式判断の査読日時（JST）')
  expect(html).toContain('2026-11-29 02:00')
  expect(html).toContain('発行日時（JST）')
  expect(html).toContain('2026-11-29 02:10')
  expect(html).toContain('期間末尾：USD 101.03')
  expect(html).toContain('同期間のUSD現金との比較')
  expect(html).toContain('無利息のUSD現金')
  expect(html).toContain('税・費用・為替')
  expect(html).toContain('USD 105.75')
  expect(html).toContain('分配（権利を得ると仮定）')
  expect(html).toContain('USD 1.25')
  expect(html).toContain('USD +6.50')
  expect(html).toContain('USD -20.50')
  expect(html).toContain('下方ケースは最大損失を示しません。')
  expect(html).toContain('us-proposal-fixture')
  expect(html).toContain('a'.repeat(64))
  expect(html).not.toMatch(/<button|<form|href|JPY/)
})

it('shows the selection day separately from the latest verified valuation session', () => {
  const proposal = { ...fixture.proposal!, screening_session_et: '2026-11-25' }
  const html = renderToStaticMarkup(createElement(USProposal, { state: {
    kind: 'loaded', data: { ...fixture, proposal },
  } }))
  expect(html).toContain('調査候補を選んだ価格日（米東部時間）')
  expect(html).toContain('2026-11-25')
  expect(html).toContain('対象立会日（米東部時間）')
  expect(html).toContain('2026-11-27')
})

it.each([
  { action: 'buy', kind: 'price_conditional_entry', title: '条件付き購入', met: true, ceiling: '100.50' },
  { action: 'buy', kind: 'price_conditional_entry', title: '条件付き購入（保存時の価格条件は未達）', met: false, ceiling: '1E-12' },
  { action: 'price_watch', kind: 'price_conditional_value', title: '価格条件付きの評価（買付判断ではない）', met: true, ceiling: '100.50' },
  { action: 'price_watch', kind: 'price_conditional_value', title: '価格条件付きの評価（買付判断ではない）', met: false, ceiling: '99' },
] as const)('renders $action without an order, met=$met', ({ action, kind, title, met, ceiling }) => {
  const proposal: USProposalView = {
    ...fixture.proposal!,
    action,
    comparison_price: { ...fixture.proposal!.comparison_price!, origin: 'alpaca_sip_daily_close' },
    action_basis: {
      kind,
      valuation_ceiling_usd_per_share: ceiling,
      condition_met_at_recorded_close: met,
    },
    reason: '合成の査読済み判断。',
  }
  const data: LatestUSProposalView = { ...fixture, proposal }
  const html = renderToStaticMarkup(createElement(USProposal, { state: { kind: 'loaded', data } }))
  expect(html).toContain(title + '</h3>')
  expect(html.includes('保有を前提としない一株の評価です。')).toBe(action === 'price_watch')
  expect(html).toContain('合成の査読済み判断。')
  expect(html).toContain(`評価上限：USD ${ceiling} / 株。発注指値ではありません。`)
  expect(html).toContain(met
    ? '保存した終値では価格の条件を満たしています。'
    : '保存した終値は評価上限を上回り、価格の条件は未達です。')
  expect(html).toContain('上記の基準価格1株分のUSD 100.50')
  expect(html).toContain(proposal.draft_sha256)
  expect(html).not.toMatch(/<button|<form|JPY/)
})

it.each([
  { action: 'hold', kind: 'thesis_intact', title: '保有継続', text: '残る見返りが十分という意味ではありません。', comparable: false },
  { action: 'hold', kind: 'sufficient_remaining_reward', title: '保有継続', text: '残る見返りは十分と判断した保有継続案', comparable: true },
  { action: 'sell', kind: 'thesis_invalidated', title: '売却を検討', text: '投資仮説が崩れたと判断した回収案', comparable: false },
  { action: 'sell', kind: 'insufficient_remaining_reward', title: '売却を検討', text: '残る見返りは不十分と判断した回収案', comparable: true },
] as const)('never confuses what $kind means with order readiness or absent price', ({ action, kind, title, text, comparable }) => {
  const proposal: USProposalView = {
    ...fixture.proposal!,
    action,
    action_basis: { kind },
    ...(comparable
      ? { comparison_price: { ...fixture.proposal!.comparison_price!, origin: 'alpaca_sip_daily_close' } }
      : { comparison_price: null, comparison: null, comparison_horizon_et: null }),
  }
  const data: LatestUSProposalView = { ...fixture, proposal }
  const html = renderToStaticMarkup(createElement(USProposal, { state: { kind: 'loaded', data } }))
  expect(html).toContain(title + '</h3>')
  expect(html).toContain(text)
  if (comparable) {
    expect(html).toContain('無利息のUSD現金')
  } else {
    expect(html).toContain('投資仮説に基づく判断で、同期間のUSD現金との比較は含まれていません。')
    expect(html).not.toContain('比較未確定。')
    expect(html).toMatch(/比較の基準価格<\/dt><dd[^>]*>未確認<\/dd>/)
  }
  expect(html.includes('下方ケースは最大損失を示しません。')).toBe(comparable)
  expect(html).not.toMatch(/<button|<form|JPY/)
})

it.each([
  ['hold', 'thesis_intact'],
  ['sell', 'thesis_invalidated'],
] as const)('keeps verified prices and any signed comparison distinct for %s / %s', (action, kind) => {
  const saved = fixture.proposal!
  const render = (proposal: USProposalView) =>
    renderToStaticMarkup(createElement(USProposal, { state: { kind: 'loaded', data: { ...fixture, proposal } } }))
  const withComparison = { ...saved, action, action_basis: { kind } }
  const html = render({ ...withComparison, comparison: null, comparison_horizon_et: null })
  expect(html).toContain('取引所の無調整終値')
  expect(html).toContain('USD 100.50 / 株')
  expect(html).toContain('投資仮説に基づく判断で、同期間のUSD現金との比較は含まれていません。')
  expect(html).not.toContain('比較未確定。')

  const compared = render(withComparison)
  expect(compared).toContain('無利息のUSD現金')
  expect(compared).toContain('USD +6.50')
  expect(compared).not.toContain('比較は含まれていません')
})

it.each([
  { action: 'buy', action_basis: null },
  { action: 'price_watch', action_basis: null },
  { action: 'buy', action_basis: { kind: 'price_conditional_value', valuation_ceiling_usd_per_share: '100', condition_met_at_recorded_close: false } },
  { action: 'price_watch', action_basis: { kind: 'price_conditional_entry', valuation_ceiling_usd_per_share: '100', condition_met_at_recorded_close: false } },
  { action: 'price_watch', action_basis: { kind: 'price_conditional_value', valuation_ceiling_usd_per_share: '100', condition_met_at_recorded_close: false } },
  { action: 'buy', action_basis: { kind: 'price_conditional_entry', valuation_ceiling_usd_per_share: '100', condition_met_at_recorded_close: false } },
  { action: 'hold', action_basis: { kind: 'sufficient_remaining_reward' } },
  { action: 'sell', action_basis: { kind: 'insufficient_remaining_reward' } },
  { action: 'buy', action_basis: { kind: 'price_conditional_entry', valuation_ceiling_usd_per_share: '0E+5', condition_met_at_recorded_close: false } },
  { action: 'buy', action_basis: { kind: 'price_conditional_entry', valuation_ceiling_usd_per_share: '100', condition_met_at_recorded_close: 'true' } },
  { action: 'hold', action_basis: { kind: 'thesis_invalidated' } },
  { action: 'sell', action_basis: { kind: 'sufficient_remaining_reward' } },
  { action: 'defer', action_basis: { kind: 'thesis_intact' } },
  { action: 'sell', action_basis: { kind: 'insufficient_remaining_reward' }, comparison: null, comparison_horizon_et: null },
  { action: 'constructor' },
])('never guesses a different action or basis from malformed serving data %#', changes => {
  const data = { ...fixture, proposal: { ...fixture.proposal!, ...changes } } as LatestUSProposalView
  const html = renderToStaticMarkup(createElement(USProposal, { state: { kind: 'loaded', data } }))
  expect(html).toContain('米国株の判断を読み取れません')
  expect(html).not.toMatch(/条件付き購入|保有継続|売却を検討|判断保留|見送り|価格条件付きの評価/)
})

it('retains the two established outcomes while a saved object has no new action basis', () => {
  const ko: Partial<USProposalView> = {
    ...fixture.proposal!,
    ticker: 'KO',
    venue: 'XNYS',
    action: 'no_action',
    comparison_price: { ...fixture.proposal!.comparison_price!, origin: 'alpaca_sip_daily_close' },
  }
  const aapl: Partial<USProposalView> = {
    ...fixture.proposal!,
    ticker: 'AAPL',
    action: 'defer',
    comparison_price: null,
    comparison: null,
    comparison_horizon_et: null,
  }
  for (const proposal of [ko, aapl]) delete proposal.action_basis
  const html = (proposal: Partial<USProposalView>) => renderToStaticMarkup(createElement(USProposal, {
    state: { kind: 'loaded', data: { ...fixture, proposal: proposal as USProposalView } },
  }))
  expect(html(ko)).toContain('見送り</h3>')
  expect(html(ko)).toContain('Alpaca SIPの無調整日足終値')
  expect(html(ko)).toContain('無利息のUSD現金')
  expect(html(aapl)).toContain('判断保留</h3>')
  expect(html(aapl)).toContain('IEXの観測値では代用していません')
  expect(html(aapl)).not.toContain('価格の条件</h4>')

  const deferredWithClose = html({ ...aapl, comparison_price: fixture.proposal!.comparison_price })
  expect(deferredWithClose).toContain('比較の基準価格は確認済みです。')
  expect(deferredWithClose).not.toContain('下方ケースは最大損失を示しません。')
})

it.each(['no_action', 'defer'] as const)('shows the SIP receipt and its own USD comparison for %s', action => {
  if (fixture.proposal?.comparison == null) throw new Error('test fixture requires saved comparison')
  const received = '2026-11-28T10:05:10.125Z'
  const data: LatestUSProposalView = {
    ...fixture,
    proposal: {
      ...fixture.proposal,
      action,
      comparison_price: { origin: 'alpaca_sip_nasdaq_official_close', price_usd: '100.5000', observed_at: received },
      comparison: {
        ...fixture.proposal.comparison,
        base: {
          terminal_value_usd_per_share: '100.50',
          eligible_distributions_usd_per_share: '1.0E-13',
          difference_from_cash_usd_per_share: '1.0E-13',
        },
        downside: {
          terminal_value_usd_per_share: '80',
          eligible_distributions_usd_per_share: '0E-14',
          difference_from_cash_usd_per_share: '-20.50000000000000',
        },
      },
    },
  }
  const html = renderToStaticMarkup(createElement(USProposal, { state: { kind: 'loaded', data } }))
  expect(html).toMatch(/Nasdaqの無調整公式終値（Alpaca SIP経由）<\/dt><dd[^>]*>USD 100\.5000 \/ 株<\/dd>/)
  expect(html).toContain('終値データの受領時刻（JST）')
  expect(html).toContain(`dateTime="${received}" title="${received}">2026-11-28 19:05`)
  expect(html).toContain('Alpaca IEXの分割調整済み観測')
  expect(html).toContain('期間末尾：USD 101.03')
  expect(html).toContain(action === 'no_action' ? '見送り' : '判断保留')
  expect(html).toContain('上記の基準価格1株分のUSD 100.5000')
  expect(html).toContain('USD +1.0E-13')
  expect(html).toContain('USD 0E-14')
  expect(html).not.toContain('取引所の無調整終値')
  expect(html).not.toContain('終値の取得時刻（JST）')
  expect(html).not.toMatch(/<button|<form|href|JPY/)
})

it.each(['XNAS', 'XNYS', 'XASE', 'ARCX', 'BATS', 'TXSE'] as const)('uses the raw SIP daily close for %s without claiming an exchange official close', venue => {
  if (fixture.proposal === null) throw new Error('test fixture requires a proposal')
  const data: LatestUSProposalView = {
    ...fixture,
    proposal: {
      ...fixture.proposal,
      venue,
      comparison_price: { origin: 'alpaca_sip_daily_close', price_usd: '100.50', observed_at: '2026-11-27T18:33:00Z' },
      iex_band: null,
    },
  }
  const html = renderToStaticMarkup(createElement(USProposal, { state: { kind: 'loaded', data } }))
  expect(html).toContain('見送り')
  expect(html).toContain('Alpaca SIPの無調整日足終値')
  expect(html).toContain('対象立会日（米東部時間）')
  expect(html).toContain('終値データの受領時刻（JST）')
  expect(html).toContain('取引所の公式終値・約定値とは別です。')
  expect(html).toContain('上記の基準価格1株分のUSD 100.50')
  expect(html).not.toContain('取引所の無調整終値')
  expect(html).not.toContain('Nasdaqの無調整公式終値')
  expect(html).not.toContain('Alpaca IEXの分割調整済み観測')
  expect(html).not.toContain('比較未確定')
})

it('distinguishes a published citation from an authored row without one, not from an unrecorded judgment', () => {
  const proposal = fixture.proposal
  if (proposal === null) throw new Error('test fixture requires a proposal')
  const render = (rows: USProposalPerspectiveView[] | null) =>
    renderToStaticMarkup(createElement(USProposal, {
      state: { kind: 'loaded', data: { ...fixture, proposal: { ...proposal, model_perspectives: rows as USProposalPerspectiveView[] } } },
    }))
  const observed_at = '2026-11-28T12:00:00Z'
  const labels = ['合成10-K 損益（対象期末 2025-12-31）', '合成10-Q 損益（対象期末 2026-09-30）']
  const html = render([
    { model: 'company_financials', assessment: 'insufficient', summary: '年次と四半期の損益だけでは現金への転換を判断できない。', sources: labels.map(label => ({ label, observed_at })) },
    { model: 'external_assessment', assessment: 'insufficient', summary: '第三者評価の確認は足りない。', sources: [] },
    { model: 'social_trends', assessment: 'not_applicable', summary: '今回の問いの対象外。', sources: [] },
  ])
  expect(html).toContain('情報不足')
  expect(html).toContain('対象外')
  const citations = (html.match(/<li\b[^>]*>[\s\S]*?<\/li>/g) ?? [])
    .filter(item => labels.some(label => item.includes(label)))
  expect(citations).toHaveLength(2)
  for (const label of labels) {
    expect(citations.find(item => item.includes(label))).toContain(`dateTime="${observed_at}"`)
  }
  expect(html).toContain('反証の全文は掲載していません。')
  expect(html.match(/この観点に掲載された出典はありません。/g)).toHaveLength(2)
  expect(html).not.toContain('観点別の評価が保存されていません')

  const unrecorded = render([])
  expect(unrecorded).toContain('観点別の評価が保存されていません')
  expect(unrecorded).not.toContain('この観点に掲載された出典はありません。')
  expect(unrecorded).toContain('Alpaca IEXの分割調整済み観測')

  const unreadable = render(null)
  expect(unreadable).toContain('この配信データからは観点別の評価を読み取れません')
  expect(unreadable).not.toContain('この観点に掲載された出典はありません。')
})

it('does not copy the IEX price into the official-close slot for a deferred decision', () => {
  if (fixture.proposal === null) throw new Error('test fixture requires a proposal')
  const data: LatestUSProposalView = {
    ...fixture,
    proposal: { ...fixture.proposal, action: 'defer', comparison_price: null, comparison_horizon_et: null, comparison: null, unresolved: ['取引所終値を確認できていない。'] },
  }
  const html = renderToStaticMarkup(createElement(USProposal, { state: { kind: 'loaded', data } }))
  expect(html).toContain('判断保留')
  expect(html).toMatch(/比較の基準価格<\/dt><dd[^>]*>未確認<\/dd>/)
  expect(html).toContain('USD 90.900〜125.03')
  expect(html).toMatch(/<h5[^>]*>調査時点の未確認事項<\/h5>/)
  expect(html).toContain('取引所終値を確認できていない。')
  expect(html).not.toContain('見送り')
  expect(html).not.toContain('USD 100.50')
  expect(html).toContain('比較未確定')
  expect(html).not.toContain('比較は含まれていません')
  expect(html).not.toContain('現金との差')
})

it('keeps the compared numbers and horizon on a deferred report with another limitation', () => {
  if (fixture.proposal?.comparison == null) throw new Error('test fixture requires saved comparison')
  const data: LatestUSProposalView = {
    ...fixture,
    proposal: {
      ...fixture.proposal,
      action: 'defer',
      reason: '事業前提が未確認のため保留。',
      comparison: {
        ...fixture.proposal.comparison,
        base: { ...fixture.proposal.comparison.base, terminal_value_usd_per_share: '105.7500000000001', difference_from_cash_usd_per_share: '6.5000000000001' },
      },
    },
  }
  const html = renderToStaticMarkup(createElement(USProposal, { state: { kind: 'loaded', data } }))
  expect(html).toContain('判断保留')
  expect(html).toContain('事業前提が未確認のため保留。')
  expect(html).toContain('2027-02-15')
  expect(html).toContain('USD 105.7500000000001')
  expect(html).toContain('USD +6.5000000000001')
  expect(html).not.toContain('比較未確定')
})

it('displays the serialized exponent form of small exact values without treating them as zero', () => {
  if (fixture.proposal?.comparison == null) throw new Error('test fixture requires saved comparison')
  const data: LatestUSProposalView = {
    ...fixture,
    proposal: {
      ...fixture.proposal,
      comparison: {
        ...fixture.proposal.comparison,
        base: {
          terminal_value_usd_per_share: '100.50',
          eligible_distributions_usd_per_share: '1.0E-13',
          difference_from_cash_usd_per_share: '1.0E-13',
        },
        downside: { ...fixture.proposal.comparison.downside, eligible_distributions_usd_per_share: '0E-14' },
      },
    },
  }
  const html = renderToStaticMarkup(createElement(USProposal, { state: { kind: 'loaded', data } }))
  expect(html).toContain('USD 1.0E-13')
  expect(html).toContain('USD +1.0E-13')
  expect(html).toContain('USD 0E-14')
  expect(html).not.toContain('比較未確定')
})

it('accepts positive prices with an exponent without hiding zero cash amounts or signed deltas', () => {
  if (fixture.proposal?.comparison == null || fixture.proposal.comparison_price == null) throw new Error('test fixture requires a saved comparison and price')
  const data: LatestUSProposalView = {
    ...fixture,
    proposal: {
      ...fixture.proposal,
      comparison_price: { ...fixture.proposal.comparison_price, price_usd: '1E-12' },
      comparison: {
        ...fixture.proposal.comparison,
        base: { terminal_value_usd_per_share: '1E-12', eligible_distributions_usd_per_share: '0', difference_from_cash_usd_per_share: '0' },
        downside: { terminal_value_usd_per_share: '0', eligible_distributions_usd_per_share: '0E-12', difference_from_cash_usd_per_share: '-1E-12' },
      },
    },
  }
  const html = renderToStaticMarkup(createElement(USProposal, { state: { kind: 'loaded', data } }))
  expect(html).toContain('USD 1E-12')
  expect(html).toContain('USD 0E-12')
  expect(html).toContain('USD +0')
  expect(html).toContain('USD -1E-12')
  expect(html).not.toContain('米国株の判断を読み取れません')
})

it('separates an empty App from pending publication and unavailable reads, without showing source errors', () => {
  const empty = renderToStaticMarkup(createElement(USProposal, {
    state: { kind: 'loaded', data: { ...fixture, status: 'empty', proposal: null } },
  }))
  const pending = renderToStaticMarkup(createElement(USProposal, { state: { kind: 'pending' } }))
  const unavailable = renderToStaticMarkup(createElement(USProposal, {
    state: { kind: 'loaded', data: { ...fixture, status: 'unavailable', error: 'internal storage detail', proposal: null } },
  }))
  const incomplete = renderToStaticMarkup(createElement(USProposal, {
    state: { kind: 'loaded', data: { ...fixture, proposal: null } },
  }))
  expect(empty).toContain('保存済みの米国株の判断はありません')
  expect(pending).toContain('米国株の判断は配信準備中です')
  expect(unavailable).toContain('米国株の判断を読み取れません')
  expect(incomplete).toContain('米国株の判断を読み取れません')
  expect(`${pending}${unavailable}${incomplete}`).not.toContain('保存済みの米国株の判断はありません')
  expect(unavailable).not.toContain('internal storage detail')
})

it.each([
  ['partial root', {}],
  ['other market currency', { ...fixture.proposal, currency: 'JPY' }],
  ['unknown action', { ...fixture.proposal, action: 'buy' }],
  ['missing nested close', { ...fixture.proposal, comparison_price: undefined }],
  ['unknown official origin', { ...fixture.proposal, comparison_price: { ...fixture.proposal?.comparison_price, origin: 'other_feed' } }],
  ['missing official origin', { ...fixture.proposal, comparison_price: { ...fixture.proposal?.comparison_price, origin: undefined } }],
  ['SIP Nasdaq origin with a non-Nasdaq listing', { ...fixture.proposal, venue: 'XNYS', comparison_price: { ...fixture.proposal?.comparison_price, origin: 'alpaca_sip_nasdaq_official_close' } }],
  ['incomplete no-action basis', { ...fixture.proposal, comparison_price: null, comparison_horizon_et: null }],
  ['unusable saved clock', { ...fixture.proposal, published_at: 'unknown' }],
  ['unusable information cutoff', { ...fixture.proposal, cutoff_at: 'unknown' }],
  ['unusable formal review clock', { ...fixture.proposal, reviewed_at: 'unknown' }],
  ['unusable official acquisition time', { ...fixture.proposal, comparison_price: { ...fixture.proposal?.comparison_price, observed_at: 'unknown' } }],
  ['unusable IEX last', { ...fixture.proposal, iex_band: { ...fixture.proposal?.iex_band, last_usd: 101.03 } }],
  ['a zero saved close', { ...fixture.proposal, comparison_price: { ...fixture.proposal?.comparison_price, price_usd: '0E+5' } }],
  ['a negative saved close', { ...fixture.proposal, comparison_price: { ...fixture.proposal?.comparison_price, price_usd: '-1' } }],
  ['a zero IEX low', { ...fixture.proposal, iex_band: { ...fixture.proposal?.iex_band, low_usd: '0' } }],
  ['a negative IEX high', { ...fixture.proposal, iex_band: { ...fixture.proposal?.iex_band, high_usd: '-1.0E-12' } }],
  ['stale absent comparison', { ...fixture.proposal, action: 'defer', comparison: undefined }],
  ['missing horizon with a comparison', { ...fixture.proposal, action: 'defer', comparison_horizon_et: null }],
  ['comparison without its own official close', { ...fixture.proposal, action: 'defer', comparison_price: null }],
  ['unsaved comparison basis', { ...fixture.proposal, comparison: { ...fixture.proposal?.comparison, cash_basis: 'interest_bearing' } }],
  ['broken scenario value', { ...fixture.proposal, comparison: { ...fixture.proposal?.comparison, base: { ...fixture.proposal?.comparison?.base, difference_from_cash_usd_per_share: 'unknown' } } }],
])('treats a ready response with %s as unreadable without inventing a decision', (_label, proposal) => {
  // The authenticated response is still external to the UI; a missing serving field is not a valid value.
  const data = { ...fixture, proposal } as LatestUSProposalView
  const html = renderToStaticMarkup(createElement(USProposal, { state: { kind: 'loaded', data } }))
  expect(html).toContain('米国株の判断を読み取れません')
  expect(html).not.toContain('保存済みの米国株の判断はありません')
  expect(html).not.toContain('GOOGL')
  expect(html).not.toContain('判断保留')
})

it('fetches the one fixed key only with the existing API client and aborts on exit', async () => {
  vi.mocked(fetchJson).mockResolvedValue(fixture)
  expect(renderToStaticMarkup(USProposalPage())).toContain('米国株の判断を読み込んでいます')
  const cleanup = hooks.effects[0]?.()
  expect(fetchJson).toHaveBeenCalledExactlyOnceWith('/api/us-proposal/latest', { signal: expect.any(AbortSignal) })
  await Promise.resolve()
  expect(hooks.setState).toHaveBeenCalledExactlyOnceWith({ kind: 'loaded', data: fixture })
  cleanup?.()
  expect(vi.mocked(fetchJson).mock.calls[0]?.[1]?.signal?.aborted).toBe(true)
})

it.each([[404, 'pending'], [500, 'unavailable']])('classifies an HTTP %s without falling back to Japan', async (status, kind) => {
  vi.mocked(fetchJson).mockRejectedValue(new ApiError(status, 'internal detail'))
  USProposalPage()
  const cleanup = hooks.effects[0]?.()
  await Promise.resolve()
  await Promise.resolve()
  expect(hooks.setState).toHaveBeenCalledExactlyOnceWith({ kind })
  expect(fetchJson).toHaveBeenCalledExactlyOnceWith('/api/us-proposal/latest', { signal: expect.any(AbortSignal) })
  cleanup?.()
})

it('starts the requested exact report at its summary', () => {
  const scrollTo = vi.fn()
  vi.stubGlobal('window', { scrollTo })
  hooks.params = new URLSearchParams({ proposal: 'us-proposal-fixture', ticker: 'GOOGL' })
  USProposalPage()
  hooks.effects[1]?.()
  expect(scrollTo).toHaveBeenCalledExactlyOnceWith(0, 0)
})
