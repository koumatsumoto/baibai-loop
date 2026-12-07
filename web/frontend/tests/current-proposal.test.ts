import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { MemoryRouter } from 'react-router'
import { expect, it } from 'vitest'

import type { LatestProposalView, LatestUSProposalView } from '../src/api/types'
import { currentProposalHref } from '../src/lib/current-proposal'
import { reportListSummary } from '../src/lib/proposal-report'
import { CurrentJPProposal } from '../src/pages/LatestJPProposalPage'
import { CurrentUSProposal } from '../src/pages/USProposalPage'
import { buyFixture, newProposalFixture } from './fixtures/proposals'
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
