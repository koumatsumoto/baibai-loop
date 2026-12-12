import type { OpportunityItem } from '../api/types'

type Listing = Pick<OpportunityItem, 'market' | 'ticker' | 'primary_mic'>

function tradingViewExchange({ market, ticker, primary_mic }: Listing) {
  if (market === 'JP') return /^[0-9][0-9A-Z][0-9][0-9A-Z]$/.test(ticker) ? 'TSE' : undefined

  // Never guess the venue or translate a provider's share-class separator.
  if (!/^[A-Z][A-Z0-9]*(?:\.[A-Z])?$/.test(ticker)) return undefined
  if (primary_mic === 'XNAS') return 'NASDAQ'
  if (primary_mic === 'XNYS') return 'NYSE'
}

export function tradingViewStockLink(listing: Listing, userAgent = globalThis.navigator?.userAgent ?? '') {
  const exchange = tradingViewExchange(listing)
  if (!exchange) return undefined
  const { ticker } = listing

  // Keep the exchange and ticker in the path instead of relying on the app to parse a chart query.
  if (/\bAndroid\b/i.test(userAgent)) {
    return { href: `https://www.tradingview.com/symbols/${exchange}-${ticker}/`, destination: '銘柄ページ' }
  }
  const symbol = encodeURIComponent(`${exchange}:${ticker}`)
  return { href: `https://www.tradingview.com/chart/?symbol=${symbol}`, destination: 'チャート' }
}

export function tradingViewWatchlistText(tickers: readonly string[]) {
  return [...new Set(tickers)].map(ticker => `TSE:${ticker}`).join(',')
}
