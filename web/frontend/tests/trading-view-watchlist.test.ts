import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { MemoryRouter } from 'react-router'
import { describe, expect, it, vi } from 'vitest'

import type { HoldingView } from '../src/api/types'
import { TradingViewWatchlistExportButton } from '../src/components/TradingViewWatchlistExportButton'
import { TooltipProvider } from '../src/components/ui/tooltip'
import { tradingViewStockLink, tradingViewWatchlistText } from '../src/lib/trading-view'
import { HoldingsTable } from '../src/pages/DashboardPage'

vi.mock('../src/components/TradingViewWatchlistExportButton', { spy: true })

describe('TradingView stock links', () => {
  it.each(['7203', '130A', '1A00', '9A7A'])('keeps the exchange and %s in the Android path and desktop chart query', ticker => {
    expect(tradingViewStockLink({ market: 'JP', ticker }, 'Mozilla/5.0 (Linux; Android 10; K)')).toEqual({
      href: `https://www.tradingview.com/symbols/TSE-${ticker}/`, destination: '銘柄ページ',
    })
    expect(tradingViewStockLink({ market: 'JP', ticker }, 'Windows NT 10.0')?.href)
      .toBe(`https://www.tradingview.com/chart/?symbol=TSE%3A${ticker}`)
  })

  it('never guesses a US venue or trims a different issue into a TSE ticker', () => {
    for (const agent of ['Android', 'Windows']) {
      expect(tradingViewStockLink({ market: 'JP', ticker: 'AMAT' }, agent)).toBeUndefined()
      expect(tradingViewStockLink({ market: 'US', ticker: 'AMAT' }, agent)).toBeUndefined()
      expect(tradingViewStockLink({ market: 'US', ticker: 'BRK.B' }, agent)).toBeUndefined()
      expect(tradingViewStockLink({ market: 'JP', ticker: '130A1' }, agent)).toBeUndefined()
    }
  })
})

describe('TradingView watchlist TXT', () => {
  it('keeps the source order, deduplicates symbols, and preserves alphanumeric tickers', () => {
    expect(tradingViewWatchlistText(['7203', '130A', '7203', '8306'])).toBe('TSE:7203,TSE:130A,TSE:8306')
    expect(tradingViewWatchlistText([])).toBe('')
  })

  it('downloads UTF-8 TXT and releases the object URL', async () => {
    let blob: Blob | undefined
    const link = { href: '', download: '', click: vi.fn(), remove: vi.fn() }
    const appendChild = vi.fn()
    const createObjectURL = vi.spyOn(URL, 'createObjectURL').mockImplementation((value) => {
      blob = value as Blob
      return 'blob:watchlist'
    })
    const revokeObjectURL = vi.spyOn(URL, 'revokeObjectURL').mockImplementation(() => {})
    vi.stubGlobal('document', { createElement: () => link, body: { appendChild } })
    try {
      const button = TradingViewWatchlistExportButton({ tickers: ['7203', '130A'], filename: 'holdings-2026-09-30-tradingview.txt', label: 'TXT出力' })
      button.props.onClick()
      expect(blob?.type).toBe('text/plain;charset=utf-8')
      expect(await blob?.text()).toBe('TSE:7203,TSE:130A')
      expect(link.download).toBe('holdings-2026-09-30-tradingview.txt')
      expect(appendChild).toHaveBeenCalledWith(link)
      expect(link.click).toHaveBeenCalledOnce()
      expect(link.remove).toHaveBeenCalledOnce()
      expect(revokeObjectURL).toHaveBeenCalledWith('blob:watchlist')
      expect(createObjectURL).toHaveBeenCalledOnce()
    } finally {
      vi.unstubAllGlobals()
      vi.restoreAllMocks()
    }
  })

  it('prevents empty downloads', () => {
    const button = TradingViewWatchlistExportButton({ tickers: [], filename: 'empty.txt', label: 'TXT出力' })
    expect(button.props.disabled).toBe(true)
    const createObjectURL = vi.spyOn(URL, 'createObjectURL')
    button.props.onClick()
    expect(createObjectURL).not.toHaveBeenCalled()
    vi.restoreAllMocks()
  })

  it('exports all displayed holdings, including unvalued ones, on the displayed JST ledger day', () => {
    const holdings = ['7203', '130A'].map((ticker) => ({
      ticker, company_name: null, sector: '', quantity: 100, deployed_cost_yen: 1000,
      market_price_yen: null, market_price_as_of: null, market_value_yen: null,
      unrealized_pnl_yen: null, unrealized_pnl_pct: null,

    }) satisfies HoldingView)
    const render = () => renderToStaticMarkup(createElement(TooltipProvider, null,
      createElement(MemoryRouter, null, createElement(HoldingsTable, { holdings, warnings: [], ledgerAsOf: '2026-09-30T15:15:00Z', quantityUnresolved: false, unrealizedPnlYen: null, unrealizedPnlPct: null })),
    ))
    const html = render()
    expect(vi.mocked(TradingViewWatchlistExportButton).mock.lastCall?.[0]).toMatchObject({
      tickers: ['7203', '130A'], filename: 'holdings-2026-10-01-tradingview.txt',
    })
    expect(html).toContain('TradingView用TXT出力')
    expect(html).not.toContain('取り込み方法')
    expect(html).toContain('7203')
    expect(html).toContain('130A')
    expect(html).toContain('未評価')
    const chartLink = html.match(/<a[^>]+href="https:\/\/www\.tradingview\.com\/chart\/\?symbol=TSE%3A130A"[^>]*>/)?.[0]
    expect(chartLink).toContain('aria-label="130A の TradingView チャートを開く"')
    expect(chartLink).toContain('rel="noopener noreferrer"')
    expect(chartLink).toContain('target="_blank"')
    expect(html).not.toContain('>TradingView</a>')

    vi.stubGlobal('navigator', { userAgent: 'Android' })
    try {
      const android = render()
      expect(android).toContain('href="https://www.tradingview.com/symbols/TSE-130A/"')
      expect(android).toContain('aria-label="130A の TradingView 銘柄ページを開く"')
    } finally {
      vi.unstubAllGlobals()
    }
  })

})
