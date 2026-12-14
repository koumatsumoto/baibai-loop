import { isCalendarDay, isZonedTimestamp } from '../lib/format'
import { UnpublishedViewError } from './client'
import { OPPORTUNITY_MARKETS, parseOpportunityView, type OpportunityMarket } from './opportunities'
import { pageReads } from './page-reads'
import type { DashboardView, OpportunityView } from './types'

export type SystemDate = { dateTime: string } | 'missing' | 'unpublished' | 'error' | 'partial' | 'unvalued'
export interface SystemDates {
  generated?: SystemDate
  ledger?: SystemDate
  valuation?: SystemDate
  mixedPrices?: boolean
  JP?: SystemDate
  US?: SystemDate
}

export interface DisplayedDates {
  source: 'dashboard' | OpportunityView['market']
  dates: SystemDates
}

export type SetDisplayedDates = (displayed?: DisplayedDates) => void

function date(value: unknown, dayOnly = false): SystemDate {
  const valid = dayOnly ? isCalendarDay : isZonedTimestamp
  return valid(value) ? { dateTime: value } : 'error'
}

export function failedDate(reason: unknown) {
  return reason instanceof UnpublishedViewError ? 'unpublished' : 'error'
}

function valuationDate(view: DashboardView): SystemDate {
  if (view.ledger_error != null || view.valuation_error != null) return 'error'
  if (view.valuation_as_of !== null) return date(view.valuation_as_of, true)
  // 1銘柄でも終値が欠けると全体の基準日はない。残りの銘柄から日付を補わない。
  if (!Array.isArray(view.holdings)) return 'error'
  if (!view.holdings.length) return 'missing'
  return view.holdings.some(row => row?.market_price_yen != null && isCalendarDay(row.market_price_as_of))
    ? 'partial' : 'unvalued'
}

export function dashboardDates(view: DashboardView): SystemDates {
  const valuation = view.valuation_as_of
  return {
    generated: date(view.generated_at),
    ledger: view.ledger_error != null ? 'error' : view.ledger_as_of === null ? 'missing' : date(view.ledger_as_of),
    valuation: valuationDate(view),
    mixedPrices: !!valuation && Array.isArray(view.holdings)
      && view.holdings.some(row => row?.market_price_as_of && row.market_price_as_of !== valuation),
  }
}

export function dashboardDateFailure(reason?: unknown): SystemDates {
  const status = failedDate(reason)
  return { generated: status, ledger: status, valuation: status }
}

export function marketDates(market: OpportunityView['market'], view: OpportunityView): SystemDates {
  return { [market]: view.market === market ? date(view.published_at) : 'error' }
}

// A batch may publish between opening a page and opening settings. Only fetch
// clocks the displayed page does not already own, even while its read is pending.
export function readSystemDates(update: (patch: SystemDates) => void, active?: DisplayedDates['source']) {
  const { read, cancel } = pageReads()
  if (active !== 'dashboard') {
    read<DashboardView>('/api/dashboard', view => update(dashboardDates(view)), reason => update(dashboardDateFailure(reason)))
  }
  for (const route of Object.keys(OPPORTUNITY_MARKETS) as OpportunityMarket[]) {
    const { market, path } = OPPORTUNITY_MARKETS[route]
    if (market === active) continue
    read<unknown>(path,
      value => update(marketDates(market, parseOpportunityView(value, route))),
      reason => update({ [market]: failedDate(reason) }),
    )
  }
  return cancel
}
