import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { MemoryRouter } from 'react-router'
import { afterEach, describe, expect, it, vi } from 'vitest'

import { ApiError, fetchJson } from '../src/api/client'
import type { DashboardView } from '../src/api/types'
import { TooltipProvider } from '../src/components/ui/tooltip'
import { DashboardPage } from '../src/pages/DashboardPage'

const hooks = vi.hoisted(() => ({
  setDisplayed: vi.fn(),
  values: new Map<number, unknown>(),
  setters: [] as ReturnType<typeof vi.fn>[],
  effects: [] as (() => void)[],
}))
vi.mock('react-router', async original => ({
  ...await original<typeof import('react-router')>(), useOutletContext: () => hooks.setDisplayed,
}))
vi.mock('react', async original => ({
  ...await original<typeof import('react')>(),
  useState: (initial: unknown) => {
    const index = hooks.setters.length
    const setter = vi.fn()
    hooks.setters.push(setter)
    return [hooks.values.has(index) ? hooks.values.get(index) : typeof initial === 'function' ? initial() : initial, setter]
  },
  useEffect: (setup: () => void) => { hooks.effects.push(setup) },
}))
vi.mock('../src/api/client', async original => ({ ...await original<typeof import('../src/api/client')>(), fetchJson: vi.fn() }))

function dashboard(): DashboardView {
  return {
    generated_at: '2026-10-16T09:00:00+09:00', ledger_exists: true,
    ledger_error: null, ledger_as_of: null, valuation_error: null,
    holding_quantity_unresolved: false, valuation_as_of: null,
    total_capital_yen: null, available_cash_yen: null, reserved_cash_yen: null,
    holdings_market_value_yen: null, deployed_cost_yen: null,
    unrealized_pnl_yen: null, unrealized_pnl_pct: null,
    realized_gross_pnl_yen: null, cash_pct: null, reserved_pct: null, deployed_pct: null,
    holdings: [], reservations: [], warnings: [],
  }
}
const pendingBuy: DashboardView['reservations'][number] = {
  reservation_id: 'reservation-8929-pending', side: 'buy', ticker: '8929', sector: '不動産業',
  remaining_quantity: 100, price_guard_yen: '1190', reserved_yen: 119_000,
  expires_at: '2026-07-31T15:30:00+09:00', expiry_label: '2026-07-31', route_label: null,
}

function render(): string {
  const page = DashboardPage()
  return renderToStaticMarkup(createElement(TooltipProvider, null,
    createElement(MemoryRouter, null, page),
  ))
}
// Exercise the page's read effects and rerender with their results, without depending
// on whether a read's error and response share a React state slot.
async function renderAfterReads(settled = 2): Promise<string> {
  render()
  hooks.effects[0]()
  await vi.waitFor(() => {
    expect(hooks.setters.reduce((n, setter) => n + setter.mock.calls.length, 0)).toBe(settled)
  })
  hooks.setters.forEach((setter, index) => {
    if (setter.mock.calls.length) hooks.values.set(index, setter.mock.lastCall![0])
  })
  hooks.setters = []
  hooks.effects = []
  return render()
}

function failOutcomes(source: string, message: string) {
  if (source === 'request') vi.mocked(fetchJson).mockRejectedValueOnce(new Error(message))
  else vi.mocked(fetchJson).mockResolvedValueOnce({ error: message, outcomes: [] })
}

afterEach(() => {
  vi.resetAllMocks()
  hooks.values.clear()
  hooks.setters = []
  hooks.effects = []
  vi.unstubAllGlobals()
})

it.each(['invalid ledger', ''])('does not describe an unreadable ledger as an empty portfolio (%s)', ledgerError => {
  hooks.values.set(0, { ...dashboard(), ledger_error: ledgerError })
  const html = render()
  expect(html).toContain('資産・保有・未約定注文を確認できません')
  expect(html).toContain(ledgerError)
  expect(html).not.toContain('保有銘柄はありません')
  expect(html).not.toContain('銘柄を保有')
  expect(html).not.toContain('資産と損益')
  expect(html).not.toContain('前回実行からの変化')
})

it.each(['obsolete market SQLite schema', 'file is not a database'])(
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
    hooks.values.set(0, data)
    const html = render()
    expect(html).toContain('市場評価を読み込めません')
    expect(html).toContain(valuationError)
    expect(html).toContain('資産と損益')
    expect(html).toContain('￥10,190,500')
    expect(html).toContain('￥119,000')
    expect(html).toContain('+￥6,000')
    expect(html).toContain('2331')
    expect(html).toContain('8929')
    expect(html).toContain('100 株')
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

it('shows a rounded threshold breach caused by a pending buy, not a confirmed holding', () => {
  // Ledger: 100 shares reserved at 1000.01 against 1M cash, no fill or shares held.
  hooks.values.set(0, {
    ...dashboard(), total_capital_yen: 1_000_000, available_cash_yen: 899_999,
    holdings_market_value_yen: 0, reserved_cash_yen: 100_001, holdings: [],
    reservations: [{ ...pendingBuy, price_guard_yen: '1000.01', reserved_yen: 100_001 }],
    warnings: [
      ...[['ticker', '8929'], ['sector', '不動産業'], ['common_factor', '不動産']].map(([scope, key]) =>
        ({ code: `portfolio.${scope}-concentration`, scope, key, actual_pct: 10, warning_pct: 10, overridden: false })),
      { code: 'portfolio.dry-powder', scope: 'dry_powder', key: 'portfolio', actual_pct: 90, warning_pct: 90, overridden: false },
    ],
  })
  const html = render()
  expect(html).toContain('保有銘柄はありません。')
  expect(html).toContain('未約定注文')
  expect(html).toContain('銘柄集中度 · 8929')
  expect(html).toContain('業種集中度 · 不動産業')
  expect(html).toContain('共通要因の集中度 · 不動産')
  expect(html.match(/保有時価＋買付予約額は総資産の10\.00%（目安 10\.00%）。丸め前は目安を超過。/g)).toHaveLength(3)
  expect(html).toContain('総資産の90.00%（目安 90.00%）。丸め前は目安未満。')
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
    hooks.values.set(0, data)
    hooks.values.set(1, { error: null, outcomes: [{
      outcome_id: 'retained-outcome', horizon: '1y', period_start_date: '2025-01-01',
      period_end_date: '2025-12-31', status: 'resolved', reason: null,
      portfolio_twr_pct: 10.2, benchmark_cumulative_return_pct: 8.2,
    }] })
    const html = render()
    expect(html).toContain('￥10,190,500')
    expect(html).toContain('￥119,000')
    expect(html).toContain('8929')
    expect(html).toContain('+10.2%')
    if (unresolved) {
      expect(html).toContain('全売却後の保有株数を確認できません')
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
  'rejects a dashboard missing the required %s without hiding outcomes', async field => {
    const payload: Partial<DashboardView> = dashboard()
    delete payload[field]
    const outcomes = { error: null, outcomes: [] }
    vi.mocked(fetchJson).mockResolvedValueOnce(payload).mockResolvedValueOnce(outcomes)
    const html = await renderAfterReads()
    expect(html).toContain('資産状況の表示データが不正です。')
    expect(hooks.setDisplayed).toHaveBeenLastCalledWith({
      source: 'dashboard', dates: { generated: 'error', ledger: 'error', valuation: 'error' },
    })
    expect(html).toContain('資産・保有・未約定注文を読み込めません')
    expect(html).toContain('運用成績はまだありません')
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
    hooks.values.set(0, data)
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

it('keeps portfolio information visible when the independent outcomes request fails', async () => {
  vi.mocked(fetchJson).mockResolvedValueOnce(dashboard())
  failOutcomes('request', 'outcomes unavailable')
  const html = await renderAfterReads()
  expect(html).toContain('資産と損益')
  expect(html).toContain('保有銘柄はありません')
  expect(html).not.toContain('運用成績を読み込んでいます')
  expect(html).toContain('運用成績を読み込めません')
  expect(html).not.toContain('Dashboard read error')
  expect(hooks.setDisplayed).toHaveBeenLastCalledWith({
    source: 'dashboard', dates: { generated: { dateTime: dashboard().generated_at }, ledger: 'missing', valuation: 'missing', mixedPrices: false },
  })
})

it('keeps the initial loading state while both requests are pending', () => {
  const html = render()
  expect(html).toContain('資産状況を読み込んでいます')
  expect(html).not.toContain('資産と損益')
  expect(html).not.toContain('運用成績はまだありません')
})

it('keeps portfolio information visible while outcomes are pending', () => {
  hooks.values.set(0, dashboard())
  const html = render()
  expect(html).toContain('資産と損益')
  expect(html).toContain('保有銘柄はありません')
  expect(html).toMatch(/role="status"[^>]*>運用成績を読み込んでいます/)
  expect(html).not.toContain('運用成績はまだありません')
})

it.each([{ outcomes: [] }, { outcomes: [{
  outcome_id: 'retained-outcome', horizon: '1y', period_start_date: '2025-01-01',
  period_end_date: '2025-12-31', status: 'resolved', reason: null,
  portfolio_twr_pct: 10.2, benchmark_cumulative_return_pct: 8.2,
}] }])('keeps readable outcomes visible while the portfolio request is pending (%j)', ({ outcomes }) => {
  hooks.values.set(1, { error: null, outcomes })
  const html = render()
  expect(html).toContain(outcomes.length ? '+10.2%' : '運用成績はまだありません')
  expect(html).toMatch(/role="status"[^>]*>資産状況を読み込んでいます/)
  expect(html).not.toContain('資産と損益')
  expect(html).not.toContain('保有銘柄はありません')
})

it.each(['request', 'saved-view'])('shows an outcomes %s error while the portfolio request is pending', async failure => {
  vi.mocked(fetchJson).mockImplementationOnce(() => new Promise(() => {}))
  failOutcomes(failure, 'outcomes unavailable')
  const html = await renderAfterReads(1)
  expect(html).toContain('運用成績を読み込めません')
  expect(html).toContain(failure === 'request' ? '再読み込みしてください。' : 'outcomes unavailable')
  expect(html).toMatch(/role="status"[^>]*>資産状況を読み込んでいます/)
  expect(html).not.toContain('資産と損益')
  expect(html).not.toContain('運用成績はまだありません')
})

it.each([{ outcomes: [] }, { outcomes: [{
  outcome_id: 'retained-outcome', horizon: '1y', period_start_date: '2025-01-01',
  period_end_date: '2025-12-31', status: 'resolved', reason: null,
  portfolio_twr_pct: 10.2, benchmark_cumulative_return_pct: 8.2,
}] }])('keeps readable outcomes visible when the portfolio request fails (%j)', async ({ outcomes }) => {
  vi.mocked(fetchJson).mockRejectedValueOnce(new ApiError(503, 'Service Unavailable'))
    .mockResolvedValueOnce({ error: null, outcomes })
  const html = await renderAfterReads()
  expect(html).toContain('資産・保有・未約定注文を読み込めません')
  expect(html).toContain('HTTP 503')
  expect(html).not.toContain('Service Unavailable')
  expect(html).toContain(outcomes.length ? '+10.2%' : '運用成績はまだありません')
  if (outcomes.length) expect(html).toContain('<time dateTime="2025-01-01">2025-01-01</time> ～ <time dateTime="2025-12-31">2025-12-31</time>')
  expect(html).not.toContain('資産と損益')
  expect(html).not.toContain('保有銘柄はありません')
})

it.each(['request', 'saved-view'])('shows both independent errors when the portfolio and outcomes %s fail', async source => {
  vi.mocked(fetchJson).mockRejectedValueOnce(new Error('portfolio unavailable'))
  failOutcomes(source, 'outcomes unavailable')
  const html = await renderAfterReads()
  expect(html).toContain('資産・保有・未約定注文を読み込めません')
  expect(html).toContain('運用成績を読み込めません')
  expect(html).not.toContain('portfolio unavailable')
  expect(html.includes('outcomes unavailable')).toBe(source === 'saved-view')
  expect(html).not.toContain('運用成績はまだありません')
  expect(html).not.toContain('保有銘柄はありません')
})

it('keeps the system timestamps out of portfolio content', () => {
  hooks.values.set(0, { ...dashboard(),
    generated_at: '2026-10-16T13:43:00Z',
    ledger_as_of: '2026-10-12T01:30:00Z',
    valuation_as_of: '2026-10-15',
  })
  const html = render()
  expect(html).toContain('資産と損益')
  expect(html).not.toMatch(/資産・保有・注文の集計|台帳最終記録|株価基準|2026-10-16 22:43|2026-10-12 10:30|2026-10-15/)
  expect(html).not.toContain('リアルタイム')
})

it('does not label an absent or unreadable ledger as an empty portfolio', () => {
  for (const ledgerError of [null, 'invalid ledger']) {
    hooks.values.set(0, { ...dashboard(), ledger_exists: false, ledger_error: ledgerError })
    hooks.setters = []
    const html = render()
    expect(html).not.toContain('保有銘柄はありません')
    expect(html).not.toContain('銘柄を保有')
  }
})

it.each(['request', 'saved-view'])('keeps assets visible during an outcomes %s error', async failure => {
  vi.mocked(fetchJson).mockResolvedValueOnce(dashboard())
  failOutcomes(failure, '保存済み運用成績を読み取れません。')
  const html = await renderAfterReads()
  expect(html).toContain('資産と損益')
  expect(html).toContain('運用成績を読み込めません')
  expect(html).toContain(failure === 'request' ? '再読み込みしてください。' : '保存済み運用成績を読み取れません。')
  expect(html).not.toContain('運用成績はまだありません')
})

it('describes a readable empty outcome store as no outcomes', () => {
  hooks.values.set(0, dashboard())
  hooks.values.set(1, { error: null, outcomes: [] })
  const html = render()
  expect(html).not.toContain('運用成績を読み込んでいます')
  expect(html).toContain('運用成績はまだありません')
  expect(html).not.toContain('運用成績を読み込めません')
})


it.each([
  { mode: 'retained-period', start: '2024-12-31', end: '2025-12-31' },
  { mode: 'current-period', start: '2025-10-15', end: '2026-10-15' },
])('shows the saved outcome period with the current portfolio ($mode)', ({ start, end }) => {
  hooks.values.set(0, { ...dashboard(), total_capital_yen: 12_345_678 })
  hooks.values.set(1, {
    error: null,
    outcomes: [{
      outcome_id: 'synthetic-outcome', horizon: '1y', period_start_date: start,
      period_end_date: end, status: 'resolved', reason: null,
      portfolio_twr_pct: 10.2, benchmark_cumulative_return_pct: 8.2,
    }],
  })
  const html = render()
  expect(html).toContain('￥12,345,678')
  expect(html).toContain('期間累計（税・費用は記録分のみ）')
  expect(html).toContain(`<time dateTime="${start}">${start}</time> ～ <time dateTime="${end}">${end}</time>`)
  expect(html).not.toContain('synthetic-outcome')
  expect(html).toContain('10.2%')
  expect(html).not.toContain('運用成績を読み込めません')
})

describe('wire-level read failures stay local to each saved view', () => {
  const validRow = {
    outcome_id: 'saved-fixture', horizon: '1y', period_start_date: '2025-01-01',
    period_end_date: '2025-12-31', status: 'resolved', reason: null,
    portfolio_twr_pct: 0, benchmark_cumulative_return_pct: null,
  }

  const validDashboard = {
    ...dashboard(), available_cash_yen: 123_456, reserved_cash_yen: 119_000,
    holdings: [{
      ticker: '2331', company_name: '合成保有', sector: 'サービス業', quantity: 100,
      deployed_cost_yen: 99_000, market_price_yen: null, market_price_as_of: null,
      market_value_yen: null, unrealized_pnl_yen: null, unrealized_pnl_pct: null,
    }],
    reservations: [pendingBuy],
  } satisfies DashboardView

  async function loadWireViews(outcomesWire: string, dashboardPayload: unknown = validDashboard): Promise<string> {
    // Keep the real JSON parser and its response→effect→render path. Only fetch is local.
    const actual = await vi.importActual<typeof import('../src/api/client')>('../src/api/client')
    vi.mocked(fetchJson).mockImplementation(actual.fetchJson)
    vi.stubGlobal('localStorage', { getItem: () => null })
    vi.stubGlobal('fetch', vi.fn(async (path: string) => {
      if (path === '/api/dashboard') return Response.json(dashboardPayload)
      if (path === '/api/outcomes') return new Response(outcomesWire, {
        status: 200, headers: { 'Content-Type': 'application/json' },
      })
      throw new Error('unexpected fixture request')
    }))
    return renderAfterReads()
  }

  it.each([
    ['ledger_exists', undefined], ['ledger_exists', 'false'],
    ['generated_at', undefined], ['generated_at', null], ['generated_at', '0'],
    ['ledger_as_of', undefined], ['valuation_as_of', undefined],
    ['available_cash_yen', undefined], ['cash_pct', '0'], ['valuation_error', undefined],
    ['holdings', [{ ...validDashboard.holdings[0], market_price_yen: '' }]],
    ['reservations', [{ ...pendingBuy, remaining_quantity: undefined }]],
    ['warnings', [{ code: 'sample', scope: 'ticker', key: '2331', actual_pct: null, warning_pct: 10, overridden: false }]],
    ['holdings', undefined], ['holdings', {}], ['holdings', [null]],
    ['warnings', undefined], ['warnings', null], ['warnings', [null]],
    ['reservations', undefined], ['reservations', ''], ['reservations', [null]],
  ] as const)('preserves saved outcomes after HTTP 200 with dashboard %s=%s', async (field, value) => {
    // Response.json omits properties set to undefined, just as an incomplete stored view does.
    const html = await loadWireViews(JSON.stringify({ error: null, outcomes: [validRow] }), {
      ...validDashboard, [field]: value,
    })
    expect(html).toContain('資産・保有・未約定注文を読み込めません')
    expect(html).toContain('資産状況の表示データが不正です。')
    expect(html).not.toContain('資産台帳がありません。')
    expect(html).not.toContain('保有銘柄はありません。')
    expect(html).not.toMatch(/NaN|￥|資産と損益/)
    expect(html).toContain('<time dateTime="2025-12-31">2025-12-31</time>')
    expect(html).toContain('0.0%')
    expect(html).not.toContain('運用成績を読み込めません')
  })

  it('keeps an unpublished dashboard distinct from a broken response and never prints either response body', async () => {
    const actual = await vi.importActual<typeof import('../src/api/client')>('../src/api/client')
    vi.mocked(fetchJson).mockImplementation(actual.fetchJson)
    vi.stubGlobal('localStorage', { getItem: () => null })
    vi.stubGlobal('fetch', vi.fn(async (path: string) => path === '/api/dashboard'
      ? Response.json({ detail: 'view not found' }, { status: 404 })
      : new Response('<html>gateway</html>')))
    const html = await renderAfterReads()
    expect(html).toContain('まだ公開されていません。')
    expect(hooks.setDisplayed).toHaveBeenLastCalledWith({
      source: 'dashboard', dates: { generated: 'unpublished', ledger: 'unpublished', valuation: 'unpublished' },
    })
    expect(html).toContain('運用成績を読み込めません')
    expect(html).toContain('再読み込みしてください。')
    expect(html).not.toMatch(/資産台帳がありません|運用成績はまだありません|HTTP 404|gateway|Unexpected token/)
  })

  it('keeps explicit gaps distinct from a measured zero', async () => {
    const html = await loadWireViews(JSON.stringify({ error: null, outcomes: [validRow] }), {
      ...validDashboard, available_cash_yen: 0, cash_pct: null, reserved_cash_yen: 100_001,
      reservations: [{ ...pendingBuy, price_guard_yen: '1000.01', reserved_yen: 100_001 }],
    })
    expect(html).toContain('￥0')
    expect(html).toContain('￥1,000.01')
    expect(html).toContain('未評価: 2331')
    expect(html).toContain('<time dateTime="2025-12-31">2025-12-31</time>')
    expect(html).not.toMatch(/不正です|NaN/)
  })

  it('keeps an explicitly absent ledger distinct from an unreadable dashboard', async () => {
    const html = await loadWireViews(JSON.stringify({ error: null, outcomes: [validRow] }), {
      ...dashboard(), ledger_exists: false,
    })
    expect(html).toContain('資産台帳がありません。')
    expect(html).not.toMatch(/配分データなし|資産と損益|台帳なし|総資産/)
    expect(html).not.toContain('資産・保有・未約定注文を読み込めません')
    expect(html).toContain('<time dateTime="2025-12-31">2025-12-31</time>')
  })

  it.each([
    ['null envelope', 'null'],
    ['the other view', '{"generated_at":"2026-11-22T18:00:00+09:00","holdings":[]}'],
    ['null row', '{"error":null,"outcomes":[null]}'],
    ['missing error in empty envelope', '{"outcomes":[]}'],
    ['missing error in nonempty envelope', JSON.stringify({ outcomes: [validRow] })],
    ['invalid return', JSON.stringify({ error: null, outcomes: [{ ...validRow, portfolio_twr_pct: '0' }] })],
    ['overflowing JSON number', JSON.stringify({ error: null, outcomes: [validRow] }).replace('"portfolio_twr_pct":0', '"portfolio_twr_pct":1e999')],
    ['invalid error shape', '{"error":{"invalid":true},"outcomes":[]}'],
  ])('preserves the other view after HTTP 200 with %s', async (_name, wire) => {
    const html = await loadWireViews(wire)
    expect(html).toContain('資産と損益')
    expect(html).toContain('￥123,456')
    expect(html).toContain('合成保有')
    expect(html).toContain('8929')
    expect(html).toContain('運用成績を読み込めません')
    expect(html).toContain('保存済み運用成績の表示データが不正です。')
    expect(html).not.toContain('運用成績はまだありません')
    expect(html).not.toContain('資産・保有・未約定注文を読み込めません')
  })

  it.each([
    { payload: { error: null, outcomes: [] }, text: '運用成績はまだありません' },
    { payload: { error: null, outcomes: [validRow] }, text: '0.0%' },
    { payload: { error: null, outcomes: [{ ...validRow, status: 'constructor' }] }, text: 'constructor' },
    { payload: { error: '保存済み運用成績を読み取れません。', outcomes: [] }, text: '保存済み運用成績を読み取れません。' },
  ])('keeps the current good envelope and a declared read error ($text)', async ({ payload, text }) => {
    const html = await loadWireViews(JSON.stringify(payload))
    expect(html).toContain(text)
    expect(html).toContain('￥123,456')
    expect(html).not.toContain('保存済み運用成績の表示データが不正です。')
  })
})
