import { createElement } from 'react'
import { renderToReadableStream, renderToStaticMarkup } from 'react-dom/server'
import { MemoryRouter } from 'react-router'
import type { TooltipContentProps } from 'recharts'
import { describe, expect, it, vi } from 'vitest'

import type { DashboardView, HoldingView, ReservationView } from '../src/api/types'
import { AllocationTooltip } from '../src/components/AllocationChart'
import { HoldingIdentity } from '../src/components/HoldingIdentity'
import { TooltipProvider } from '../src/components/ui/tooltip'
import { HoldingsTable, OutcomeCard, PendingOrdersCard, PortfolioAllocationCard } from '../src/pages/DashboardPage'

function holding(ticker: string): HoldingView {
  return {
    ticker, company_name: null, sector: 'test', quantity: 100,
    deployed_cost_yen: 100_000, market_price_yen: '1100',
    market_price_as_of: '2026-09-24', market_value_yen: 110_000,
    unrealized_pnl_yen: 10_000, unrealized_pnl_pct: 10,
  }
}

function dashboard(overrides: Partial<DashboardView> = {}): DashboardView {
  return {
    generated_at: '2026-09-24T20:00:00+09:00', ledger_exists: true,
    ledger_error: null, ledger_as_of: '2026-09-24T09:00:00+09:00', valuation_error: null,
    holding_quantity_unresolved: false,
    valuation_as_of: '2026-09-24',
    total_capital_yen: 210_000, holdings_market_value_yen: 110_000,
    available_cash_yen: 100_000, reserved_cash_yen: 0,
    realized_gross_pnl_yen: 136_100,
    deployed_cost_yen: 100_000, unrealized_pnl_yen: 10_000, unrealized_pnl_pct: 10,
    cash_pct: 47.62, reserved_pct: 0,
    deployed_pct: 52.38, holdings: [holding('8255')],
    reservations: [], warnings: [],
    ...overrides,
  }
}

function render(data: DashboardView): string {
  return renderToStaticMarkup(createElement(PortfolioAllocationCard, { data }))
}

describe('Dashboard valuation display', () => {
  it('keeps the asset amounts readable if the optional chart fails to load', async () => {
    vi.resetModules()
    const load = vi.fn(() => { throw new Error('synthetic chart load error') })
    vi.doMock('../src/components/AllocationChart', load)
    try {
      const { PortfolioAllocationCard: FreshCard } = await import('../src/pages/DashboardPage')
      const empty = renderToStaticMarkup(createElement(FreshCard, { data: dashboard({ total_capital_yen: null }) }))
      expect(empty).toContain('配分データなし')
      expect(load).not.toHaveBeenCalled()
      const stream = await renderToReadableStream(createElement(FreshCard, { data: dashboard() }))
      await stream.allReady
      const html = await new Response(stream).text()
      expect(load).toHaveBeenCalledOnce()
      expect(html).toContain('配分図を読み込めません。')
      expect(html).toContain('￥210,000')
      expect(html).toContain('￥110,000')
      expect(html).toContain('￥100,000')
      expect(html).not.toContain('配分データなし')
    } finally {
      vi.doUnmock('../src/components/AllocationChart')
      vi.resetModules()
    }
  })

  it('shows the allocation label and amount in the chart tooltip', () => {
    const payload: TooltipContentProps['payload'] = [{ name: 'holdings', value: 110_000, graphicalItemId: 'allocation' }]
    const html = renderToStaticMarkup(createElement(AllocationTooltip, { active: true, payload }))
    expect(html).toContain('保有株式')
    expect(html).toContain('￥110,000')
    expect(renderToStaticMarkup(createElement(AllocationTooltip, { active: false, payload }))).toBe('')
  })

  it('shows cash and reserved amounts separately in the chart tooltip', () => {
    const payload: TooltipContentProps['payload'] = [
      { name: 'available', value: 100_000, graphicalItemId: 'allocation' },
      { name: 'reserved', value: 20_000, graphicalItemId: 'allocation' },
    ]
    const html = renderToStaticMarkup(createElement(AllocationTooltip, { active: true, payload }))
    expect(html).toMatch(/>現金<\/span><span[^>]*>￥100,000</)
    expect(html).toMatch(/>予約<\/span><span[^>]*>￥20,000</)
  })

  it('shows actual zero in the chart tooltip without converting unavailable values to yen', () => {
    const invalid = [
      { name: 'available', value: null, graphicalItemId: 'allocation' },
      { name: 'reserved', value: '', graphicalItemId: 'allocation' },
      { name: 'invalid', value: Number.NaN, graphicalItemId: 'allocation' },
    ] as unknown as TooltipContentProps['payload']
    const payload: TooltipContentProps['payload'] = [
      { name: 'holdings', value: 0, graphicalItemId: 'allocation' },
      ...invalid,
    ]
    const html = renderToStaticMarkup(createElement(AllocationTooltip, { active: true, payload }))
    expect(html).toContain('保有株式')
    expect(html).toContain('￥0')
    expect(html).not.toMatch(/現金|予約|invalid|NaN/)
    expect(renderToStaticMarkup(createElement(AllocationTooltip, { active: true, payload: invalid }))).toBe('')
  })

  it('labels ledger cash and returns without claiming settlement or unreported costs', () => {
    const allocation = render(dashboard())
    const outcomes = renderToStaticMarkup(createElement(OutcomeCard, { outcomes: [] }))
    expect(allocation).toMatch(/<p[^>]*>現金<\/p>/)
    expect(allocation).not.toContain('台帳の未予約現金')
    expect(allocation).toContain('受渡未照合')
    expect(allocation).not.toContain('購入余力')
    expect(outcomes).not.toContain('期間累計')
    expect(outcomes).toContain('公開済みの運用成績はまだありません。')
  })

  it('labels multi-year time-weighted and benchmark returns as cumulative, not annualized', () => {
    const html = renderToStaticMarkup(createElement(OutcomeCard, { outcomes: [{
      outcome_id: 'synthetic-outcome', horizon: '3y',
      period_start_date: '2023-09-24', period_end_date: '2026-09-24',
      status: 'resolved', reason: null,
      portfolio_twr_pct: 33.1, benchmark_cumulative_return_pct: -2.5,
    }] }))
    expect(html).toMatch(/時間加重収益率<\/dt>\s*<dd[^>]*><span[^>]*>\+33\.1%/)
    expect(html).toMatch(/配当込み TOPIX<\/dt>\s*<dd[^>]*><span[^>]*>-2\.5%/)
    expect(html).toContain('期間累計（税・費用は記録分のみ）')
    expect(html).not.toMatch(/text-(?:profit|loss)\b/)
  })

  it.each([
    ['insufficient_portfolio_history', '比較期間の運用履歴が足りません。'],
    ['missing_market_price', '期間中の評価に必要な株価がありません。'],
    ['unrecognized_reason', '記録された理由の詳細は表示できません。'],
  ])('explains an unresolved outcome without turning missing returns into zero (%s)', (reason, explanation) => {
    const html = renderToStaticMarkup(createElement(OutcomeCard, { outcomes: [{
      outcome_id: 'sample', horizon: '1y', period_start_date: '2025-09-24', period_end_date: '2026-09-24',
      status: 'unresolved', reason, portfolio_twr_pct: null, benchmark_cumulative_return_pct: 0,
    }] }))
    expect(html).toContain('未確定')
    expect(html).toContain(explanation)
    expect(html).not.toContain(reason)
    expect(html).toMatch(/時間加重収益率<\/dt>\s*<dd[^>]*><span[^>]*>—</)
    expect(html).toMatch(/配当込み TOPIX<\/dt>\s*<dd[^>]*><span[^>]*>0.0%</)
  })

  it('shows pending buy and sell orders without treating sell proceeds as reserved cash', () => {
    const reservations: ReservationView[] = [
      { reservation_id: 'buy', side: 'buy', ticker: '1111', sector: '情報・通信業', remaining_quantity: 200, price_guard_yen: '1000', reserved_yen: 200000, expires_at: '2026-10-16T15:30:00+09:00', expiry_label: '今週中', route_label: '取引所（自動振分）' },
      { reservation_id: 'sell', side: 'sell', ticker: '2222', sector: '情報・通信業', remaining_quantity: 100, price_guard_yen: '900', reserved_yen: 0, expires_at: '2026-10-16T15:30:00+09:00', expiry_label: '今週中', route_label: '取引所（自動振分）' },
    ]
    const html = renderToStaticMarkup(createElement(TooltipProvider, null,
      createElement(MemoryRouter, null, createElement(PendingOrdersCard, { reservations, generatedAt: '2026-10-16T06:00:00Z' })),
    ))
    expect(html).toContain('未約定注文')
    expect(html).toMatch(/買[\s\S]*1111/)
    expect(html).toMatch(/売[\s\S]*2222/)
    expect(html).toContain('￥200,000')
    expect(html).not.toContain('￥90,000')
    expect(html.match(/今週中/g)).toHaveLength(2)
    expect(html.match(/取引所（自動振分）/g)).toHaveLength(2)
  })

  it('distinguishes passed deadlines using the generated view, not now or a reported expiry label', () => {
    const base: ReservationView = {
      reservation_id: 'base', side: 'buy', ticker: '1111', sector: '合成',
      remaining_quantity: 100, price_guard_yen: '1000', reserved_yen: 100000,
      expires_at: null, expiry_label: '今週中', route_label: null,
    }
    const reservations = [
      { ...base, reservation_id: 'passed', ticker: '1111', expires_at: '2026-10-16T06:29:59Z' },
      { ...base, reservation_id: 'at-cutoff', ticker: '6666', expires_at: '2026-10-16T06:30:00Z' },
      { ...base, reservation_id: 'future', ticker: '2222', expires_at: '2026-10-16T06:31:00Z' },
      { ...base, reservation_id: 'label-only', ticker: '3333' },
      { ...base, reservation_id: 'time-only', ticker: '4444', expiry_label: null, expires_at: '2026-10-15T16:30:00Z' },
      { ...base, reservation_id: 'no-deadline', ticker: '5555', expiry_label: null },
    ]
    const html = renderToStaticMarkup(createElement(TooltipProvider, null, createElement(
      PendingOrdersCard, { reservations, generatedAt: '2026-10-16T15:30:00+09:00' },
    )))
    const rows = html.match(/<tr[^>]*>[\s\S]*?<\/tr>/g) ?? []
    const row = (ticker: string) => rows.find(value => value.includes('>' + ticker + '<'))
    expect(row('1111')).toContain('期限経過・結果未確認')
    expect(row('6666')).toContain('期限経過・結果未確認')
    expect(row('2222')).not.toContain('期限経過・結果未確認')
    expect(row('3333')).not.toContain('期限経過・結果未確認')
    expect(row('4444')).toContain('<time dateTime="2026-10-15T16:30:00Z">2026-10-16 01:30 JST</time>')
    expect(row('4444')).not.toContain('未指定')
    expect(row('4444')).toContain('期限経過・結果未確認')
    expect(row('5555')).toContain('未指定')
    expect(row('5555')).not.toContain('期限経過・結果未確認')
    for (const ticker of ['1111', '2222', '3333']) {
      expect(row(ticker)).toContain('￥100,000')
      expect(row(ticker)).toContain('今週中')
    }
  })

  it('shows complete assets, unrealized P&L and allocation without system timestamps', () => {
    const html = render(dashboard())
    expect(html).not.toContain('株価基準')
    expect(html).toContain('￥210,000')
    expect(html).toContain('￥110,000')
    expect(html).toContain('+￥10,000')
    expect(html).toMatch(/評価損益[\s\S]*累積確定損益[\s\S]*\+￥136,100/)
    expect(html).toContain('台帳開始以来の売却損益・税／手数料控除前')
    expect(html).not.toContain('配分データなし')
    expect(html).not.toContain('未評価')
  })

  it.each([false, true])('keeps each close date on its own holding when dates differ (reverse: %s)', reverse => {
    const rows = [holding('1234'), { ...holding('8255'), market_price_as_of: '2026-09-25' }]
    const html = renderToStaticMarkup(createElement(TooltipProvider, null,
      createElement(MemoryRouter, null, createElement(HoldingsTable, {
        holdings: reverse ? rows.reverse() : rows, warnings: [], quantityUnresolved: false,
        unrealizedPnlYen: 20_000, unrealizedPnlPct: 10,
      })),
    ))
    expect(html).not.toContain('終値 <time')
    const rendered = html.match(/<tr[^>]*>[\s\S]*?<\/tr>/g) ?? []
    for (const { ticker, market_price_as_of: date } of rows) {
      const row = rendered.find(value => value.includes(`>${ticker}<`))
      expect(row).toContain(`株価基準 <time dateTime="${date}">${date}</time>`)
    }
  })

  it('keeps the server total rather than summing individually rounded positions', () => {
    const holdings = ['1234', '5678'].map(ticker => ({
      ...holding(ticker), quantity: 25, market_price_yen: '400.1', deployed_cost_yen: 10_000,
      market_value_yen: 10_003, unrealized_pnl_yen: 3, unrealized_pnl_pct: 0.03,
    }))
    const data = dashboard({
      holdings, holdings_market_value_yen: 20_005, deployed_cost_yen: 20_000, total_capital_yen: 120_005,
      unrealized_pnl_yen: 5, unrealized_pnl_pct: 0.025,
    })
    const allocation = render(data)
    expect(allocation).toContain('￥120,005')
    expect(allocation).toContain('+￥5')
    expect(allocation).not.toContain('+￥6')
    const positions = renderToStaticMarkup(createElement(TooltipProvider, null,
      createElement(MemoryRouter, null, createElement(HoldingsTable, {
        holdings, warnings: [], quantityUnresolved: false,
        unrealizedPnlYen: data.unrealized_pnl_yen, unrealizedPnlPct: data.unrealized_pnl_pct,
      })),
    ))
    expect(positions.match(/￥10,003/g)).toHaveLength(2)
    expect(positions).toContain('￥400.1')
    const headers = [...positions.matchAll(/<th\b[^>]*>(.*?)<\/th>/g)].map(match => match[1])
    expect(headers.slice(0, 4)).toEqual(['銘柄', '評価額 / 損益', '価格', '数量'])
    expect(positions).not.toContain('2026-09-24')
    const row = positions.match(/<tbody[^>]*><tr[^>]*>(.*?)<\/tr>/)?.[1] ?? ''
    const cells = [...row.matchAll(/<td\b[^>]*>(.*?)<\/td>/g)].map(match => match[1])
    expect(cells[0]).toContain('￥10,003')
    expect(cells[1]).toContain('￥400.1')
    expect(cells[2]).toBe('25')
    expect(positions).toContain('+￥5')
    expect(positions).not.toContain('+￥6')
  })

  it.each([
    ['40000', 100, 3_999_999, 4_000_000, 1, 100 / 3_999_999, '0%超'],
    ['40000', 100, 4_000_001, 4_000_000, -1, -100 / 4_000_001, '0%未満'],
    ['40000', 100, 4_000_000, 4_000_000, 0, -0, '0.0%'],
    ['79.9', 5, 400, 400, 0, -0.125, '-0.1%'],
    ['80.0', 5, 400, 400, 0, 0, '0.0%'],
    ['80.1', 5, 400, 401, 1, 0.125, '+0.1%'],
    ['2003', 100, 200_000, 200_300, 300, 0.15, '+0.2%'],
    ['1997', 100, 200_000, 199_700, -300, -0.15, '-0.2%'],
    ['4001', 100, 400_000, 400_100, 100, 0.025, '+0.025%'],
    ['3999', 100, 400_000, 399_900, -100, -0.025, '-0.025%'],
    ['202.50', 25, 5_010, 5_063, 53, 1.0479041916167664, '+1.0%'],
    ['20209.8', 5, 100_000, 101_049, 1_049, 1.049, '+1.0%'],
  ] as const)('renders the supplied return without a second rounding at a %s yen mark', (price, quantity, cost, value, yen, pct, label) => {
    const data = {
      ...dashboard(), holdings_market_value_yen: value, deployed_cost_yen: cost,
      total_capital_yen: 100_000 + value,
      unrealized_pnl_yen: yen, unrealized_pnl_pct: pct,
      holdings: [{
        ...holding('8255'), quantity, deployed_cost_yen: cost,
        market_price_yen: price, market_value_yen: value, unrealized_pnl_yen: yen, unrealized_pnl_pct: pct,
      }],
    }
    expect(render(data)).toContain(`取得原価比 ${label}`)
    const table = renderToStaticMarkup(createElement(TooltipProvider, null,
      createElement(MemoryRouter, null, createElement(HoldingsTable, {
        holdings: data.holdings, warnings: [], quantityUnresolved: false,
        unrealizedPnlYen: data.unrealized_pnl_yen, unrealizedPnlPct: data.unrealized_pnl_pct,
      })),
    ))
    const aggregate = table.match(/評価損益 合計<\/span><span[^>]*>[^<]+<\/span><span[^>]*>([^<]+)</)
    expect(aggregate?.[1]).toBe(label)
    const rows = table.match(/<tbody[^>]*>(.*)<\/tbody>/)?.[1]
    expect(rows).toContain(`>${label}</span>`)
  })

  it('places tappable sector icons before each ticker without a separate sector column', () => {
    const holdings = [
      { ...holding('130A'), sector: '情報･通信業', company_name: '情報通信の合成企業' },
      { ...holding('8255'), sector: '小売業' },
      { ...holding('9999'), sector: '独自分類' },
    ]
    const html = renderToStaticMarkup(createElement(TooltipProvider, null,
      createElement(HoldingsTable, {
        holdings, warnings: [], quantityUnresolved: false, unrealizedPnlYen: null, unrealizedPnlPct: null,
      }),
    ))
    expect(html).not.toContain('>業種</th>')
    const cells = [...html.matchAll(/<tr[^>]*><th[^>]*scope="row"[^>]*>(.*?)<\/th>/g)].map(match => match[1])
    expect(cells).toHaveLength(holdings.length)
    for (const [index, row] of holdings.entries()) {
      const cell = cells[index]
      expect(cell).toContain(`aria-label="${row.ticker} の業種：${row.sector}"`)
      expect(cell).toContain('aria-haspopup="dialog"')
      expect(cell).toMatch(/<button[^>]*><svg[^>]*aria-hidden="true"/)
      expect(cell).toContain(`>${row.ticker}</span>`)
      expect(cell.indexOf('</button>')).toBeLessThan(cell.indexOf(`>${row.ticker}</span>`))
    }
    expect(cells[0]).toContain('情報通信の合成企業')
    expect(new Set(cells.map(cell => cell.match(/<svg.*?<\/svg>/)?.[0])).size).toBe(3)
  })

  it('uses a distinct symbol for each TSE sector and a neutral fallback for custom labels', () => {
    const sectors = [
      '水産・農林業 鉱業 建設業 食料品 繊維製品 パルプ・紙 化学 医薬品 石油・石炭製品 ゴム製品 ガラス・土石製品',
      '鉄鋼 非鉄金属 金属製品 機械 電気機器 輸送用機器 精密機器 その他製品 電気・ガス業 陸運業 海運業 空運業',
      '倉庫・運輸関連業 情報・通信業 卸売業 小売業 銀行業 証券、商品先物取引業 保険業 その他金融業 不動産業 サービス業',
    ].join(' ').split(' ')
    function glyph(sector: string) {
      const html = renderToStaticMarkup(createElement(HoldingIdentity, { holding: { ...holding('130A'), sector } }))
      expect(html).toContain(`aria-label="130A の業種：${sector}"`)
      return html.match(/<svg.*?<\/svg>/)?.[0]
    }
    const symbols = new Set([...sectors, '独自分類'].map(glyph))
    expect(symbols).not.toContain(undefined)
    expect(symbols.size).toBe(34)
    expect(glyph('情報･通信業')).toBe(glyph('情報・通信業'))
    expect(glyph('証券・商品先物取引業')).toBe(glyph('証券、商品先物取引業'))
  })

  it('names one unvalued holding without a cash-only chart or partial total', () => {
    const valued = Array.from({ length: 8 }, (_, index) => holding(`${1000 + index}`))
    const unvalued = {
      ...holding('8255'), market_price_yen: null, market_price_as_of: null,
      market_value_yen: null, unrealized_pnl_yen: null, unrealized_pnl_pct: null,
    }
    const html = render(dashboard({
      holdings: [...valued, unvalued], valuation_as_of: null,
      total_capital_yen: null, holdings_market_value_yen: null, unrealized_pnl_yen: null, unrealized_pnl_pct: null,
      available_cash_yen: 3_507_000, reserved_cash_yen: 0,
      cash_pct: null, deployed_pct: null,
    }))
    expect(html).toContain('未評価: 8255')
    expect(html).toContain('9 銘柄を保有')
    expect(html).not.toContain('保有株数は未照合')
    expect(html).toContain('総資産・評価損益・資産配分を表示できません')
    expect(html).toContain('配分データなし')
    expect(html.match(/>未評価<\/span>/g)).toHaveLength(3)
    expect(html).toContain('>￥3,507,000<')
    expect(html).toContain('>+￥136,100<')
    expect(html).toContain('>￥0<')
    expect(html).not.toContain('￥880,000')
    expect(html).not.toContain('株価基準 2026-09-24')
  })

  it('keeps zero cash or reservation as complete data', () => {
    for (const [available, reserved] of [[0, 100_000], [100_000, 0]]) {
      const html = render(dashboard({ available_cash_yen: available, reserved_cash_yen: reserved }))
      expect(html).not.toContain('配分データなし')
      expect(html).toContain('￥0')
    }
  })

  it('describes ticker concentration on the ledger exposure basis without suggesting an additional purchase', () => {
    const html = renderToStaticMarkup(createElement(TooltipProvider, null,
      createElement(MemoryRouter, null, createElement(HoldingsTable, {
        quantityUnresolved: false,
        holdings: [holding('1234')],
        unrealizedPnlYen: 10_000, unrealizedPnlPct: 10,
        warnings: [{ code: 'portfolio.ticker-concentration', scope: 'ticker', key: '1234',
          actual_pct: 30, warning_pct: 20, overridden: false }],
      })),
    ))
    expect(html).toContain('銘柄集中度 · 1234')
    expect(html).toContain('保有時価＋買付予約額は総資産の30.00%（目安 20.00%）。')
    expect(html).not.toContain('丸め前')
    expect(html).not.toContain('追加購入')
  })

  it('requires the total as well as every allocation part', () => {
    const html = render(dashboard({ total_capital_yen: null }))
    expect(html).toContain('配分データなし')
    expect(html).not.toContain('￥210,000')
  })

  it('distinguishes a measured empty account from unknown, unresolved or rounded holdings', () => {
    const empty = dashboard({
      holdings: [], total_capital_yen: 0, holdings_market_value_yen: 0,
      available_cash_yen: 0, reserved_cash_yen: 0, deployed_cost_yen: 0,
      valuation_as_of: null, unrealized_pnl_yen: 0, unrealized_pnl_pct: null,
      cash_pct: null, deployed_pct: null, reserved_pct: null,
    })
    const known = render(empty)
    expect(known).toContain('配分対象なし')
    expect(known).not.toContain('配分データなし')
    expect(known).toContain('￥0')
    for (const uncertain of [
      { reserved_cash_yen: null }, { total_capital_yen: null },
      { valuation_error: '市場評価を読み取れません。' }, { holding_quantity_unresolved: true },
      { holdings: [{ ...holding('8255'), quantity: 1, market_price_yen: '0.4', market_value_yen: 0 }] },
    ]) {
      const result = render({ ...empty, ...uncertain })
      expect(result).toContain('配分データなし')
      expect(result).not.toContain('配分対象なし')
    }
  })

  it('shows a cash-only account with zero equity value', () => {
    const html = render(dashboard({
      holdings: [], holdings_market_value_yen: 0, deployed_cost_yen: 0, unrealized_pnl_yen: 0, unrealized_pnl_pct: null,
      valuation_as_of: null, total_capital_yen: 100_000,
      deployed_pct: 0, cash_pct: 100,
    }))
    expect(html).toContain('￥100,000')
    expect(html).toContain('+￥136,100')
    expect(html).not.toContain('配分データなし')
    expect(html).not.toContain('未評価')
    expect(html).not.toContain('株価基準')
  })

  it('uses gold text for positive valuation only, with distinct loss, zero and unavailable text', () => {
    for (const [yen, pct, tone, label] of [
      [10_000, 10, 'text-profit', '+￥10,000'],
      [-10_000, -8.33, 'text-loss', '-￥10,000'],
      [0, 0, 'text-muted-foreground', '￥0'],
      [null, null, 'text-muted-foreground', '—'],
    ] as const) {
      const html = render(dashboard({ unrealized_pnl_yen: yen, unrealized_pnl_pct: pct }))
      const amount = html.match(/評価損益<\/span><span class="([^"]+)">([^<]+)<\/span>/)
      expect(amount?.[1]).toContain(tone)
      expect(amount?.[1]).not.toMatch(/bg-|ring-/)
      expect(amount?.[2]).toBe(label)
    }
  })

  it('distinguishes negative and zero realized amounts from explicit unknown', () => {
    for (const [value, expected] of [[-3_000, '-￥3,000'], [0, '￥0'], [null, '—']] as const) {
      const html = render(dashboard({ realized_gross_pnl_yen: value }))
      expect(html).toContain('累積確定損益')
      expect(html).toContain(expected)
    }
  })

  it('gives each held stock a native row header across dated and unvalued prices', () => {
    const html = renderToStaticMarkup(createElement(TooltipProvider, null,
      createElement(MemoryRouter, null, createElement(HoldingsTable, {
        quantityUnresolved: false,
        unrealizedPnlYen: null, unrealizedPnlPct: null,
        holdings: [
          { ...holding('1234'), company_name: '終値ありの合成企業' },
          { ...holding('8255'), company_name: '未評価の合成企業', market_price_yen: null, market_price_as_of: null,
            market_value_yen: null, unrealized_pnl_yen: null, unrealized_pnl_pct: null },
        ],
        warnings: [],
      })),
    ))
    const body = html.match(/<tbody[^>]*>(.*?)<\/tbody>/)?.[1] ?? ''
    const rows = [...body.matchAll(/<tr[^>]*>(.*?)<\/tr>/g)].map(([, row]) => row)
    expect(rows).toHaveLength(2)
    for (const [index, [ticker, company]] of [['1234', '終値ありの合成企業'], ['8255', '未評価の合成企業']].entries()) {
      const row = rows[index]
      const headers = [...row.matchAll(/<th[^>]*scope="row"[^>]*>(.*?)<\/th>/g)]
      expect(headers).toHaveLength(1)
      expect(headers[0][1]).toContain(`>${ticker}</span>`)
      expect(headers[0][1]).toContain(`>${company}</span>`)
      expect(row).toContain(`href="https://www.tradingview.com/chart/?symbol=TSE%3A${ticker}"`)
    }
    expect(rows[0]).toContain('株価基準 <time dateTime="2026-09-24">2026-09-24</time>')
    expect(rows[1]).toContain('終値</span>未評価')
    expect(rows[1]).not.toContain('<time')
    expect(html).toContain('平均取得')
    expect(html).toContain('終値')
    expect(html).not.toContain('現在')
    expect(html).toContain('￥1,000')
    expect(html).toMatch(/評価損益 合計<\/span><span[^>]*>未評価/)
  })

})


it('preserves fractional holding prices and order guards while notionals remain whole yen', () => {
  const html = renderToStaticMarkup(createElement(TooltipProvider, null,
    createElement(MemoryRouter, null,
      createElement(HoldingsTable, {
        quantityUnresolved: false,
        unrealizedPnlYen: 0, unrealizedPnlPct: 0,
        holdings: [{ ...holding('1234'), quantity: 200, deployed_cost_yen: 210_500,
          market_price_yen: '1052.5', market_value_yen: 210_500,
          unrealized_pnl_yen: 0, unrealized_pnl_pct: 0 }], warnings: [],
      }),
      createElement(PendingOrdersCard, { generatedAt: '2026-10-16T06:00:00Z', reservations: [{
        reservation_id: 'fractional', side: 'buy', ticker: '2222', sector: 'test',
        remaining_quantity: 100, price_guard_yen: '1052.5', reserved_yen: 105_250,
        expires_at: null, expiry_label: null, route_label: null,
      }] }),
    ),
  ))
  expect(html.match(/￥1,052\.5/g)).toHaveLength(3)
  expect(html).toContain('￥210,500')
  expect(html).toContain('￥105,250')
  expect(html).not.toContain('￥1,053')
  expect(html).not.toContain('￥105,250.0')
})
