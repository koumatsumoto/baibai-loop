export function tradingViewStockLink(market: 'JP' | 'US', ticker: string, userAgent = globalThis.navigator?.userAgent ?? '') {
  // The US projection does not identify the exchange. A bare ticker can open another listing.
  if (market !== 'JP' || !/^[0-9][0-9A-Z][0-9][0-9A-Z]$/.test(ticker)) return undefined

  // Keep the exchange and ticker in the path instead of relying on the app to parse a chart query.
  if (/\bAndroid\b/i.test(userAgent)) {
    return { href: `https://www.tradingview.com/symbols/TSE-${ticker}/`, destination: '銘柄ページ' }
  }
  const symbol = encodeURIComponent(tradingViewTseSymbol(ticker))
  return { href: `https://www.tradingview.com/chart/?symbol=${symbol}`, destination: 'チャート' }
}

function tradingViewTseSymbol(ticker: string) {
  return `TSE:${ticker}`
}

export function tradingViewWatchlistText(tickers: readonly string[]) {
  return [...new Set(tickers)].map(tradingViewTseSymbol).join(',')
}
