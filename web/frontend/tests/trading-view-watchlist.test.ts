import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { MemoryRouter } from 'react-router'
import { describe, expect, it, vi } from 'vitest'

import type { HoldingView } from '../src/api/types'
import { TradingViewWatchlistExportButton } from '../src/components/TradingViewWatchlistExportButton'
import { TooltipProvider } from '../src/components/ui/tooltip'
import { tradingViewChartUrl, tradingViewWatchlistText } from '../src/lib/trading-view'
import { HoldingsTable } from '../src/pages/DashboardPage'

vi.mock('../src/components/TradingViewWatchlistExportButton', { spy: true })

describe('TradingView watchlist TXT', () => {
  it('keeps the source order, deduplicates symbols, and preserves alphanumeric tickers', () => {
    expect(tradingViewWatchlistText(['7203', '130A', '7203', '8306'])).toBe('TSE:7203,TSE:130A,TSE:8306')
    expect(tradingViewWatchlistText([])).toBe('')
    expect(tradingViewChartUrl('130A')).toContain('TSE%3A130A')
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
    const html = renderToStaticMarkup(createElement(TooltipProvider, null,
      createElement(MemoryRouter, null, createElement(HoldingsTable, { holdings, warnings: [], ledgerAsOf: '2026-09-30T15:15:00Z', quantityUnresolved: false, unrealizedPnlYen: null, unrealizedPnlPct: null })),
    ))
    expect(vi.mocked(TradingViewWatchlistExportButton).mock.lastCall?.[0]).toMatchObject({
      tickers: ['7203', '130A'], filename: 'holdings-2026-10-01-tradingview.txt',
    })
    expect(html).toContain('保有銘柄をTradingView用TXTに出力')
    expect(html).toContain('7203')
    expect(html).toContain('130A')
    expect(html).toContain('未評価')
    const chartLink = html.match(/<a[^>]+href="https:\/\/www\.tradingview\.com\/chart\/\?symbol=TSE%3A130A"[^>]*>/)?.[0]
    expect(chartLink).toContain('aria-label="130A の TradingView チャートを開く"')
    expect(chartLink).toContain('rel="noopener noreferrer"')
    expect(chartLink).toContain('target="_blank"')
    expect(html).not.toContain('>TradingView</a>')
  })

})
