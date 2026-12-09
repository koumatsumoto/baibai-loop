import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { MemoryRouter } from 'react-router'
import { describe, expect, it, vi } from 'vitest'
import type { SavedPriceValueView, SavedProposalView } from '../src/api/types'
import { CurrentJPProposal } from '../src/pages/LatestJPProposalPage'
import { assessmentFixture, buyFixture, newProposalFixture, unassessedDeferFixture } from './fixtures/proposals'
import { renderProposalItem } from './render-proposal-item'

const finding: SavedPriceValueView = {
  status: 'not_supported_at_quote', acquisition_limit: null,
  observed_quote: { fact_id: 'q', price_yen: '100', as_of: '2026-10-22', observed_at: null, price_basis: 'last_close_unadjusted', source_ids: [] },
  price_compatible_conditions: '価格が織り込む回収の条件。', price_only_condition: { explanation: '同一権利のまま。', ceiling_yen: '75' },
  value_facts: [{ fact_id: 'right', value: '確定した受取の権利', unit: '条項', as_of: '2026-09-15', source_ids: [] }], sources: [],
}

function render(f: SavedPriceValueView | null, openedAt?: string) {
  return renderProposalItem({ ...buyFixture, assessment: { ...assessmentFixture('当時'),price_value_case: f } }, openedAt)
}

describe('評価時の一株の割安と元手の行動', () => {
  it('一覧は行動より先に保存済みの割安判断を表示し、現金残高で判定や表示対象を変えない', () => {
    const noAction = newProposalFixture.items.find(item => item.action === 'no_action')!
    const item = { ...noAction, assessment: {
      ...assessmentFixture('保存時'), price_value_case: { ...finding, status: 'supported_at_quote' as const, price_only_condition: null },
    } }
    const list = (available: string, entry: SavedProposalView['items'][number] = item) => {
      const proposal = { ...newProposalFixture, items: [entry], saved_cash: {
        available_cash_yen: available, inputs_checked_at: newProposalFixture.prepared_at, ledger_as_of: newProposalFixture.prepared_at,
      } }
      const data = { generated_at: proposal.published_at, error: null, status: 'ready', proposal }
      return renderToStaticMarkup(createElement(MemoryRouter, null, createElement(CurrentJPProposal, { data })))
    }
    const html = list('0')
    expect(html).toBe(list('1000000'))
    expect(html).toContain(item.ticker)
    expect(html).toContain('この価格で割安を支持')
    expect(html).toContain('経済的見送り')
    expect(html.indexOf('この価格で割安を支持')).toBeLessThan(html.indexOf('経済的見送り'))
    expect(html).toContain('dateTime="2026-10-22"')
    expect(html).toContain('dateTime="2026-10-26"')
    expect(list('0', { ...buyFixture, assessment: { ...item.assessment, price_value_case: finding } })).toContain('この価格では割安を支持しない')
    expect(list('0', { ...item, assessment: { ...item.assessment, price_value_case: {
      ...finding, status: 'undetermined', observed_quote: null, price_only_condition: null,
    } } })).toContain('価値と価格の比較は未確定')
    for (const missing of [buyFixture, unassessedDeferFixture]) {
      const older = list('0', missing)
      expect(older).toContain('一株の割安判断：記録なし')
      expect(older).not.toContain('この価格で割安を支持')
    }
  })
  it('買いの行動でも元価格は不支持・75円の価格条件待ち。現在値や指値に付け替えない', () => {
    const html = render(finding)
    expect(html).toContain('資金の判断：保存時の提案：値下がりを待つ買付（指値）')
    expect(html).toContain('この価格では支持せず、価格条件を待つ')
    expect(html).toContain('条件上限 75 円／株。注文指値ではありません')
    expect(html).toContain('確定した受取の権利')
    expect(html).toContain('dateTime="2026-10-22"')
    expect(html.indexOf('価格条件を待つ')).toBeLessThan(html.indexOf('data-proposal-details'))
  })
  it('給付権を取得できる最終立会を入金日や現在の保有へ転記しない', () => {
    const known = render({ ...finding, acquisition_limit: { value_fact_id: 'right', last_eligible_trade_date: '2026-10-26' } })
    expect(known).toContain('最後に取得できる立会')
    expect(known).toContain('入金日ではありません')
    const unknown = render({ ...finding, acquisition_limit: { value_fact_id: 'right', last_eligible_trade_date: null } })
    expect(unknown).toContain('未確認')
  })
  it('最終立会を過ぎた価格条件は保存値としてのみ示し、他の時計で推定しない', () => {
    const dated = { ...finding, acquisition_limit: { value_fact_id: 'right', last_eligible_trade_date: '2026-10-26' } }
    expect(render(dated, '2026-10-26T14:59:59Z')).toContain('この価格では支持せず、価格条件を待つ')
    const expired = render(dated, '2026-10-26T15:00:00Z')
    expect(expired).toContain('保存時の判断：この価格では割安を支持しない')
    expect(expired).toContain('現在の買付には使えません')
    expect(expired).toContain('条件上限 75 円／株。注文指値ではありません')
    expect(expired).not.toContain('価格条件を待つ')
    const supported = render({ ...dated, status: 'supported_at_quote', price_only_condition: null }, '2026-10-27T00:00:00+09:00')
    expect(supported).toContain('保存時の判断：この価格で割安を支持')
    expect(supported).toContain('現在の買付には使えません')
    const unknown = { ...dated, acquisition_limit: { value_fact_id: 'right', last_eligible_trade_date: null } }
    for (const withoutDate of [finding, unknown, null]) {
      expect(render(withoutDate, '2026-10-27T00:10:00+09:00')).not.toContain('現在の買付には使えません')
    }
  })
  it('同じ古い配信JSONでも、開いたJST日付に応じて取得権の期限経過を示す', () => {
    const item = { ...buyFixture, assessment: {
      ...assessmentFixture('当時'),
      price_value_case: { ...finding, acquisition_limit: { value_fact_id: 'right', last_eligible_trade_date: '2026-10-26' } },
    } }
    const record = { ...newProposalFixture, items: [item] }
    const data = { generated_at: '2026-10-23T10:00:00+09:00', error: null, status: 'ready', proposal: record }
    const before = JSON.stringify(data)
    const search = new URLSearchParams({ proposal: record.proposal_id, ticker: item.ticker })
    const open = () => renderToStaticMarkup(createElement(MemoryRouter, null, createElement(CurrentJPProposal, { data, search })))
    vi.useFakeTimers({ toFake: ['Date'] })
    try {
      vi.setSystemTime(new Date('2026-10-26T14:59:59Z'))
      expect(open()).toContain('この価格では支持せず、価格条件を待つ')
      vi.setSystemTime(new Date('2026-10-26T15:00:00Z'))
      const expired = open()
      expect(expired).toContain('閲覧日には取得できる最終立会を過ぎています')
      expect(expired).not.toContain('価格条件を待つ')
      expect(expired).toContain('条件上限 75 円／株')
      expect(expired).toContain('2026-10-23 10:00 JST')
      expect(JSON.stringify(data)).toBe(before)
    } finally {
      vi.useRealTimers()
    }
  })
  it('価格待ち・単なる不支持・未解決・旧記録の欠欄・評価自体の不在を取り違えない', () => {
    expect(render({ ...finding, price_only_condition: { explanation:'価格条件あり',ceiling_yen:null } })).toContain('金額の指定なし')
    expect(render({ ...finding, price_only_condition:null })).toContain('この価格では割安を支持しない')
    expect(render({ ...finding, status:'undetermined', observed_quote:null, price_only_condition:null })).toContain('価値と価格の比較は未確定')
    expect(render(null)).toContain('明示的な割安判断がありません')
    expect(renderProposalItem(unassessedDeferFixture)).toContain('確認済みの評価はありません')
  })
})
