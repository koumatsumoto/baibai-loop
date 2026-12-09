import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { MemoryRouter } from 'react-router'
import { expect, it } from 'vitest'

import type { LatestProposalView, LatestUSProposalView } from '../src/api/types'
import { currentProposalHref } from '../src/lib/current-proposal'
import { reportListSummary } from '../src/lib/proposal-report'
import { CurrentJPProposal } from '../src/pages/LatestJPProposalPage'
import { CurrentUSProposal } from '../src/pages/USProposalPage'
import { buyFixture, newProposalFixture, partialBuyFixture, reviewedDeferFixture, unassessedDeferFixture } from './fixtures/proposals'
import { usProposalFixture } from './fixtures/us-proposal'

const jp: LatestProposalView = {
  generated_at: '2026-11-20T00:00:00Z', status: 'ready', error: null, proposal: newProposalFixture,
}
const renderJP = (data: unknown, search = '') => renderToStaticMarkup(createElement(MemoryRouter, null,
  createElement(CurrentJPProposal, { data, search: new URLSearchParams(search) }),
))
const renderUS = (data: LatestUSProposalView, search = '') => renderToStaticMarkup(createElement(MemoryRouter, null,
  createElement(CurrentUSProposal, { state: { kind: 'loaded', data }, search: new URLSearchParams(search) }),
))

it('offers every current JP item by exact report link and keeps the matching report and saved terms', () => {
  const list = renderJP(jp)
  const items = newProposalFixture.items
  expect(items.length).toBeGreaterThan(1)
  for (const item of items) {
    const url = currentProposalHref('/proposal', newProposalFixture.proposal_id, item.ticker)
    expect(list).toContain(url.replace('&', '&amp;'))
    expect(renderJP(jp, url.split('?')[1])).toContain(item.rationale)
  }
  expect(list).toContain('表示データ生成')
  expect(list).not.toContain('過去のレポート')
})

it('shows the signed JP buy size and notional with its limit, without inferring them for an advisory', () => {
  const terms = buyFixture.terms!
  const summary = `${terms.limit_price_yen} 円 × ${terms.quantity} 株（想定元本 ${terms.notional_yen} 円・手数料別）`
  const advisory = { ...partialBuyFixture, economic_decision: 'price_conditional_allocation' as const, terms_unavailable_reasons: [] }
  for (const item of [buyFixture, advisory]) {
    const proposal = { ...newProposalFixture, items: [item] }
    const data = { ...jp, proposal }
    const query = new URLSearchParams({ proposal: proposal.proposal_id, ticker: item.ticker }).toString()
    for (const visible of [renderJP(data), renderJP(data, query).split('data-proposal-details')[0]]) {
      expect(visible).toContain(item.rationale)
      if (item.terms) expect(visible).toContain(summary)
      else {
        expect(visible).toContain('価格条件付きの買付方針')
        expect(visible).not.toContain('想定元本')
      }
    }
  }
})

it('does not repeat signed quantity when a long reason is left in full on the JP detail page', () => {
  const item = { ...buyFixture, rationale: 'この条件で価格と企業価値を比較する。'.repeat(8) + 'ただし最新開示で前提が変われば再確認する。' }
  const proposal = { ...newProposalFixture, headline: item.rationale, items: [item] }
  const data = { ...jp, proposal }
  const list = renderJP(data)
  expect(list.match(/100\s*株/g)).toHaveLength(1)
  expect(list).not.toContain(item.rationale)
  const query = new URLSearchParams({ proposal: proposal.proposal_id, ticker: item.ticker }).toString()
  expect(renderJP(data, query)).toContain(item.rationale)
})

it('distinguishes unfinished JP research from reviewed decisions in both the listing and detail badge', () => {
  const unfinished = unassessedDeferFixture
  const reviewed = reviewedDeferFixture
  const noAction = newProposalFixture.items.find(item => item.action === 'no_action')!
  const proposal = { ...newProposalFixture, items: [noAction, reviewed, unfinished] }
  const data = { ...jp, proposal }
  const list = renderJP(data)
  expect(list).toContain('>調査未完了（判断保留）<')
  expect(list).toContain('>判断保留<')
  expect(list).toContain(unfinished.unfinished!.reason)
  expect(list).toContain(reviewed.rationale)
  expect(list.match(/経済的見送り/g)).toHaveLength(1)
  for (const [item, badge] of [
    [unfinished, '調査未完了（判断保留） · defer'],
    [reviewed, '資金の判断：判断保留 · defer'],
    [noAction, '資金の判断：経済的見送り · no_action'],
  ] as const) {
    const detail = renderJP(data, new URLSearchParams({ proposal: proposal.proposal_id, ticker: item.ticker }).toString())
    expect(detail.split('data-proposal-details')[0]).toContain(`>${badge}<`)
    expect(detail).toContain(item.unfinished?.reason ?? item.rationale)
  }
})

it('shows a JP no_action report with saved reconsideration conditions before the closed details', () => {
  const item = newProposalFixture.items.find(item => item.action === 'no_action')!
  const detail = renderJP(jp, new URLSearchParams({ proposal: newProposalFixture.proposal_id, ticker: item.ticker }).toString())
  const rationale = detail.indexOf(item.rationale)
  const conditions = detail.indexOf('>再確認条件<')
  const appendix = detail.indexOf('data-proposal-details')
  expect(rationale).toBeGreaterThan(-1)
  expect(conditions).toBeGreaterThan(rationale)
  expect(conditions).toBeLessThan(appendix)
  const savedCondition = item.review_conditions[0]
  expect(detail.slice(conditions, appendix)).toContain(savedCondition)
  expect(detail.split(savedCondition)).toHaveLength(2)
  expect(detail).not.toMatch(/<details[^>]*\bopen(?:=|\s|>)/)
  expect(renderJP(jp)).not.toContain(savedCondition)
})

it.each([reviewedDeferFixture, unassessedDeferFixture])('shows the signed JP defer resume condition for $ticker before closed details', (item) => {
  const detail = renderJP(jp, new URLSearchParams({ proposal: newProposalFixture.proposal_id, ticker: item.ticker }).toString())
  const rationale = detail.indexOf(item.rationale)
  const resume = detail.indexOf('>再開条件<')
  const appendix = detail.indexOf('data-proposal-details')
  expect(rationale).toBeGreaterThan(-1)
  expect(resume).toBeGreaterThan(rationale)
  expect(resume).toBeLessThan(appendix)
  expect(detail.slice(resume, appendix)).toContain(item.resume_conditions[0])
  expect(detail.split(item.resume_conditions[0])).toHaveLength(2)
  expect(detail.slice(0, appendix)).not.toContain('>再確認条件<')
  expect(detail.slice(appendix)).toContain('>再確認条件<')
  expect(detail.slice(appendix)).toContain(item.review_conditions[0])
  expect(detail).not.toMatch(/<details[^>]*\bopen(?:=|\s|>)/)
})

it('does not replace unfinished JP research with an overall headline, even for a single item', () => {
  const original = unassessedDeferFixture
  const reason = '一次資料の照合が終わっていない。'.repeat(10) + '最後の確認事項。'
  const item = { ...original, unfinished: { ...original.unfinished!, reason } }
  const proposal = { ...newProposalFixture, items: [item], headline: '全体の比較に関する保存見出し。' }
  const view = { ...jp, proposal }
  const list = renderJP(view)
  expect(list).toContain('理由は個別レポートで確認できます。')
  expect(list).not.toContain('一次資料の照合が終わっていない。')
  expect(list).not.toContain(proposal.headline)
  const detail = renderJP(view, new URLSearchParams({ proposal: proposal.proposal_id, ticker: item.ticker }).toString())
  expect(detail).toContain(reason)
})

it('offers the saved US close and comparison without requiring any history data', () => {
  const saved = usProposalFixture.proposal!
  const url = currentProposalHref('/us-proposal', saved.proposal_id, saved.ticker)
  const list = renderUS(usProposalFixture)
  expect(list).toContain(url.replace('&', '&amp;'))
  expect(list.match(/GOOGL · XNAS · USD/g)).toHaveLength(1)
  const detail = renderUS(usProposalFixture, url.split('?')[1])
  expect(detail).toContain(saved.reason)
  expect(detail).toContain('同期間のUSD現金との比較')
  expect(detail).toContain(saved.draft_sha256)
  expect(detail).not.toMatch(/<form|<button/)
})

it.each(['retired', 'mismatch', 'duplicate'])('does not substitute the current decision for a %s URL', (kind) => {
  const item = newProposalFixture.items[0]
  const us = usProposalFixture.proposal!
  for (const [render, data, id, ticker, reason] of [
    [renderJP, jp, newProposalFixture.proposal_id, item.ticker, item.rationale],
    [renderUS, usProposalFixture, us.proposal_id, us.ticker, us.reason],
  ] as const) {
    const query = new URLSearchParams({ proposal: kind === 'retired' ? 'old' : id, ticker: kind === 'mismatch' ? '0000' : ticker })
    if (kind === 'duplicate') query.append('ticker', ticker)
    const html = render(data as LatestUSProposalView, query.toString())
    expect(html).toContain('レポートを表示できません')
    expect(html).not.toContain(reason)
  }
})

it('does not confuse an explicitly absent decision with a missing or malformed payload', () => {
  expect(renderJP({ ...jp, status: 'empty', proposal: null })).toContain('保存済みレポートはありません')
  expect(renderJP({ ...jp, status: 'empty' })).toContain('日本株の売買提案を読み取れません')
  expect(renderUS({ ...usProposalFixture, status: 'empty', proposal: null })).toContain('保存済みの米国株の判断はありません')
  expect(renderUS({ ...usProposalFixture, status: 'unavailable', proposal: null, error: '確認できません' })).toContain('米国株の判断を読み取れません')
})

it('keeps a material late caveat in detail, instead of truncating it into a misleading summary', () => {
  const item = { ...buyFixture, rationale: '妥当性を検討。'.repeat(20) + 'ただし、追加確認を要する。' }
  const proposal = { ...newProposalFixture, items: [item] }
  const rendered = renderJP({ ...jp, proposal }, new URLSearchParams({ proposal: proposal.proposal_id, ticker: item.ticker }).toString())
  expect(reportListSummary({ proposal, item })).not.toContain('妥当性を検討')
  expect(rendered).toContain(item.rationale)
  expect(currentProposalHref('/proposal', 'example/one', 'JP:1234')).toBe('/proposal?proposal=example%2Fone&ticker=JP%3A1234')
})

it('distinguishes the saved cash comparison from a long authored reason or a missing decision', () => {
  const saved = usProposalFixture.proposal!
  const reason = '条件を会社資料と照合した。'.repeat(20) + 'ただし次の開示で判断が変わる。'
  const view = { ...usProposalFixture, proposal: { ...saved, reason } }
  const list = renderUS(view)
  expect(list).toContain('見送り')
  expect(list).toContain('2027-02-15までの試算。無利息のUSD現金との差（1株当たり、税・費用・為替を除く）：基本 +6.50 USD、下方 -20.50 USD。')
  expect(list).not.toContain('条件を会社資料と照合した。')
  expect(renderUS(view, new URLSearchParams({ proposal: saved.proposal_id, ticker: saved.ticker }).toString())).toContain(reason)

  // Even when a comparison is present, it is not the reason for an unresolved judgment.
  const wait = renderUS({ ...view, proposal: { ...view.proposal, action: 'defer' } })
  expect(wait).toContain('判断保留')
  expect(wait).toContain('見直し条件：' + saved.revisit_when)
  expect(wait).not.toContain('基本 +6.50 USD')
  expect(renderUS(usProposalFixture)).toContain(saved.reason)
})

it.each([
  ['price_watch', 'price_conditional_value', '価格条件付きの評価', '99.00', false],
  ['price_watch', 'price_conditional_value', '価格条件付きの評価', '100.50', true],
  ['buy', 'price_conditional_entry', '条件付き購入', '99.00', false],
  ['buy', 'price_conditional_entry', '条件付き購入', '100.50', true],
] as const)('shows the saved per-share ceiling for %s in the list, met=%s', (action, kind, label, ceiling, met) => {
  const saved = usProposalFixture.proposal!
  const proposal = {
    ...saved, action, action_basis: { kind, valuation_ceiling_usd_per_share: ceiling, condition_met_at_recorded_close: met },
    comparison_price: { ...saved.comparison_price!, origin: 'alpaca_sip_daily_close' as const },
    reason: '営業利益の回復と価格の妥当性は別に確認する。'.repeat(10),
  }
  const list = renderUS({ ...usProposalFixture, proposal })
  expect(list).toContain(label)
  expect(list).toContain(`評価上限：USD ${ceiling} / 株（発注指値ではありません）。`)
  expect(list).toContain(met ? '保存時の終値で価格条件を満たす' : '保存時の終値では価格条件は未達')
  expect(list).toContain('基本 +6.50 USD')
  expect(list.indexOf('評価上限：')).toBeLessThan(list.indexOf('基本 +6.50 USD'))
  expect(list).not.toMatch(/<button|<form/)
})
