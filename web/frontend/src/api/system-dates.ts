import { isCalendarDay, isZonedTimestamp } from '../lib/format'
import { UnpublishedViewError } from './client'
import { readableDashboard } from './dashboard'
import { OPPORTUNITY_MARKETS, parseOpportunityView } from './opportunities'
import { pageReads } from './page-reads'
import type { DashboardView, FundView, OpportunityView, StrategyView, WorldView } from './types'

export type SystemDate = { dateTime: string } | 'missing' | 'unpublished' | 'error' | 'partial' | 'unvalued'
export interface SystemDates {
  generated?: SystemDate
  ledger?: SystemDate
  valuation?: SystemDate
  mixedPrices?: boolean
  JP?: SystemDate
  US?: SystemDate
  world?: SystemDate
  strategy?: SystemDate
  etf?: SystemDate
}

// Only the independent menu feeds are fetched separately. World and strategy clocks are page-owned.
export type SystemDateFeed = 'dashboard' | OpportunityView['market']

export interface DisplayedDates {
  source: SystemDateFeed | 'world' | 'strategy' | 'etf'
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

export function worldDates(view: WorldView): SystemDates {
  return { world: date(view.published_at) }
}

export function strategyDates(view: StrategyView): SystemDates {
  return { strategy: date(view.published_at) }
}

export function fundDates(view: FundView): SystemDates {
  return { etf: date(view.published_at) }
}

export function readSystemDateSource(source: SystemDateFeed, update: (dates: SystemDates) => void) {
  const { read, cancel } = pageReads()
  if (source === 'dashboard') {
    read<DashboardView>('/api/dashboard',
      view => update(readableDashboard(view) ? dashboardDates(view) : dashboardDateFailure()),
      reason => update(dashboardDateFailure(reason)),
    )
  } else {
    const route = source === 'JP' ? 'jp' : 'us'
    read<unknown>(OPPORTUNITY_MARKETS[route].path,
      value => update(marketDates(source, parseOpportunityView(value, route))),
      reason => update({ [source]: failedDate(reason) }),
    )
  }
  return cancel
}
