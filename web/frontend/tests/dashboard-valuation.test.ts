import { createElement, type ComponentProps } from 'react'
import { renderToReadableStream, renderToStaticMarkup } from 'react-dom/server'
import { MemoryRouter } from 'react-router'
import type { TooltipContentProps } from 'recharts'
import { describe, expect, it, vi } from 'vitest'

import type { DashboardView, HoldingView, ReservationView } from '../src/api/types'
import { AllocationTooltip } from '../src/components/AllocationChart'
import { PortfolioSecurityIdentity } from '../src/components/PortfolioSecurityIdentity'
import { TooltipProvider } from '../src/components/ui/tooltip'
import { HoldingsTable, PendingOrdersCard, PortfolioAllocationCard } from '../src/pages/DashboardPage'

const captureHint = vi.hoisted(() => vi.fn())
vi.mock('../src/components/ui/popover', async original => {
  const real = await original<typeof import('../src/components/ui/popover')>()
  return {
    ...real,
    PopoverContent: (props: ComponentProps<typeof real.PopoverContent>) => {
      captureHint(props)
      return createElement(real.PopoverContent, props)
    },
  }
})

function renderedText(html: string): string {
  return html.replace(/<[^>]+>/g, '')
}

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
    reservations: [], warnings: [], executions: [],
    ...overrides,
  }
}

function render(data: DashboardView): string {
  return renderToStaticMarkup(createElement(PortfolioAllocationCard, { data }))
}

describe('Dashboard valuation display', () => {
  it('keeps the existing info buttons at the right of asset labels and wrapping header totals', () => {
    const allocation = render(dashboard({ total_capital_yen: null }))
    const holdings = (quantityUnresolved: boolean) => renderToStaticMarkup(
      createElement(HoldingsTable, {
        holdings: [], warnings: [], quantityUnresolved,
        unrealizedPnlYen: 123_456_789, unrealizedPnlPct: 120.25,
      }),
    )
    const pending = renderToStaticMarkup(createElement(PendingOrdersCard, {
      reservations: [], generatedAt: '2026-09-24T20:00:00+09:00',
    }))
    const trigger = (label: string) => new RegExp(`<button[^>]*aria-label="${label}の説明"[^>]*class="[^"]*size-11[^"]*"[^>]*>`)
    expect(allocation).toMatch(new RegExp(`justify-between[^>]*>[\\s\\S]*>資産と損益</div>${trigger('資産と損益').source}`))
    const holdingHtml = holdings(false)
    expect(holdingHtml).not.toContain('集中度警告は記録済みの銘柄・業種・共通要因に基づき、警告がなくても分散を保証しません。')
    const holdingHint = captureHint.mock.calls.findLast(([props]) => props['aria-label'] === '保有銘柄の説明')?.[0]
    expect(renderToStaticMarkup(holdingHint.children)).toContain('集中度警告は記録済みの銘柄・業種・共通要因に基づき、警告がなくても分散を保証しません。')
    expect(holdingHtml).toMatch(new RegExp(`flex min-w-0 flex-1 flex-wrap[^>]*>[\\s\\S]*>保有銘柄</div>[\\s\\S]*0 銘柄[\\s\\S]*評価損益 合計[\\s\\S]*123,456,789[\\s\\S]*</div></div>${trigger('保有銘柄').source}`))
    expect(pending).toMatch(new RegExp(`>注文状況</div>[\\s\\S]*0 件</span></div>${trigger('注文状況').source}`))
    expect(holdings(true)).toContain('台帳上の保有記録')
    expect(holdings(true)).toContain('保有銘柄・株数は未照合です。')
    expect(holdings(true)).not.toContain('の説明"')
  })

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

  it('labels ledger cash without claiming settlement or buying power', () => {
    const allocation = render(dashboard())
    expect(allocation).toMatch(/<p[^>]*>現金<\/p>/)
    expect(allocation).not.toContain('台帳の未予約現金')
    expect(allocation).toContain('受渡未照合')
    expect(allocation).not.toContain('購入余力')
  })

  it('shows pending buy and sell orders without treating sell proceeds as reserved cash', () => {
    const reservations: ReservationView[] = [
      { reservation_id: 'buy', side: 'buy', ticker: '1111', company_name: '合成注文企業', sector: '情報・通信業', remaining_quantity: 200, price_guard_yen: '1000', reserved_yen: 200000, expires_at: '2026-10-16T15:30:00+09:00', expiry_label: '2026-10-16', route_label: '取引所（自動振分）' },
      { reservation_id: 'sell', side: 'sell', ticker: '2222', company_name: null, sector: '情報・通信業', remaining_quantity: 100, price_guard_yen: '900', reserved_yen: 0, expires_at: '2026-10-16T15:30:00+09:00', expiry_label: '2026-10-16', route_label: '取引所（自動振分）' },
    ]
    const html = renderToStaticMarkup(createElement(TooltipProvider, null,
      createElement(MemoryRouter, null, createElement(PendingOrdersCard, { reservations, generatedAt: '2026-10-16T06:00:00Z' })),
    ))
    expect(html).toContain('>注文状況</div>')
    expect(html).toMatch(/data-slot="table-container"[^>]*overflow-x-auto/)
    const rows = html.match(/<tr[^>]*>[\s\S]*?<\/tr>/g) ?? []
    const buy = rows.find(row => row.includes('>1111<'))!
    const sell = rows.find(row => row.includes('>2222<'))!
    expect(buy).toMatch(/>買付<\/span>[\s\S]*aria-label="1111 の業種：情報・通信業"[\s\S]*>1111<\/span>[\s\S]*>合成注文企業<\/span>/)
    expect(sell).toMatch(/>売却<\/span>[\s\S]*aria-label="2222 の業種：情報・通信業"[\s\S]*>2222<\/span>/)
    expect(sell).not.toContain('合成注文企業')
    expect(html).toContain('￥200,000')
    expect(html).not.toContain('￥90,000')
    expect(html.match(/2026-10-16/g)).toHaveLength(2)
    expect(html.match(/取引所（自動振分）/g)).toHaveLength(2)
  })

  it('distinguishes the remaining order quantity from the original quantity after a partial fill', () => {
    // The 2331 broker-fact fixture opens a sale of 200, fills 100 and keeps 100 outstanding.
    const sale: ReservationView = {
      reservation_id: 'partial-sale', side: 'sell', ticker: '2331', company_name: null, sector: 'サービス業',
      remaining_quantity: 100, price_guard_yen: '1000', reserved_yen: 0,
      expires_at: '2026-07-20T15:30:00+09:00', expiry_label: '2026-07-20', route_label: null,
    }
    const orders = (reservations: ReservationView[]) => renderToStaticMarkup(createElement(MemoryRouter, null, createElement(PendingOrdersCard, {
      reservations, generatedAt: '2026-07-20T12:00:00+09:00',
    })))
    const partial = orders([sale])
    expect(partial).toContain('>残数量 / 指値</th>')
    expect(partial).toContain('>1 件</span>')
    expect(renderedText(partial)).toContain('売却2331')
    expect(partial).toContain('href="/opportunities/jp?ticker=2331"')
    expect(renderedText(partial)).toContain('100 × ￥1,000')
    expect(renderedText(partial)).not.toContain('200 ×')
    expect(renderedText(partial)).not.toContain('100 株')
    const fullyFilled = orders([])
    expect(fullyFilled).toContain('>0 件</span>')
    expect(fullyFilled).not.toContain('>2331<')
  })

  it('distinguishes passed deadlines using the generated view, not now or a reported expiry label', () => {
    const base: ReservationView = {
      reservation_id: 'base', side: 'buy', ticker: '1111', company_name: null, sector: '合成',
      remaining_quantity: 100, price_guard_yen: '1000', reserved_yen: 100000,
      expires_at: null, expiry_label: '今週中', route_label: null,
    }
    const reservations = [
      { ...base, reservation_id: 'passed', ticker: '1111', expires_at: '2026-10-16T06:29:59Z', expiry_label: '2026-10-16' },
      { ...base, reservation_id: 'at-cutoff', ticker: '6666', expires_at: '2026-10-16T06:30:00Z', expiry_label: '2026-10-16' },
      { ...base, reservation_id: 'future', ticker: '2222', expires_at: '2026-10-16T06:31:00Z', expiry_label: '2026-10-16' },
      { ...base, reservation_id: 'label-only', ticker: '3333' },
      { ...base, reservation_id: 'materialized-date', ticker: '4444', expiry_label: '2026-10-16', expires_at: '2026-10-15T16:30:00Z' },
      { ...base, reservation_id: 'no-deadline', ticker: '5555', expiry_label: null },
    ]
    const html = renderToStaticMarkup(createElement(TooltipProvider, null, createElement(MemoryRouter, null, createElement(
      PendingOrdersCard, { reservations, generatedAt: '2026-10-16T15:30:00+09:00' },
    ))))
    expect(html).toContain('>注文状況</div>')
    expect(html).toContain('aria-label="注文状況の説明"')
    expect(html).toContain('>6 件</span>')
    expect(html).not.toContain('未約定注文')
    expect(html).not.toMatch(/06:30|15:30/)
    const rows = html.match(/<tr[^>]*>[\s\S]*?<\/tr>/g) ?? []
    const row = (ticker: string) => rows.find(value => value.includes('>' + ticker + '<'))
    expect(row('1111')).toContain('期限経過・結果未確認')
    expect(row('6666')).toContain('期限経過・結果未確認')
    expect(row('2222')).not.toContain('期限経過・結果未確認')
    expect(row('3333')).not.toContain('期限経過・結果未確認')
    expect(row('4444')).toContain('>2026-10-16<')
    expect(row('4444')).not.toContain('未指定')
    expect(row('4444')).toContain('期限経過・結果未確認')
    expect(row('5555')).toContain('未指定')
    expect(row('5555')).not.toContain('期限経過・結果未確認')
    for (const ticker of ['1111', '2222', '3333']) {
      expect(row(ticker)).toContain('￥100,000')
    }
    for (const ticker of ['1111', '6666', '2222']) {
      expect(row(ticker)).toContain('>2026-10-16<')
    }
    expect(row('3333')).toContain('今週中')
  })

  it('shows complete assets, unrealized P&L and allocation without system timestamps', () => {
    const html = render(dashboard())
    expect(html).not.toContain('株価基準')
    expect(html).toContain('￥210,000')
    expect(html).toContain('￥110,000')
    expect(html).toContain('+￥10,000')
    expect(html).toMatch(/評価損益[\s\S]*累積確定損益[\s\S]*\+￥136,100/)
    const overlay = html.match(/<div\b[^>]*class="[^"]*pointer-events-none absolute inset-0 grid place-content-center text-center"[^>]*>/)?.[0]
    const breakdown = html.split('<div class="grid min-w-0 content-center divide-y">')[1]
    expect(overlay).toContain('aria-hidden="true"')
    expect(breakdown).toMatch(/>総資産<\/p>[\s\S]*?>￥210,000</)
    expect(renderedText(breakdown)).toMatch(/評価損益取得原価比 \+10\.0%\+￥10,000/)
    expect(breakdown).toMatch(/>累積確定損益<\/p>[\s\S]*?>\+￥136,100</)
    expect(html).toContain('税・手数料控除前')
    expect(html).not.toContain('台帳開始以来')
    expect(html).not.toMatch(/記録済みの売却損益の合計|古い買付から順に売却/)
    const scope = captureHint.mock.calls.findLast(([props]) => props['aria-label'] === '資産と損益の説明')?.[0]
    expect(html).not.toContain('総資産は台帳上の保有株式の時価・現金・買付予約額の合計です。')
    expect(renderToStaticMarkup(scope.children)).toContain('総資産は台帳上の保有株式の時価・現金・買付予約額の合計です。')
    expect(renderToStaticMarkup(scope.children)).toContain('累積確定損益は記録済みの売却損益の合計です。古い買付から順に売却したものとして計算しています。税・手数料控除前で、証券口座の損益や税務上の損益とは異なる場合があります。')
    expect(html).not.toContain('配分データなし')
    expect(html).not.toContain('未評価')
  })

  it.each([false, true])('keeps each close but omits dates in mixed holding rows (reverse: %s)', reverse => {
    const rows = [holding('1234'), { ...holding('8255'), market_price_yen: '1088.5', market_price_as_of: '2026-09-25',
      market_value_yen: 108_850, unrealized_pnl_yen: 8_850, unrealized_pnl_pct: 8.85 }]
    const html = renderToStaticMarkup(createElement(TooltipProvider, null,
      createElement(MemoryRouter, null, createElement(HoldingsTable, {
        holdings: reverse ? rows.reverse() : rows, warnings: [], quantityUnresolved: false,
        unrealizedPnlYen: 18_850, unrealizedPnlPct: 9.425,
      })),
    ))
    expect(html).not.toMatch(/株価基準|<time|2026-09-2[45]/)
    const rendered = html.match(/<tr[^>]*>[\s\S]*?<\/tr>/g) ?? []
    expect(renderedText(rendered.find(row => row.includes('>1234<')) ?? '')).toContain('終値￥1,100')
    expect(renderedText(rendered.find(row => row.includes('>8255<')) ?? '')).toContain('終値￥1,088.5')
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
    expect(renderedText(positions)).toContain('￥400.1')
    const headers = [...positions.matchAll(/<th\b[^>]*>(.*?)<\/th>/g)].map(match => match[1])
    expect(headers.slice(0, 4)).toEqual(['銘柄', '評価額 / 損益', '価格', '数量'])
    expect(positions).not.toContain('2026-09-24')
    const row = positions.match(/<tbody[^>]*><tr[^>]*>(.*?)<\/tr>/)?.[1] ?? ''
    const cells = [...row.matchAll(/<td\b[^>]*>(.*?)<\/td>/g)].map(match => match[1])
    expect(cells[0]).toContain('￥10,003')
    expect(renderedText(cells[1])).toContain('￥400.1')
    expect(cells[2]).toBe('25')
    expect(positions).toContain('+￥5')
    expect(positions).not.toContain('+￥6')
  })

  it.each([
    ['40000', 100, 3_999_999, 4_000_000, 1, 100 / 3_999_999, '0.0%超'],
    ['40000', 100, 4_000_001, 4_000_000, -1, -100 / 4_000_001, '0.0%未満'],
    ['40000', 100, 4_000_000, 4_000_000, 0, -0, '0.0%'],
    ['79.9', 5, 400, 400, 0, -0.125, '-0.1%'],
    ['80.0', 5, 400, 400, 0, 0, '0.0%'],
    ['80.1', 5, 400, 401, 1, 0.125, '+0.1%'],
    ['2003', 100, 200_000, 200_300, 300, 0.15, '+0.2%'],
    ['1997', 100, 200_000, 199_700, -300, -0.15, '-0.2%'],
    ['4001', 100, 400_000, 400_100, 100, 0.025, '0.0%超'],
    ['3999', 100, 400_000, 399_900, -100, -0.025, '0.0%未満'],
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
    expect(renderedText(render(data))).toContain(`取得原価比 ${label}`)
    const table = renderToStaticMarkup(createElement(TooltipProvider, null,
      createElement(MemoryRouter, null, createElement(HoldingsTable, {
        holdings: data.holdings, warnings: [], quantityUnresolved: false,
        unrealizedPnlYen: data.unrealized_pnl_yen, unrealizedPnlPct: data.unrealized_pnl_pct,
      })),
    ))
    const aggregate = table.match(/評価損益 合計<\/span><span[^>]*>[^<]+<\/span><span[^>]*>(.*?%[^<]*)<\/span>/)
    expect(renderedText(aggregate?.[1] ?? '')).toBe(label)
    const rows = table.match(/<tbody[^>]*>(.*)<\/tbody>/)?.[1]
    expect(renderedText(rows ?? '')).toContain(label)
  })

  it('places tappable sector icons before each ticker without a separate sector column', () => {
    const holdings = [
      { ...holding('130A'), sector: '情報･通信業', company_name: '情報通信の合成企業' },
      { ...holding('8255'), sector: '小売業' },
      { ...holding('9999'), sector: '独自分類' },
    ]
    const html = renderToStaticMarkup(createElement(TooltipProvider, null,
      createElement(MemoryRouter, null, createElement(HoldingsTable, {
        holdings, warnings: [], quantityUnresolved: false, unrealizedPnlYen: null, unrealizedPnlPct: null,
      })),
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
      expect(cell).toContain(`href="/opportunities/jp?ticker=${row.ticker}"`)
      expect(cell).toContain(`aria-label="${row.ticker} の調査レポートを探す"`)
      expect(cell.indexOf('</button>')).toBeLessThan(cell.indexOf('href="/opportunities/jp?'))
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
      const html = renderToStaticMarkup(createElement(MemoryRouter, null, createElement(PortfolioSecurityIdentity, { security: { ...holding('130A'), sector } })))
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

  it('marks only a holding with unresolved sale units as a recorded quantity and unknown average cost', () => {
    const recorded = {
      ...holding('2331'), quantity_unresolved: true, deployed_cost_yen: 95_000, market_price_yen: null,
      market_price_as_of: null, market_value_yen: null, unrealized_pnl_yen: null, unrealized_pnl_pct: null,
    }
    const other = holding('8255')
    const data = dashboard({ holdings: [other, recorded], valuation_as_of: null,
      total_capital_yen: null, holdings_market_value_yen: null, unrealized_pnl_yen: null, unrealized_pnl_pct: null,
      realized_gross_pnl_yen: null, cash_pct: null, reserved_pct: null, deployed_pct: null })
    const card = renderedText(render(data))
    expect(card).toContain('2 銘柄の記録')
    expect(card).not.toContain('2 銘柄を保有')
    expect(card).not.toContain('全売却後の保有株数を確認できません')
    expect(card).toContain('配分データなし')
    const table = renderToStaticMarkup(createElement(TooltipProvider, null,
      createElement(MemoryRouter, null, createElement(HoldingsTable, {
        holdings: data.holdings, warnings: [], quantityUnresolved: false,
        unrealizedPnlYen: null, unrealizedPnlPct: null,
      }))))
    const rows = table.match(/<tr[^>]*>[\s\S]*?<\/tr>/g) ?? []
    const affected = renderedText(rows.find(row => row.includes('>2331<')) ?? '')
    const unaffected = renderedText(rows.find(row => row.includes('>8255<')) ?? '')
    expect(affected).toContain('平均取得未確定')
    expect(affected).toContain('記録株数100')
    expect(affected).not.toContain('￥950')
    expect(unaffected).toContain('平均取得￥1,000')
    expect(unaffected).not.toContain('未確定')
    expect(unaffected).not.toContain('記録株数')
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
    expect(renderedText(html)).toContain('保有時価＋買付予約額は総資産の30.0%（目安 20.0%）。')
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

  it('distinguishes confirmed realized amounts from an unresolved total', () => {
    for (const [value, expected] of [[-3_000, '-￥3,000'], [0, '￥0'], [3_000, '+￥3,000'], [null, '未確定']] as const) {
      const html = render(dashboard({ realized_gross_pnl_yen: value }))
      const amount = html.match(/>累積確定損益<\/p><p[^>]*>[^<]+<\/p><\/div><\/div><span[^>]*>([^<]+)<\/span>/)?.[1]
      expect(amount).toBe(expected)
    }
  })

  it('gives each held stock a native row header across priced and unvalued rows', () => {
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
    const priceLines = (row: string) => [...row.matchAll(/>(終値|平均取得)<\/span><span[^>]*>([^<]+)<\/span>/g)]
      .map(([, label, amount]) => [label, amount])
    for (const row of rows) {
      expect(row).toContain('<span class="sr-only">終値</span>')
      expect(row).not.toMatch(/class="type-meta text-muted-foreground">終値<\/span>/)
      const chart = row.match(/<a\b[^>]*aria-label="[^"]*TradingView[^"]*"[^>]*>/)?.[0]
      expect(chart).toBeDefined()
      expect(chart).toContain('size-11')
      expect(chart).toContain('text-muted-foreground')
      expect(chart).toContain('focus-visible:outline-ring')
    }
    expect(priceLines(rows[0])).toEqual([['終値', '￥1,100'], ['平均取得', '￥1,000']])
    expect(priceLines(rows[1])).toEqual([['終値', '未評価'], ['平均取得', '￥1,000']])
    expect(body).not.toMatch(/株価基準|<time|2026-09-24/)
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
        reservation_id: 'fractional', side: 'buy', ticker: '2222', company_name: null, sector: 'test',
        remaining_quantity: 100, price_guard_yen: '1052.5', reserved_yen: 105_250,
        expires_at: null, expiry_label: null, route_label: null,
      }] }),
    ),
  ))
  expect(renderedText(html).match(/￥1,052\.5/g)).toHaveLength(3)
  expect(html.match(/￥1,052\.<span class="numeric-fraction">5<\/span>/g)).toHaveLength(3)
  expect(html).toContain('￥210,500')
  expect(html).toContain('￥105,250')
  expect(html).not.toContain('￥1,053')
  expect(renderedText(html)).not.toContain('￥105,250.0')
})
