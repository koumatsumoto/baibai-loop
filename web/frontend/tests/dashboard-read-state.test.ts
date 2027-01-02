import { createElement, type ComponentProps, type MouseEvent } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { createMemoryRouter, MemoryRouter } from 'react-router'
import { afterEach, describe, expect, it, vi } from 'vitest'

import { setViewPassword, subscribeAuthRequired } from '../src/api/auth'
import { ApiError, fetchJson, UnpublishedViewError } from '../src/api/client'
import { parseExecutions } from '../src/api/executions'
import { PortfolioReadScope, type useDashboard } from '../src/api/use-dashboard'
import { dashboardDates } from '../src/api/system-dates'
import type { DashboardView } from '../src/api/types'
import { TooltipProvider } from '../src/components/ui/tooltip'
import * as infoHint from '../src/components/InfoHint'
import { DashboardPage } from '../src/pages/DashboardPage'
import { ExecutionHistoryPage } from '../src/pages/ExecutionHistoryPage'
import { ExecutionHistoryCard } from '../src/components/ExecutionHistoryCard'
import { shouldStartAtTop } from '../src/lib/nav'

type ReadState = Omit<ReturnType<typeof useDashboard>, 'refresh'>

const hooks = vi.hoisted(() => ({
  setDisplayed: vi.fn(),
  state: undefined as ReadState | undefined,
  effect: null as null | (() => void | (() => void)),
  inScope: false,
  owner: { current: null as unknown },
  refresh: null as null | (() => void),
  cleanup: null as null | (() => void),
}))
vi.mock('react', async original => {
  const real = await original<typeof import('react')>()
  return {
    ...real,
    useState: (initial: unknown) => {
      if (!hooks.inScope) return real.useState(initial)
      hooks.state ??= initial as ReadState
      return [hooks.state, (next: ReadState | ((previous: ReadState) => ReadState)) => {
        hooks.state = typeof next === 'function' ? next(hooks.state!) : next
      }]
    },
    useEffect: (setup: () => void | (() => void), deps?: readonly unknown[]) => {
      if (hooks.inScope) hooks.effect = setup
      else real.useEffect(setup, deps)
    },
    useRef: (initial: unknown) => hooks.inScope ? hooks.owner : real.useRef(initial),
    useCallback: (callback: (...args: never[]) => unknown, deps: readonly unknown[]) => hooks.inScope ? callback : real.useCallback(callback, deps),
  }
})
vi.mock('../src/api/client', async original => ({ ...await original<typeof import('../src/api/client')>(), fetchJson: vi.fn() }))
vi.mock('../src/components/ui/button', async original => {
  const real = await original<typeof import('../src/components/ui/button')>()
  return {
    ...real,
    Button: (props: ComponentProps<typeof real.Button>) => {
      if (props['aria-label'] === '資産データを更新') {
        hooks.refresh = () => props.onClick?.({} as MouseEvent<HTMLButtonElement>)
      }
      return createElement(real.Button, props)
    },
  }
})

// Separate DOM-role assertions from the visually styled text.
function renderedText(html: string): string {
  return html.replace(/<[^>]+>/g, '')
}

function dashboard(): DashboardView {
  return {
    generated_at: '2026-10-16T09:00:00+09:00', ledger_exists: true,
    ledger_error: null, ledger_as_of: null, valuation_error: null,
    holding_quantity_unresolved: false, valuation_as_of: null,
    total_capital_yen: null, available_cash_yen: null, reserved_cash_yen: null,
    holdings_market_value_yen: null, deployed_cost_yen: null,
    unrealized_pnl_yen: null, unrealized_pnl_pct: null,
    realized_gross_pnl_yen: null, cash_pct: null, reserved_pct: null, deployed_pct: null,
    holdings: [], reservations: [], warnings: [], executions: [],
  }
}
const pendingBuy: DashboardView['reservations'][number] = {
  reservation_id: 'reservation-8929-pending', side: 'buy', ticker: '8929', company_name: null, sector: '不動産業',
  remaining_quantity: 100, price_guard_yen: '1190', reserved_yen: 119_000,
  expires_at: '2026-07-31T15:30:00+09:00', expiry_label: '2026-07-31', route_label: null,
}

function render(Page = DashboardPage): string {
  hooks.inScope = true
  const scope = PortfolioReadScope({ setDisplayed: hooks.setDisplayed, children: createElement(Page) })
  hooks.inScope = false
  hooks.refresh = null
  return renderToStaticMarkup(createElement(TooltipProvider, null,
    createElement(MemoryRouter, null, scope),
  ))
}
function showDashboard(data: DashboardView) {
  hooks.state = { data, executions: parseExecutions(data.executions), error: null, pending: false }
}

// Exercise the page's actual read effect and rerender with the settled state.
async function settleRead() {
  await vi.waitFor(() => expect(hooks.state?.pending).toBe(false))
}

async function renderAfterReads(Page = DashboardPage): Promise<string> {
  render(Page)
  hooks.cleanup = hooks.effect!() ?? null
  await settleRead()
  return render(Page)
}

afterEach(() => {
  vi.resetAllMocks()
  hooks.state = undefined
  hooks.effect = null
  hooks.owner.current = null
  hooks.refresh = null
  hooks.cleanup = null
  hooks.inScope = false
  vi.unstubAllGlobals()
})

it.each(['保存済み台帳を読み取れません。', 'invalid ledger', ''])('does not describe an unreadable ledger as an empty portfolio (%s)', ledgerError => {
  showDashboard({ ...dashboard(), ledger_error: ledgerError })
  const html = render()
  expect(html).toMatch(/role="alert"[^>]*>[\s\S]*?<div class="font-medium">資産状況を読み込めません。<\/div><\/div>/)
  if (ledgerError) expect(html).not.toContain(ledgerError)
  expect(html).not.toContain('保有銘柄はありません')
  expect(html).not.toContain('銘柄を保有')
  expect(html).not.toContain('資産と損益')
  expect(html).not.toContain('前回実行からの変化')
})

it.each(['市場評価を読み取れません。', 'obsolete market SQLite schema', 'file is not a database'])(
  'keeps ledger facts visible and labels only market valuation as unreadable (%s)', valuationError => {
    const data: DashboardView = {
      ...dashboard(), valuation_error: valuationError,
      available_cash_yen: 10_190_500, reserved_cash_yen: 119_000,
      deployed_cost_yen: 99_000, realized_gross_pnl_yen: 6_000,
      holdings: [{
        ticker: '2331', company_name: null, sector: 'サービス業', quantity: 100,
        deployed_cost_yen: 99_000, market_price_yen: null, market_price_as_of: null,
        market_value_yen: null, unrealized_pnl_yen: null, unrealized_pnl_pct: null,
      }],
      reservations: [pendingBuy],
    }
    showDashboard(data)
    const html = render()
    expect(html).toContain('class="font-medium">保有株の評価額を確認できません。</div></div>')
    expect(html).not.toContain(valuationError)
    expect(html).not.toContain('市場評価を読み込めません')
    expect(html).toContain('資産と損益')
    expect(html).toContain('￥10,190,500')
    expect(html).toContain('￥119,000')
    expect(html).toContain('+￥6,000')
    expect(html).toContain('2331')
    expect(html).toContain('8929')
    expect(renderedText(html)).toContain('100 × ￥1,190')
    expect(renderedText(html)).not.toContain('100 株')
    expect(html).toContain('￥990')
    expect(html).not.toContain('>業種</th>')
    expect(html).toContain('aria-label="2331 の業種：サービス業"')
    expect(html).toContain('未評価: 2331')
    expect(html).toContain('1 銘柄を保有')
    expect(html).not.toContain('保有株数は未照合')
    expect(html).not.toContain('台帳を読み込めません')
    expect(html).not.toContain('保有銘柄はありません')
    expect(html).not.toContain('株価基準')
  },
)

it('keeps the market valuation alert readable when its supplied message is blank', () => {
  showDashboard({ ...dashboard(), valuation_error: '  ' })
  const html = render()
  expect(html).toMatch(/role="alert"[^>]*>[\s\S]*?<div class="font-medium">保有株の評価額を確認できません。<\/div><\/div>/)
  expect(html).not.toContain('配分対象なし')
})

it('shows a rounded threshold breach caused by a pending buy, not a confirmed holding', () => {
  // Ledger: 100 shares reserved at 1004 against 1M cash, no fill or shares held.
  showDashboard({
    ...dashboard(), total_capital_yen: 1_000_000, available_cash_yen: 899_600,
    holdings_market_value_yen: 0, reserved_cash_yen: 100_400, holdings: [],
    reservations: [{ ...pendingBuy, price_guard_yen: '1004', reserved_yen: 100_400 }],
    warnings: [
      ...[['ticker', '8929'], ['sector', '不動産業'], ['common_factor', '不動産']].map(([scope, key]) =>
        ({ code: `portfolio.${scope}-concentration`, scope, key, actual_pct: 10.0, warning_pct: 10, overridden: false })),
      { code: 'portfolio.dry-powder', scope: 'dry_powder', key: 'portfolio', actual_pct: 90.0, warning_pct: 90, overridden: false },
    ],
  })
  const html = render()
  expect(html).toContain('保有銘柄はありません。')
  expect(html).toContain('>注文状況</div>')
  expect(html).toContain('銘柄集中度 · 8929')
  expect(html).toContain('業種集中度 · 不動産業')
  expect(html).toContain('共通要因の集中度 · 不動産')
  expect(renderedText(html).match(/保有時価＋買付予約額は総資産の10\.0%（目安 10\.0%）。丸め前は目安を超過。/g)).toHaveLength(3)
  expect(renderedText(html)).toContain('現金比率')
  expect(renderedText(html)).toContain('総資産の90.0%（目安 90.0%）。丸め前は目安未満。買付余力は証券会社で確認してください。')
  expect(html).not.toContain('台帳の未予約現金')
})

it.each([
  [1_994_600, 19.9, '19.9%', false],
  [1_995_000, 20.0, '20.0%', true],
  [1_999_000, 20.0, '20.0%', true],
] as const)('uses the projected cash ratio in a genuine dry-powder warning (%i)', (available, cashPct, displayed, roundedEqual) => {
  // Exact native ratio witnesses in test_current_capital.py. The warning remains true below the raw threshold.
  const holding = !roundedEqual
  const remainder = 10_000_000 - available
  showDashboard({
    ...dashboard(), total_capital_yen: 10_000_000, available_cash_yen: available,
    cash_pct: cashPct, reserved_cash_yen: holding ? 0 : remainder,
    holdings_market_value_yen: holding ? remainder : 0,
    holdings: holding ? [{
      ticker: '2331', company_name: null, sector: 'synthetic', quantity: 100,
      deployed_cost_yen: 8_000_000, market_price_yen: String(remainder / 100),
      market_price_as_of: '2026-10-15', market_value_yen: remainder,
      unrealized_pnl_yen: remainder - 8_000_000, unrealized_pnl_pct: null,
    }] : [],
    warnings: [{ code: 'portfolio.dry-powder', scope: 'dry_powder', key: 'portfolio',
      actual_pct: cashPct, warning_pct: 20, overridden: false }],
  })
  const text = renderedText(render())
  expect(text).toContain('総資産の ' + displayed + '・受渡未照合')
  expect(text).toContain('総資産の' + displayed + '（目安 20.0%）。' + (roundedEqual ? '丸め前は目安未満。' : '') + '買付余力は証券会社で確認してください。')
})

it.each(['normal', 'unresolved', 'other-holding'])(
  'distinguishes a reported full sale from confirmed zero (%s)', mode => {
    const unresolved = mode !== 'normal'
    const data: DashboardView = {
      ...dashboard(), holding_quantity_unresolved: unresolved,
      valuation_error: unresolved ? '2331: 保有中の株数変更を照合できません。' : null,
      total_capital_yen: unresolved ? null : 10_309_500,
      holdings_market_value_yen: unresolved ? null : 0,
      realized_gross_pnl_yen: unresolved ? null : -93_000,
      available_cash_yen: 10_190_500, reserved_cash_yen: 119_000, reservations: [pendingBuy],
      holdings: mode === 'other-holding' ? [{
        ticker: '5678', company_name: null, sector: 'サービス業', quantity: 100,
        deployed_cost_yen: 99_000, market_price_yen: null, market_price_as_of: null,
        market_value_yen: null, unrealized_pnl_yen: null, unrealized_pnl_pct: null,
      }] : [],
    }
    showDashboard(data)
    const html = render()
    expect(html).toContain('￥10,190,500')
    expect(html).toContain('￥119,000')
    expect(html).toContain('8929')
    if (unresolved) {
      expect(html).toContain('全売却後の保有株数を確認できません')
      expect(html).toContain('2331: 保有中の株数変更を照合できません。')
      expect(html).toContain('保有株数は未照合')
      expect(html).not.toContain('保有銘柄はありません')
      expect(html).not.toContain('銘柄を保有')
      expect(html).not.toContain('￥10,309,500')
      expect(html).not.toContain('-￥93,000')
      if (mode === 'other-holding') expect(html).toContain('5678')
    } else {
      expect(html).toContain('保有銘柄はありません')
      expect(html).toContain('0 銘柄を保有')
      expect(html).toContain('￥10,309,500')
      expect(html).toContain('-￥93,000')
      expect(html).not.toContain('保有株数は未照合')
    }
  },
)

it.each([
  'holding_quantity_unresolved', 'realized_gross_pnl_yen', 'unrealized_pnl_yen', 'unrealized_pnl_pct',
] as const)(
  'rejects a dashboard missing the required %s', async field => {
    const payload: Partial<DashboardView> = dashboard()
    delete payload[field]
    vi.mocked(fetchJson).mockResolvedValueOnce(payload)
    const html = await renderAfterReads()
    expect(html).toContain('資産状況の表示データが不正です。')
    expect(hooks.setDisplayed).toHaveBeenLastCalledWith({
      source: 'dashboard', dates: { generated: 'error', ledger: 'error', valuation: 'error' },
    })
    expect(html).toContain('資産・保有・未約定注文を読み込めません')
    expect(html).not.toContain('保有銘柄はありません')
  },
)

it.each(['unresolved-reentry', 'quote-missing', 'normal'])(
  'labels a nonempty holding table by quantity status (%s)', state => {
    const uncertain = state === 'unresolved-reentry'
    const hasQuote = state === 'normal'
    const data: DashboardView = {
      ...dashboard(), holding_quantity_unresolved: state === 'unresolved-reentry',
      valuation_error: state === 'unresolved-reentry' ? '2331: 保有中の株数変更を照合できません。' : null,
      holdings: [{
        ticker: '2331', company_name: '表示中の例', sector: 'サービス業', quantity: 125,
        deployed_cost_yen: 125_000, market_price_yen: hasQuote ? '1200' : null,
        market_price_as_of: hasQuote ? '2026-10-15' : null,
        market_value_yen: hasQuote ? 150_000 : null,
        unrealized_pnl_yen: hasQuote ? 25_000 : null, unrealized_pnl_pct: hasQuote ? 20 : null,
      }],
    }
    showDashboard(data)
    const html = render()
    expect(html).toContain('2331')
    expect(html).toMatch(/data-slot="table-cell"[^>]*>125<\/td>/)
    if (uncertain) {
      expect(html).toMatch(/role="heading"[^>]*>台帳上の保有記録<\/div>/)
      expect(html).toMatch(/data-slot="badge"[^>]*>表示 1 行<\/span>/)
      expect(html).toMatch(/data-slot="table-head"[^>]*>記録株数<\/th>/)
      expect(html).toContain('保有銘柄・株数は未照合です。')
      expect(html).toContain('記録行の評価損益')
      expect(html).not.toMatch(/role="heading"[^>]*>保有銘柄<\/div>/)
      expect(html).not.toMatch(/data-slot="badge"[^>]*>1 銘柄<\/span>/)
      expect(html).not.toContain('評価損益 合計')
      expect(html).toContain('保有株数は未照合')
    } else {
      expect(html).toMatch(/role="heading"[^>]*>保有銘柄<\/div>/)
      expect(html).toMatch(/data-slot="badge"[^>]*>1 銘柄<\/span>/)
      expect(html).toMatch(/data-slot="table-head"[^>]*>数量<\/th>/)
      expect(html).toContain('評価損益 合計')
      expect(html).not.toContain('記録株数')
      if (state === 'quote-missing') expect(html).toContain('未評価: 2331')
    }
  },
)

it('keeps the portfolio heading and one quiet status while the single dashboard request is pending', () => {
  const html = render()
  expect(html).toContain('>資産状況</h1>')
  expect(html.match(/role="status"/g)).toHaveLength(1)
  expect(html).not.toMatch(/読み込んでいます|animate-spin|資産と損益|約定履歴/)
  expect(html).toMatch(/aria-label="資産データを更新"[^>]*disabled/)
})

it('keeps the system timestamps out of portfolio content', () => {
  showDashboard({ ...dashboard(),
    generated_at: '2026-10-16T13:43:00Z',
    ledger_as_of: '2026-10-12T01:30:00Z',
    valuation_as_of: '2026-10-15',
  })
  const html = render()
  expect(html).toContain('資産と損益')
  expect(html).not.toMatch(/資産データ生成|台帳最終記録|株価基準|2026-10-16 22:43|2026-10-12 10:30|2026-10-15/)
  expect(html).not.toContain('リアルタイム')
})

it('does not label an absent or unreadable ledger as an empty portfolio', () => {
  for (const ledgerError of [null, 'invalid ledger']) {
    showDashboard({ ...dashboard(), ledger_exists: false, ledger_error: ledgerError })
    const html = render()
    expect(html).not.toContain('保有銘柄はありません')
    expect(html).not.toContain('銘柄を保有')
  }
})

describe('dashboard wire and execution history', () => {
  const validDashboard = {
    ...dashboard(), available_cash_yen: 123_456, reserved_cash_yen: 119_000,
    holdings: [{
      ticker: '2331', company_name: '合成保有', sector: 'サービス業', quantity: 100,
      deployed_cost_yen: 99_000, market_price_yen: null, market_price_as_of: null,
      market_value_yen: null, unrealized_pnl_yen: null, unrealized_pnl_pct: null,
    }],
    reservations: [pendingBuy],
  } satisfies DashboardView
  const buy = {
    ticker: '2331', company_name: '合成銘柄', side: 'buy', occurred_on: '2026-10-15',
    quantity: 100, price_yen: '1150.12', gross_pnl_yen: null, purchase_lots: [],
  } satisfies DashboardView['executions'][number]
  const sale = {
    ...buy, company_name: null, side: 'sell', occurred_on: '2026-10-16', price_yen: '1234.56',
    gross_pnl_yen: 30_327,
    purchase_lots: [
      { occurred_on: '2026-10-01', price_yen: '999.975', quantity: '40', cost_yen: 39_999, converted: false },
      { occurred_on: '2026-10-08', price_yen: '885.5', quantity: '60', cost_yen: 53_130, converted: false },
    ],
  } satisfies DashboardView['executions'][number]

  // Ordinary example: each fill is worth an integer number of yen. The sale
  // proceeds (123,456) minus both matched acquisition costs (93,129) give 30,327.
  // Holdings/cash in validDashboard are independent display fixtures.
  const matchingBuys = [...sale.purchase_lots].reverse().map(lot => ({
    ...buy, occurred_on: lot.occurred_on, price_yen: lot.price_yen, quantity: Number(lot.quantity),
  }))

  it('uses one settled read for the summary and execution detail, and a fresh read after leaving', async () => {
    const settled = { ...validDashboard, executions: [buy] }
    vi.mocked(fetchJson).mockResolvedValueOnce(settled)
    render()
    const cleanup = hooks.effect!()
    await settleRead()
    const originalSignal = vi.mocked(fetchJson).mock.calls[0][1]?.signal
    const summary = render()
    expect(renderedText(summary)).toContain('1件')
    // The route contract preserves the owner; changing its child does not start a leaf read.
    const detail = render(ExecutionHistoryPage)
    expect(detail).toContain('合成銘柄')
    expect(detail).not.toContain('約定の記録はありません。')
    expect(detail).not.toContain('role="status"')
    expect(fetchJson).toHaveBeenCalledTimes(1)
    expect(originalSignal?.aborted).toBe(false)
    expect(hooks.setDisplayed).toHaveBeenLastCalledWith(expect.objectContaining({ source: 'dashboard' }))

    cleanup?.()
    expect(originalSignal?.aborted).toBe(true)
    expect(hooks.setDisplayed).toHaveBeenLastCalledWith()
    // A new portfolio scope (after visiting another route) has no persisted view.
    hooks.state = undefined
    vi.mocked(fetchJson).mockResolvedValueOnce({ ...validDashboard, executions: [] })
    const fresh = await renderAfterReads(ExecutionHistoryPage)
    expect(fresh).toContain('約定の記録はありません。')
    expect(fresh).not.toContain('合成銘柄')
    expect(fetchJson).toHaveBeenCalledTimes(2)
  })

  it('ignores a late dashboard response after its portfolio scope leaves', async () => {
    let resolve!: (value: DashboardView) => void
    const delayed = new Promise<DashboardView>(finish => { resolve = finish })
    vi.mocked(fetchJson).mockReturnValueOnce(delayed)
    render()
    const cleanup = hooks.effect!()
    const signal = vi.mocked(fetchJson).mock.calls[0][1]?.signal
    const cancelled = hooks.state
    cleanup?.()
    resolve(validDashboard)
    await delayed
    await Promise.resolve()
    expect(signal?.aborted).toBe(true)
    expect(hooks.state).toBe(cancelled)
    expect(hooks.setDisplayed).toHaveBeenLastCalledWith()
  })

  it('refreshes both portfolio routes once and keeps the previous facts until a validated new snapshot arrives', async () => {
    const previous = { ...validDashboard, executions: [buy] }
    const fill = { ...buy, ticker: pendingBuy.ticker, company_name: '合成約定', quantity: pendingBuy.remaining_quantity }
    const current: DashboardView = {
      ...previous, generated_at: '2026-10-16T10:00:00+09:00', ledger_as_of: '2026-10-16T09:58:00+09:00',
      reservations: [], executions: [fill, buy],
    }
    vi.mocked(fetchJson).mockResolvedValueOnce(previous)
    expect(await renderAfterReads()).toContain('8929')
    const priorDisplays = hooks.setDisplayed.mock.calls.length
    let resolve!: (value: DashboardView) => void
    vi.mocked(fetchJson).mockReturnValueOnce(new Promise(finish => { resolve = finish }))
    hooks.refresh!()
    hooks.refresh!()
    expect(fetchJson).toHaveBeenCalledTimes(2)
    expect(hooks.setDisplayed.mock.calls).toHaveLength(priorDisplays)
    const pendingHistory = render(ExecutionHistoryPage)
    expect(pendingHistory).toContain('合成銘柄')
    expect(pendingHistory).not.toMatch(/合成約定|前回の表示です|約定履歴を読み込んでいます/)
    expect(pendingHistory).toMatch(/aria-busy="true" aria-label="資産データを更新"[^>]*disabled/)
    expect(pendingHistory).toContain('motion-safe:animate-spin')
    expect(fetchJson).toHaveBeenCalledTimes(2)
    resolve(current)
    await settleRead()
    const history = render(ExecutionHistoryPage)
    expect(history).toContain('合成約定')
    expect(history).not.toContain('aria-busy="true"')
    expect(hooks.setDisplayed).toHaveBeenLastCalledWith({ source: 'dashboard', dates: dashboardDates(current) })
    expect(hooks.setDisplayed.mock.calls).toHaveLength(priorDisplays + 1)
    const summary = render()
    expect(summary).toContain('2件')
    expect(summary).not.toContain('注文状況')
    expect(summary).not.toContain('前回の表示です')
    expect(fetchJson).toHaveBeenCalledTimes(2)
  })

  it.each(['network', 'malformed', 'malformed deadline', 'unpublished', 'ledger unreadable', 'ledger unreadable blank'] as const)('retains the previous snapshot and its dates on a failed %s refresh, then recovers', async kind => {
    const previous = {
      ...validDashboard, executions: [buy], ledger_as_of: '2026-10-16T08:58:00+09:00',
      reservations: kind === 'malformed deadline' ? [{
        ...pendingBuy, expires_at: '2026-10-17T15:30:00+09:00', expiry_label: '2026-10-17',
      }] : validDashboard.reservations,
    }
    vi.mocked(fetchJson).mockResolvedValueOnce(previous)
    await renderAfterReads(ExecutionHistoryPage)
    const previousDateCalls = hooks.setDisplayed.mock.calls.length
    if (kind === 'malformed') vi.mocked(fetchJson).mockResolvedValueOnce({ holdings: null })
    else if (kind === 'malformed deadline') vi.mocked(fetchJson).mockResolvedValueOnce({
      ...previous, reservations: [{ ...pendingBuy, expires_at: '2026-10-16', expiry_label: '2026-10-16' }],
    })
    else if (kind === 'ledger unreadable' || kind === 'ledger unreadable blank') {
      const actual = await vi.importActual<typeof import('../src/api/client')>('../src/api/client')
      vi.mocked(fetchJson).mockImplementationOnce(actual.fetchJson)
      vi.stubGlobal('localStorage', { getItem: () => null })
      // The materializer publishes a well-formed dashboard even if the ledger cannot be read.
      vi.stubGlobal('fetch', vi.fn(async () => Response.json({
        ...dashboard(), generated_at: '2026-10-16T10:00:00+09:00',
        ledger_error: kind === 'ledger unreadable' ? '保存済み台帳を読み取れません。' : '',
      }, { status: 200 })))
    }
    else vi.mocked(fetchJson).mockRejectedValueOnce(kind === 'network' ? new ApiError(503, 'fixture private error') : new UnpublishedViewError(404, 'fixture'))
    hooks.refresh!()
    await settleRead()
    const history = render(ExecutionHistoryPage)
    expect(history).toContain('更新できません。前回の表示です。')
    expect(history).toContain('合成銘柄')
    expect(history).not.toMatch(/約定履歴はまだ公開されていません|約定履歴を読み込めません|fixture private error/)
    expect(hooks.setDisplayed.mock.calls).toHaveLength(previousDateCalls)
    const summary = render()
    expect(summary).toContain('更新できません。前回の表示です。')
    expect(summary).toContain('8929')
    expect(summary).toContain('合成保有')
    expect(summary).toContain('￥123,456')
    expect(summary).toContain('1件')
    expect(summary).not.toContain('資産・保有・未約定注文を読み込めません')
    if (kind === 'malformed deadline') {
      expect(summary).toContain('2026-10-17')
      expect(summary).not.toContain('期限経過・結果未確認')
    }
    const recovered = { ...previous, generated_at: '2026-10-16T10:05:00+09:00', available_cash_yen: 321_654 }
    vi.mocked(fetchJson).mockResolvedValueOnce(recovered)
    hooks.refresh!()
    await settleRead()
    const refreshed = render()
    expect(refreshed).not.toContain('前回の表示です')
    expect(refreshed).toContain('￥321,654')
    expect(refreshed).not.toContain('￥123,456')
    expect(hooks.setDisplayed).toHaveBeenLastCalledWith({ source: 'dashboard', dates: dashboardDates(recovered) })
    expect(fetchJson).toHaveBeenCalledTimes(3)
  })

  it.each(['valuation unavailable', 'history malformed', 'ledger absent', 'zero portfolio'] as const)(
    'accepts a new snapshot with %s rather than retaining old ledger facts', async kind => {
      vi.mocked(fetchJson).mockResolvedValueOnce({ ...validDashboard, executions: [buy] })
      await renderAfterReads()
      const time = '2026-10-16T10:00:00+09:00'
      const current = kind === 'ledger absent'
        ? { ...dashboard(), generated_at: time, ledger_exists: false }
        : kind === 'zero portfolio'
          ? { ...dashboard(), generated_at: time, total_capital_yen: 0, holdings_market_value_yen: 0, available_cash_yen: 0, reserved_cash_yen: 0 }
          : { ...validDashboard, generated_at: time, ledger_as_of: time, available_cash_yen: 321_654, reservations: [],
              executions: kind === 'history malformed' ? undefined : [{ ...buy, company_name: '新しい約定' }],
              valuation_error: kind === 'valuation unavailable' ? '市場評価を読み取れません。' : null }
      vi.mocked(fetchJson).mockResolvedValueOnce(current)
      hooks.refresh!()
      await settleRead()
      const summary = render()
      const detail = render(ExecutionHistoryPage)
      expect(summary).not.toMatch(/前回の表示です|￥123,456|8929/)
      expect(detail).not.toMatch(/前回の表示です|合成銘柄/)
      if (kind === 'valuation unavailable' || kind === 'history malformed') {
        expect(summary).toContain('￥321,654')
        expect(summary).toContain('合成保有')
        if (kind === 'valuation unavailable') {
          expect(summary).toContain('保有株の評価額を確認できません。')
          expect(detail).toContain('新しい約定')
        } else {
          expect(summary).toContain('約定履歴を読み込めません。')
          expect(detail).toContain('約定履歴を読み込めません。')
        }
      } else {
        expect(summary).not.toContain('合成保有')
        expect(summary).toContain(kind === 'ledger absent' ? '資産台帳がありません。' : '保有銘柄はありません。')
        expect(detail).toContain('約定の記録はありません。')
      }
      expect(hooks.setDisplayed).toHaveBeenLastCalledWith({ source: 'dashboard', dates: dashboardDates(current as DashboardView) })
    },
  )

  it.each(['network', 'ledger unreadable'] as const)('retries the initial %s failure without presenting an empty portfolio, and cancels a later refresh when leaving', async kind => {
    if (kind === 'network') vi.mocked(fetchJson).mockRejectedValueOnce(new ApiError(503, 'fixture'))
    else vi.mocked(fetchJson).mockResolvedValueOnce({ ...dashboard(), ledger_error: '保存済み台帳を読み取れません。' })
    const failed = await renderAfterReads()
    expect(failed).toContain(kind === 'network' ? '資産・保有・未約定注文を読み込めません' : '資産状況を読み込めません。')
    if (kind === 'ledger unreadable') expect(render(ExecutionHistoryPage)).toContain('約定履歴を読み込めません。')
    expect(failed).not.toMatch(/前回の表示です|保有銘柄はありません/)
    // A second read failure before any readable ledger does not preserve facts.
    vi.mocked(fetchJson).mockRejectedValueOnce(new ApiError(503, 'fixture'))
    hooks.refresh!()
    await settleRead()
    const repeated = render()
    expect(repeated).toContain('読み込めません')
    expect(repeated).not.toMatch(/前回の表示です|保有銘柄はありません/)
    const repeatedHistory = render(ExecutionHistoryPage)
    expect(repeatedHistory).toContain('約定履歴を読み込めません。')
    expect(repeatedHistory).not.toMatch(/前回の表示です|約定の記録はありません。/)
    vi.mocked(fetchJson).mockResolvedValueOnce(validDashboard)
    hooks.refresh!()
    await settleRead()
    expect(render()).toContain('合成保有')
    let resolve!: (value: DashboardView) => void
    vi.mocked(fetchJson).mockReturnValueOnce(new Promise(finish => { resolve = finish }))
    hooks.refresh!()
    const signal = vi.mocked(fetchJson).mock.calls.at(-1)?.[1]?.signal
    const cancelled = hooks.state
    hooks.cleanup?.()
    expect(signal?.aborted).toBe(true)
    resolve({ ...validDashboard, reservations: [] })
    await Promise.resolve()
    await Promise.resolve()
    expect(hooks.state).toBe(cancelled)
    expect(hooks.setDisplayed).toHaveBeenLastCalledWith()
  })

  it('does not retain ledger facts across authentication loss and a new portfolio scope', async () => {
    const memory = new Map<string, string>()
    vi.stubGlobal('localStorage', {
      getItem: (key: string) => memory.get(key) ?? null,
      setItem: (key: string, value: string) => memory.set(key, value),
      removeItem: (key: string) => memory.delete(key),
    })
    setViewPassword('fixture')
    vi.mocked(fetchJson).mockResolvedValueOnce({ ...validDashboard, executions: [buy] })
    expect(await renderAfterReads(ExecutionHistoryPage)).toContain('合成銘柄')
    const actual = await vi.importActual<typeof import('../src/api/client')>('../src/api/client')
    vi.mocked(fetchJson).mockImplementationOnce(actual.fetchJson)
    vi.stubGlobal('fetch', vi.fn(async () => Response.json({ detail: 'unauthorized' }, { status: 401 })))
    // The PasswordGate removes the protected route on this signal. Exercise its
    // portfolio cleanup without a browser or a separate persisted state.
    const revoked = vi.fn(() => hooks.cleanup?.())
    const unsubscribe = subscribeAuthRequired(revoked)
    try {
      hooks.refresh!()
      await vi.waitFor(() => expect(revoked).toHaveBeenCalledWith('rejected'))
      expect(hooks.setDisplayed).toHaveBeenLastCalledWith()
      expect(vi.mocked(fetchJson).mock.calls[1][1]?.signal?.aborted).toBe(true)
      hooks.state = undefined
      setViewPassword('new fixture')
      vi.mocked(fetchJson).mockResolvedValueOnce({ ...dashboard(), ledger_error: '保存済み台帳を読み取れません。' })
      const renewed = await renderAfterReads(ExecutionHistoryPage)
      expect(renewed).toContain('約定履歴を読み込めません。')
      expect(renewed).not.toMatch(/合成銘柄|前回の表示です/)
    } finally {
      unsubscribe()
      setViewPassword('fixture')
    }
  })

  async function loadWire(payload: unknown = validDashboard, Page = DashboardPage): Promise<string> {
    // Keep JSON parsing and the page effect; only fetch is local.
    const actual = await vi.importActual<typeof import('../src/api/client')>('../src/api/client')
    vi.mocked(fetchJson).mockImplementation(actual.fetchJson)
    vi.stubGlobal('localStorage', { getItem: () => null })
    const fetchFixture = vi.fn(async (path: string) => {
      if (path === '/api/dashboard') return Response.json(payload)
      throw new Error('unexpected fixture request')
    })
    vi.stubGlobal('fetch', fetchFixture)
    const html = await renderAfterReads(Page)
    expect(fetchFixture.mock.calls.map(([path]) => path)).toEqual(['/api/dashboard'])
    return html
  }

  it.each([
    ['Android', 'symbols/TSE-2331/', '銘柄ページ'],
    ['Windows', 'chart/?symbol=TSE%3A2331', 'チャート'],
  ])('keeps the %s holdings chart link independent of the neighboring quantity', async (userAgent, path, destination) => {
    vi.stubGlobal('navigator', { userAgent })
    const html = await loadWire({
      ...validDashboard,
      holdings: [
        { ...validDashboard.holdings[0], quantity: 12_345, market_price_yen: '654321.1234', market_price_as_of: '2026-10-16' },
        { ...validDashboard.holdings[0], ticker: 'TEST', company_name: '未対応銘柄' },
      ],
    })
    const rows = [...html.matchAll(/<tr\b[^>]*>[\s\S]*?<\/tr>/g)].map(row => row[0])
    expect(html).toMatch(/data-slot="table-container"[^>]*\boverflow-x-auto\b/)
    const linked = rows.find(row => row.includes('合成保有'))!
    const unlinked = rows.find(row => row.includes('未対応銘柄'))!
    const cell = linked.match(/<td[^>]*>(?=<a\b)[\s\S]*?<\/td><\/tr>$/)?.[0]
    expect(cell).toMatch(/py-0\b[^"]*\bpl-0\b[^"]*\bpr-3\b[^"]*\bsm:pr-4\b/)
    expect(cell).toMatch(/<a\b[^>]*class="[^"]*\bsize-11\b/)
    expect(cell).not.toContain('size-7')
    expect(cell).toContain('href="https://www.tradingview.com/' + path + '"')
    expect(cell).toContain('aria-label="2331 の TradingView ' + destination + 'を開く"')
    expect(cell).toContain('target="_blank"')
    expect(cell).toContain('rel="noopener noreferrer"')
    expect(cell).toContain('focus-visible:outline-ring')
    expect(cell).toContain('<svg')
    expect(linked).toContain('￥654,321.<span class="numeric-fraction">1234</span>')
    expect(linked).toMatch(/type-numeric">12,345<\/td><td/)
    expect(unlinked).toMatch(/\bpr-5\b[^"]*\bsm:pr-6"><\/td><\/tr>$/)
    expect(unlinked).not.toContain('tradingview.com')
  })

  it.each([
    ['ledger_exists', undefined], ['ledger_exists', 'false'],
    ['generated_at', undefined], ['generated_at', null], ['generated_at', '0'],
    ['generated_at', '2026-10-16'], ['generated_at', '2026-10-16T09:00:00'],
    ['generated_at', '2026-02-31T09:00:00+09:00'],
    ['ledger_as_of', undefined], ['ledger_as_of', '2026-10-16'], ['ledger_as_of', '2026-10-16T09:00:00'],
    ['valuation_as_of', undefined], ['valuation_as_of', '2026-10-16T00:00:00+09:00'], ['valuation_as_of', '2026-02-31'],
    ['holdings', [{ ...validDashboard.holdings[0], market_price_as_of: '2026-10-16T00:00:00+09:00' }]],
    ['holdings', [{ ...validDashboard.holdings[0], market_price_as_of: '2026-02-31' }]],
    ['reservations', [{ ...pendingBuy, expires_at: '2026-10-16' }]],
    ['reservations', [{ ...pendingBuy, expires_at: '2026-10-16T15:30:00' }]],
    ['available_cash_yen', undefined], ['cash_pct', '0'], ['valuation_error', undefined],
    ['holdings', [{ ...validDashboard.holdings[0], market_price_yen: '' }]],
    ['holdings', [{ ...validDashboard.holdings[0], quantity_unresolved: 'true' }]],
    ['reservations', [{ ...pendingBuy, remaining_quantity: undefined }]],
    ['warnings', [{ code: 'sample', scope: 'ticker', key: '2331', actual_pct: null, warning_pct: 10, overridden: false }]],
    ['holdings', undefined], ['holdings', {}], ['holdings', [null]],
    ['warnings', undefined], ['warnings', null], ['warnings', [null]],
    ['reservations', undefined], ['reservations', ''], ['reservations', [null]],
  ] as const)('does not accept malformed portfolio facts after HTTP 200 (%s=%s)', async (field, value) => {
    const html = await loadWire({ ...validDashboard, [field]: value })
    expect(html).toContain('資産・保有・未約定注文を読み込めません')
    expect(html).toContain('資産状況の表示データが不正です。')
    expect(html).not.toContain('資産台帳がありません。')
    expect(html).not.toContain('保有銘柄はありません。')
    expect(html).not.toMatch(/NaN|￥|資産と損益|約定履歴/)
  })

  it('keeps an unpublished dashboard distinct from a broken response and never prints response bodies', async () => {
    const actual = await vi.importActual<typeof import('../src/api/client')>('../src/api/client')
    vi.mocked(fetchJson).mockImplementation(actual.fetchJson)
    vi.stubGlobal('localStorage', { getItem: () => null })
    vi.stubGlobal('fetch', vi.fn(async () => Response.json({ detail: 'view not found' }, { status: 404 })))
    const html = await renderAfterReads()
    expect(html).toContain('>資産状況</h1>')
    expect(html).toMatch(/role="status"[^>]*>資産状況はまだ公開されていません。<\/p>/)
    expect(html.match(/role="status"/g)).toHaveLength(1)
    expect(hooks.setDisplayed).toHaveBeenLastCalledWith({
      source: 'dashboard', dates: { generated: 'unpublished', ledger: 'unpublished', valuation: 'unpublished' },
    })
    expect(html).not.toMatch(/role="alert"|読み込めません|資産台帳がありません|保有銘柄はありません|HTTP 404|Unexpected token/)
  })

  it.each([404, 503])('gives a recovery step for an ordinary HTTP %i without mistaking it for an unpublished view', async status => {
    const actual = await vi.importActual<typeof import('../src/api/client')>('../src/api/client')
    vi.mocked(fetchJson).mockImplementation(actual.fetchJson)
    vi.stubGlobal('localStorage', { getItem: () => null })
    vi.stubGlobal('fetch', vi.fn(async () => Response.json({ detail: 'fixture upstream detail' }, { status })))
    const html = await renderAfterReads()
    expect(html).toMatch(/role="alert"[^>]*>[\s\S]*資産・保有・未約定注文を読み込めません/)
    expect(html).toContain('時間をおいて再読み込みしてください。')
    expect(html).not.toMatch(/HTTP (404|503)|未公開|公開されていません|保有銘柄はありません|fixture upstream detail/)
    expect(hooks.setDisplayed).toHaveBeenLastCalledWith({
      source: 'dashboard', dates: { generated: 'error', ledger: 'error', valuation: 'error' },
    })
  })

  it('keeps a published empty portfolio distinct from an unpublished one', async () => {
    const html = await loadWire({
      ...dashboard(), total_capital_yen: 0, holdings_market_value_yen: 0, available_cash_yen: 0, reserved_cash_yen: 0,
    })
    expect(html).toContain('配分対象なし')
    expect(html).toContain('保有銘柄はありません。')
    expect(html).not.toMatch(/公開されていません|資産台帳がありません|読み込めません/)
    expect(hooks.setDisplayed).toHaveBeenLastCalledWith(expect.objectContaining({
      dates: expect.objectContaining({ ledger: 'missing', valuation: 'missing' }),
    }))
  })

  it('reads a named pending order while a null listing name remains a ticker', async () => {
    const html = await loadWire({ ...validDashboard, reservations: [{ ...pendingBuy, company_name: '合成注文企業' }] })
    expect(html).toContain('合成注文企業')
    expect(html).toContain('aria-label="8929 の業種：不動産業"')
    expect(html).toContain('>8929</span>')
    expect(html).not.toContain('資産状況の表示データが不正です。')
  })

  it.each([undefined, 123, {}])('rejects an absent or malformed order name field (%s)', async company_name => {
    const html = await loadWire({ ...validDashboard, reservations: [{ ...pendingBuy, company_name }] })
    expect(html).toContain('資産状況の表示データが不正です。')
    expect(html).not.toContain('>注文状況</div>')
  })

  it('keeps explicit gaps distinct from a measured zero', async () => {
    const html = await loadWire({
      ...validDashboard, available_cash_yen: 0, cash_pct: null, reserved_cash_yen: 100_001,
      reservations: [{ ...pendingBuy, price_guard_yen: '1000.01', reserved_yen: 100_001 }],
    })
    expect(html).toContain('￥0')
    expect(renderedText(html)).toContain('￥1,000.01')
    expect(html).toContain('未評価: 2331')
    expect(html).not.toMatch(/不正です|NaN/)
  })

  it('keeps an explicitly absent ledger distinct from an unreadable dashboard', async () => {
    const html = await loadWire({ ...dashboard(), ledger_exists: false })
    expect(html).toContain('資産台帳がありません。')
    expect(html).not.toMatch(/配分データなし|資産と損益|台帳なし|総資産|約定履歴|公開されていません|保有銘柄はありません/)
    expect(html).not.toContain('資産・保有・未約定注文を読み込めません')
  })

  it('reports a missing required history without losing the valid portfolio', async () => {
    const previous: Partial<DashboardView> = { ...validDashboard }
    delete previous.executions
    const html = await loadWire(previous)
    expect(html).toContain('￥123,456')
    expect(html).toContain('合成保有')
    expect(html).toContain('8929')
    expect(html).toContain('約定履歴を読み込めません。')
    expect(html).not.toMatch(/公開されていません|約定の記録はありません|運用成績|表示データが不正/)
  })

  it('shows a compact linked empty count on the assets page, not the history body', async () => {
    const html = await loadWire()
    expect(html).toMatch(/<a\b[^>]*href="\/portfolio\/executions"[^>]*>[\s\S]*?約定履歴[\s\S]*?0件[\s\S]*?<\/a>/)
    expect(html).not.toMatch(/約定の記録はありません|約定履歴を読み込めません|最新/)
  })

  it('shows only the count and newest execution date on assets with a real link to detail', async () => {
    const html = await loadWire({ ...validDashboard, executions: [sale, ...matchingBuys] })
    const link = html.match(/<a\b[^>]*href="\/portfolio\/executions"[^>]*>([\s\S]*?)<\/a>/)?.[1]
    expect(link).toContain('約定履歴')
    expect(link).toContain('3件')
    expect(link).toMatch(/最新 <time[^>]*dateTime="2026-10-16">2026-10-16<\/time>/)
    expect(html).toContain('合成保有')
    expect(html).toContain('>注文状況</div>')
    expect(renderedText(html)).not.toMatch(/合成銘柄|売却 100株|1,234\.56|買付明細|1,150\.12/)
  })

  it('shows a recorded full fill in history instead of counting it in order status', async () => {
    const filled = { ...buy, ticker: pendingBuy.ticker, price_yen: pendingBuy.price_guard_yen, occurred_on: '2026-07-31' }
    const html = await loadWire({ ...validDashboard, reservations: [], reserved_cash_yen: 0, executions: [filled] })
    expect(html).not.toMatch(/注文状況|期限経過・結果未確認/)
    expect(html).toMatch(/href="\/portfolio\/executions"[^>]*>[\s\S]*?約定履歴[\s\S]*?1件[\s\S]*?2026-07-31/)
  })

  it.each([
    [undefined, '約定履歴を読み込めません。'],
    [null, '約定履歴を読み込めません。'],
    [[], '約定の記録はありません。'],
  ])('distinguishes malformed and empty published history on direct entry (%s)', async (executions, label) => {
    const html = await loadWire({ ...validDashboard, executions }, ExecutionHistoryPage)
    expect(html).toContain(label)
    const backLink = [...html.matchAll(/<a\b([^>]*)>([\s\S]*?)<\/a>/g)]
      .find(([, , contents]) => contents.endsWith('資産状況に戻る'))
    expect(backLink?.[1]).toContain('href="/portfolio"')
    expect(html).not.toMatch(/合成保有|注文状況|最新|売却損益の説明/)
  })

  it.each([null, {}, [null], [{ ...buy, occurred_on: '2026-02-30' }],
    [{ ...buy, price_yen: '0' }], [{ ...buy, quantity: 0 }], [{ ...sale, purchase_lots: [] }],
    [{ ...sale, purchase_lots: [{ ...sale.purchase_lots[0], quantity: '5/0' }] }],
  ].map(history => ({ history })))('keeps holdings and reservations when only history is malformed ($history)', async ({ history }) => {
    const html = await loadWire({ ...validDashboard, executions: history })
    expect(html).toContain('約定履歴を読み込めません。')
    expect(html).toContain('￥123,456')
    expect(html).toContain('合成保有')
    expect(html).toContain('8929')
    expect(html).not.toMatch(/約定の記録はありません|資産・保有・未約定注文を読み込めません/)
  })

  it('shows the same empty history when there is no recording source', async () => {
    const html = await loadWire({ ...validDashboard, ledger_exists: false, executions: [sale] }, ExecutionHistoryPage)
    expect(html).toContain('約定の記録はありません。')
    expect(html).not.toMatch(/台帳|FIFO|合成銘柄|買付明細|読み込めません|売却損益の説明/)
  })

  it('distinguishes unpublished delivery from an empty or failed history on direct entry', async () => {
    vi.mocked(fetchJson).mockRejectedValueOnce(new UnpublishedViewError(404, 'internal status text'))
    const html = await renderAfterReads(ExecutionHistoryPage)
    expect(html).toMatch(/role="status"[^>]*>約定履歴はまだ公開されていません。<\/p>/)
    expect(html).not.toContain('売却損益の説明')
    expect(html).not.toMatch(/読み込めません|約定の記録はありません|internal status text|HTTP 404/)
  })

  it.each(['record', 'request'])('keeps %s read failure distinct from empty history without exposing internal details', async source => {
    if (source === 'request') vi.mocked(fetchJson).mockRejectedValueOnce(new ApiError(503, 'private upstream'))
    const html = source === 'record'
      ? await loadWire({ ...validDashboard, ledger_error: '台帳 FIFO private-reference', executions: [sale] }, ExecutionHistoryPage)
      : await renderAfterReads(ExecutionHistoryPage)
    expect(html).toContain('約定履歴を読み込めません。')
    expect(html).toContain('時間をおいて再読み込みしてください。')
    expect(html).not.toMatch(/台帳|FIFO|private-reference|private upstream|HTTP 503|合成銘柄|約定の記録はありません|売却損益の説明/)
  })

  function executionRows(html: string) {
    return [...html.matchAll(/<dl\b[^>]*>([\s\S]*?)<\/dl>/g)].map(([, row]) => (
      [...row.matchAll(/<dt\b[^>]*>([^<]+)<\/dt><dd\b[^>]*>([\s\S]*?)<\/dd>/g)]
        .map(([, label, value]) => [label, value] as const)
    ))
  }

  it('keeps buy and sell fields in producer order with no empty buy P&L cell', async () => {
    const html = await loadWire({ ...validDashboard, executions: [
      { ...sale, execution_id: 'not-for-the-dom' }, ...matchingBuys,
    ] }, ExecutionHistoryPage)
    expect(html).not.toMatch(/合成保有|注文状況/)
    expect(hooks.setDisplayed).toHaveBeenLastCalledWith(expect.objectContaining({ source: 'dashboard' }))
    const list = html.match(/<ol class="divide-y">([\s\S]*?)<\/ol>/)?.[1] ?? ''
    expect(list).not.toMatch(/<button\b/)
    expect(list.match(/<a\b/g)).toHaveLength(3)
    expect(html.match(/data-slot="card"/g)).toHaveLength(1)
    expect(html).not.toContain('古い買付から順に売却したものとして計算しています。')
    expect(html.match(/aria-label="売却損益の説明"/g)).toHaveLength(1)
    const rows = executionRows(list)
    expect(rows).toHaveLength(3)
    const rawRows = [...list.matchAll(/<dl\b[^>]*>([\s\S]*?)<\/dl>/g)].map(([, row]) => row)
    for (const [i, row] of rows.entries()) {
      expect(row.map(([label]) => label)).toEqual(i === 0 ? ['銘柄', '売却単価', '数量', '損益', '約定日'] : ['銘柄', '買付単価', '数量', '約定日'])
      // The divs are the metric wrappers; a blank placeholder also adds one.
      expect(rawRows[i].match(/<div\b/g)).toHaveLength(i === 0 ? 5 : 4)
    }
    const [identity, price, quantity, gain, date] = rows[0].map(([, value]) => value)
    expect(identity).toMatch(/^<span data-slot="badge"[^>]*class="[^"]*\btext-profit\b[^"]*">売却<\/span><a[^>]*aria-label="2331 の調査レポートを探す"[^>]*href="\/opportunities\/jp\?ticker=2331"[^>]*><span[^>]*>2331<\/span><\/a>$/)
    expect(identity).toContain('min-h-11')
    expect(identity).toContain('focus-visible:outline-ring')
    expect(identity).not.toContain('<svg')
    expect(renderedText(price)).toBe('1,234.56円')
    expect(price).toMatch(/>1,234\.<span class="numeric-fraction">56<\/span>円<\/span>$/)
    expect(quantity).toBe('100')
    expect(gain).toMatch(/class="[^"]*\btext-profit\b[^"]*">\+￥30,327<\/span>/)
    expect(date).toMatch(/<time[^>]*dateTime="2026-10-16">2026-10-16<\/time>/)
    for (const [index, row] of rows.slice(1).entries()) {
      expect(row[0][1]).toMatch(/^<span data-slot="badge"[^>]*class="[^"]*\btext-muted-foreground\b[^"]*">買付<\/span><a[^>]*aria-label="2331 の調査レポートを探す"[^>]*href="\/opportunities\/jp\?ticker=2331"[^>]*><span[^>]*>合成銘柄<\/span><span[^>]*>2331<\/span><\/a>$/)
      expect(row.slice(1).every(([, value]) => !value.includes('<a'))).toBe(true)
      expect(row[0][1]).not.toMatch(/<svg|text-(profit|loss)|買う|売る/)
      expect(renderedText(row[1][1])).toBe(index === 0 ? '885.5円' : '999.975円')
      expect(row[2][1]).toBe(index === 0 ? '60' : '40')
      expect(renderedText(row[3][1])).toBe(index === 0 ? '2026-10-08' : '2026-10-01')
    }
    const disclosures = [...list.matchAll(/<details\b([^>]*)>([\s\S]*?)<\/details>/g)]
    expect(disclosures).toHaveLength(1)
    expect(disclosures[0][1]).not.toMatch(/\bopen(?:=|\s|$)/)
    expect(disclosures[0][2].match(/^<summary class="([^"]+)">/)?.[1].split(' ')).toEqual(expect.arrayContaining([
      'min-h-[44px]', 'min-w-[44px]', 'focus-visible:outline-ring',
    ]))
    expect(disclosures[0][2]).toMatch(/^<summary[^>]*>買付明細<span class="sr-only">（2331、2026-10-16）<\/span><\/summary><ul/)
    expect(renderedText(disclosures[0][2])).toMatch(/2026-10-01数量 40買付単価 999\.975円2026-10-08数量 60買付単価 885\.5円/)
    expect(renderedText(disclosures[0][2])).toContain('損益率（取得額比） +32.6%')
    expect(disclosures[0][2]).toMatch(/損益率（取得額比） <span class="[^"]*text-profit/)
    expect(renderedText(list.replace(disclosures[0][0], ''))).not.toMatch(/買付明細|損益率（取得額比）/)
    expect(renderedText(rawRows[0])).not.toMatch(/999\.975円|885\.5円/)
    expect(html).not.toMatch(/not-for-the-dom|株価基準|売却時換算|台帳|FIFO|対象外|円／株/)
    expect(renderedText(list)).not.toMatch(/[0-9]株/)
    expect(list.match(/md:col-span-2/g)).toHaveLength(2)
    expect(list).toMatch(/<div[^>]*md:col-span-2[^>]*><dt[^>]*>約定日<\/dt>/)
  })

  it('does not reuse the open purchase disclosure for a different sale at the same list position', async () => {
    // Two distinct date-only fills, same sale price and quantity, from different proven lots.
    const early = {
      ...sale, price_yen: '1110', gross_pnl_yen: 7_000, purchase_lots: [
        { occurred_on: '2026-10-01', price_yen: '1040', quantity: '100', cost_yen: 104_000, converted: false },
      ],
    }
    const later = {
      ...early, gross_pnl_yen: 12_000, purchase_lots: [
        { occurred_on: '2026-10-08', price_yen: '990', quantity: '100', cost_yen: 99_000, converted: false },
      ],
    }
    // React's element keys, not a screenshot or simulated DOM state: a changed
    // disclosure must remount even when the surrounding row's position/key is reused.
    const first = (executions: DashboardView['executions']) => {
      const row = ExecutionHistoryCard({ executions }).props.children.props.children[0]
      const disclosure = row.props.children[1]
      expect(disclosure.type).toBe('details')
      return { row: row.key, disclosure: disclosure.key }
    }
    const before = first([early])
    expect(first([{ ...early, purchase_lots: early.purchase_lots.map(lot => ({ ...lot })) }])).toEqual(before)
    expect(first([{ ...early, purchase_lots: [{ ...early.purchase_lots[0], occurred_on: '2026-10-02' }] }]).disclosure).not.toBe(before.disclosure)
    const after = first([later, early])
    expect(after.row).toBe(before.row)
    expect(after.disclosure).not.toBe(before.disclosure)
    const html = await loadWire({ ...validDashboard, realized_gross_pnl_yen: 19_000, executions: [later, early] }, ExecutionHistoryPage)
    const rows = executionRows(html)
    expect(rows.map(row => renderedText(row[3][1]))).toEqual(['+￥12,000', '+￥7,000'])
    expect(rows.map(row => renderedText(row[1][1]))).toEqual(['1,110円', '1,110円'])
    expect(rows.map(row => renderedText(row[2][1]))).toEqual(['100', '100'])
    const disclosures = [...html.matchAll(/<details\b[^>]*>([\s\S]*?)<\/details>/g)].map(([, body]) => body)
    expect(disclosures).toHaveLength(2)
    expect(renderedText(disclosures[0])).toContain('買付単価 990円')
    expect(renderedText(disclosures[0])).toContain('損益率（取得額比） +12.1%')
    expect(renderedText(disclosures[1])).toContain('買付単価 1,040円')
    expect(renderedText(disclosures[1])).toContain('損益率（取得額比） +6.7%')
    const labels = disclosures.map(body => body.match(/<span class="sr-only">([^<]+)<\/span>/)?.[1])
    expect(labels).toEqual(['（2331、2026-10-16、一覧1件目）', '（2331、2026-10-16、一覧2件目）'])
  })

  it('lets an exited security open exact-code research and preserves the execution history on return', async () => {
    const html = await loadWire({ ...validDashboard, holdings: [], reservations: [], executions: [
      { ...sale, ticker: '130A', company_name: '合成売却済み企業' },
    ] }, ExecutionHistoryPage)
    const row = executionRows(html)[0]
    const identity = row[0][1]
    const href = identity.match(/href="([^"]+)"/)?.[1]
    expect(href).toBe('/opportunities/jp?ticker=130A')
    expect(identity).toContain('130A の調査レポートを探す')
    expect(identity).toContain('合成売却済み企業')
    expect(identity).toContain('min-h-11')
    expect(row.slice(1).every(([, value]) => !value.includes('<a'))).toBe(true)
    expect(html).toContain('買付明細')
    const previous = '/portfolio/executions'
    const router = createMemoryRouter([
      { path: previous, element: null },
      { path: '/opportunities/:market', element: null },
    ], { initialEntries: [previous] })
    try {
      await router.navigate(href!)
      expect(router.state.location.search).toBe('?ticker=130A')
      expect(shouldStartAtTop(previous, router.state.location, router.state.historyAction)).toBe(true)
      await router.navigate(-1)
      expect(router.state.location.pathname).toBe(previous)
      expect(shouldStartAtTop('/opportunities/jp', router.state.location, router.state.historyAction)).toBe(false)
    } finally { router.dispose() }
  })

  it('reserves the history title row while loading without the sale information button', () => {
    const html = render(ExecutionHistoryPage)
    expect(html).toMatch(/<header[^>]*class="[^"]*min-h-11[^"]*"[^>]*>[\s\S]*?約定履歴<\/h1>/)
    expect(html).not.toContain('売却損益の説明')
  })

  it('puts the sale basis behind the shared information button in the page header', async () => {
    const info = vi.spyOn(infoHint, 'InfoHint')
    try {
      const html = await loadWire({ ...validDashboard, executions: [sale, buy] }, ExecutionHistoryPage)
      const header = html.match(/<header[^>]*class="[^"]*min-h-11[^"]*"[^>]*>[\s\S]*?約定履歴<\/h1>[\s\S]*?<\/header>/)?.[0] ?? ''
      expect(header).toContain('aria-label="売却損益の説明"')
      expect(header).toContain('size-11')
      expect(html).not.toContain('古い買付から順に売却したものとして計算しています。')
      expect(info.mock.calls.some(([props]) => props.label === '売却損益'
        && props.children === '古い買付から順に売却したものとして計算しています。税・手数料控除前で、証券口座の損益や税務上の損益とは異なる場合があります。')).toBe(true)
    } finally { info.mockRestore() }
  })

  it('shows original lot price and sale-time share quantity without using the price to invent the split-adjusted cost', async () => {
    const html = await loadWire({ ...validDashboard, executions: [{
      ...sale, gross_pnl_yen: 74_449, purchase_lots: [
        { occurred_on: '2026-10-01', price_yen: '1000.25', quantity: '41/2', cost_yen: 4_007, converted: true },
        { occurred_on: '2026-10-08', price_yen: '885.5', quantity: '79.5', cost_yen: 45_000, converted: true },
      ],
    }] }, ExecutionHistoryPage)
    expect(renderedText(html)).toContain('数量 41/2（売却時換算）買付単価 1,000.25円（買付時）取得額 ￥4,007')
    expect(html).toMatch(/class="type-numeric">41\/2<\/span>/)
    expect(renderedText(html)).toContain('数量 79.5（売却時換算）買付単価 885.5円（買付時）')
    expect(html).not.toContain('￥20,505')
    expect(renderedText(html)).toContain('損益率（取得額比） +151.9%')
  })

  it('keeps recorded history independent of the market valuation status', async () => {
    const html = await loadWire({ ...validDashboard, valuation_error: 'synthetic market failure', executions: [buy] }, ExecutionHistoryPage)
    expect(renderedText(executionRows(html)[0][1][1])).toBe('1,150.12円')
    expect(html).not.toContain('<details')
    expect(html).not.toMatch(/古い買付から順に売却|税務上の損益|売却損益の説明/)
    expect(html).not.toMatch(/synthetic market failure|約定履歴を読み込めません/)
  })

  it('keeps a known zero and a loss distinct from the two nonnumeric states', async () => {
    const html = await loadWire({ ...validDashboard, executions: [
      { ...sale, price_yen: '931.29', gross_pnl_yen: 0 },
      { ...sale, ticker: '8929', occurred_on: '2026-10-15', price_yen: '918.95', gross_pnl_yen: -1_234 },
      { ...sale, gross_pnl_yen: null, purchase_lots: [] },
      { ...buy, price_yen: '1150.5', quantity: 1_234 },
    ] }, ExecutionHistoryPage)
    const rows = executionRows(html)
    const [flat, loss, unresolved] = rows.slice(0, 3).map(row => row[3][1])
    const [flatLabel, lossLabel, unresolvedLabel] = rows.map(row => row[0][1])
    for (const neutralSale of [flatLabel, unresolvedLabel]) {
      expect(neutralSale).toMatch(/<span data-slot="badge"[^>]*class="[^"]*\btext-muted-foreground\b[^"]*">売却<\/span>/)
      expect(neutralSale).not.toMatch(/text-(profit|loss)/)
    }
    expect(lossLabel).toMatch(/<span data-slot="badge"[^>]*class="[^"]*\btext-loss\b[^"]*">売却<\/span>/)
    expect(flat).toMatch(/class="[^"]*\btext-muted-foreground\b[^"]*">￥0<\/span>/)
    expect(loss).toMatch(/class="[^"]*\btext-loss\b[^"]*">-￥1,234<\/span>/)
    expect(unresolved).toContain('未確定')
    expect(rows[3].map(([label]) => label)).not.toContain('損益')
    expect(unresolved).not.toContain('￥0')
    expect(rows[3][2][1]).toBe('1,234')
    const details = [...html.matchAll(/<details\b[^>]*>([\s\S]*?)<\/details>/g)].map(([, body]) => body)
    expect(details).toHaveLength(2)
    expect(renderedText(details[0])).toContain('損益率（取得額比） 0.0%')
    expect(renderedText(details[1])).toContain('損益率（取得額比） -1.3%')
    expect(details[0]).toMatch(/損益率（取得額比） <span class="[^"]*text-muted-foreground/)
    expect(details[1]).toMatch(/損益率（取得額比） <span class="[^"]*text-loss/)
    const summaries = [...html.matchAll(/<summary[^>]*>([\s\S]*?)<\/summary>/g)].map(([, name]) => name)
    expect(summaries).toEqual([
      '買付明細<span class="sr-only">（2331、2026-10-16）</span>',
      '買付明細<span class="sr-only">（8929、2026-10-15）</span>',
    ])
  })

  it.each([[900, '+0.5%'], [-900, '-0.5%']] as const)('preserves exact half-step return for integer lot costs (%i)', async (pnl, expected) => {
    const html = await loadWire({ ...validDashboard, executions: [{
      ...sale, price_yen: String(2000 + pnl / 100), quantity: 100, gross_pnl_yen: pnl,
      purchase_lots: [{ ...sale.purchase_lots[0], price_yen: '2000', quantity: '100', cost_yen: 200_000 }],
    }] }, ExecutionHistoryPage)
    expect(renderedText(html)).toContain('損益率（取得額比） ' + expected)
  })

  it('keeps recorded gross profit without a fabricated rate when the acquisition cost is zero', async () => {
    const html = await loadWire({ ...validDashboard, executions: [{
      // Display-only synthetic converted basis with a zero allocated acquisition cost.
      ...sale, gross_pnl_yen: 123_456,
      purchase_lots: sale.purchase_lots.map(lot => ({ ...lot, cost_yen: 0, converted: true })),
    }] }, ExecutionHistoryPage)
    expect(renderedText(html)).toContain('+￥123,456')
    expect(html).toContain('買付明細')
    expect(html).not.toMatch(/損益率（取得額比）|Infinity|NaN/)
  })

  it.each([
    ['asset total', DashboardPage],
    ['individual sales', ExecutionHistoryPage],
  ] as const)('keeps the unmatched sale distinct from missing market prices in %s', async (_scope, Page) => {
    // Mirror the unmatched split case in tests/web/test_current_capital.py.
    const html = await loadWire({ ...validDashboard, realized_gross_pnl_yen: null, executions: [
      { ...sale, occurred_on: '2026-07-24', price_yen: '600', gross_pnl_yen: null, purchase_lots: [] },
      { ...sale, occurred_on: '2026-07-12', price_yen: '1100', gross_pnl_yen: 6_000, purchase_lots: [
        { occurred_on: '2026-07-01', price_yen: '1040', quantity: '100', cost_yen: 104_000, converted: false },
      ] },
    ] }, Page)
    if (Page === DashboardPage) {
      expect(html).toMatch(/>累積確定損益<\/p><p[^>]*>[^<]+<\/p><\/div><\/div><span[^>]*>未確定<\/span>/)
      expect(html).toContain('未評価: 2331')
      expect(html).toMatch(/2件 · 最新 <time[^>]*>2026-07-24<\/time>/)
    } else {
      const [late, early] = executionRows(html)
      expect(renderedText(late[1][1])).toBe('600円')
      expect(renderedText(late[3][1])).toBe('未確定')
      expect(renderedText(early[3][1])).toBe('+￥6,000')
      expect(renderedText(html)).toContain('損益率（取得額比） +5.8%')
    }
  })

  it('keeps a reported sale visible when an unresolved split prevents matching and computing gain', async () => {
    const html = await loadWire({ ...validDashboard, executions: [{
      ...sale, gross_pnl_yen: null, purchase_lots: [],
    }] }, ExecutionHistoryPage)
    const [identity, price, quantity, pnl] = executionRows(html)[0].map(([, value]) => value)
    expect(identity).toContain('売却')
    expect(renderedText(price)).toBe('1,234.56円')
    expect(quantity).toBe('100')
    expect(pnl).toContain('未確定')
    expect(pnl).not.toContain('￥')
    expect(html).not.toMatch(/<details|買付明細|約定履歴を読み込めません/)
  })
})
