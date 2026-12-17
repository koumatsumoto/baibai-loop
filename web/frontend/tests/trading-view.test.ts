import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { MemoryRouter } from 'react-router'
import { describe, expect, it, vi } from 'vitest'

import type { HoldingView } from '../src/api/types'
import { TooltipProvider } from '../src/components/ui/tooltip'
import { tradingViewStockLink } from '../src/lib/trading-view'
import { HoldingsTable } from '../src/pages/DashboardPage'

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
      expect(tradingViewStockLink({ market: 'US', ticker: 'LODE', primary_mic: 'ARCX' }, agent)).toBeUndefined()
      expect(tradingViewStockLink({ market: 'US', ticker: 'LODE', primary_mic: 'BATS' }, agent)).toBeUndefined()
      expect(tradingViewStockLink({ market: 'JP', ticker: '130A1' }, agent)).toBeUndefined()
    }
  })

  it('links unvalued holdings to the ticker on both desktop and Android', () => {
    const holdings = ['7203', '130A'].map((ticker) => ({
      ticker, company_name: null, sector: '', quantity: 100, deployed_cost_yen: 1000,
      market_price_yen: null, market_price_as_of: null, market_value_yen: null,
      unrealized_pnl_yen: null, unrealized_pnl_pct: null,
    }) satisfies HoldingView)
    const render = () => renderToStaticMarkup(createElement(TooltipProvider, null,
      createElement(MemoryRouter, null, createElement(HoldingsTable, { holdings, warnings: [], quantityUnresolved: false, unrealizedPnlYen: null, unrealizedPnlPct: null })),
    ))
    const html = render()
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
