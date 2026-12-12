import { UnpublishedViewError } from './client'
import { OPPORTUNITY_MARKETS } from './opportunities'
import { pageReads } from './page-reads'
import type { DashboardView, OpportunityView } from './types'

export type SystemDate = { dateTime: string } | 'missing' | 'unpublished' | 'error'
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
  if (typeof value !== 'string' || !/^\d{4}-\d{2}-\d{2}/.test(value)) return 'error'
  const day = value.slice(0, 10)
  if (!Number.isFinite(Date.parse(day)) || new Date(day).toISOString().slice(0, 10) !== day) return 'error'
  if (dayOnly ? value !== day : !/^T.*(?:Z|[+-]\d{2}:\d{2})$/.test(value.slice(10)) || !Number.isFinite(Date.parse(value))) {
    return 'error'
  }
  return { dateTime: value }
}

export function failedDate(reason: unknown) {
  return reason instanceof UnpublishedViewError ? 'unpublished' : 'error'
}

export function dashboardDates(view: DashboardView): SystemDates {
  const valuation = view.valuation_as_of
  return {
    generated: date(view.generated_at),
    ledger: view.ledger_error ? 'error' : view.ledger_as_of === null ? 'missing' : date(view.ledger_as_of),
    valuation: view.ledger_error || view.valuation_error ? 'error' : valuation === null ? 'missing' : date(valuation, true),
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
  for (const { market, path } of Object.values(OPPORTUNITY_MARKETS)) {
    if (market === active) continue
    read<OpportunityView>(path,
      view => update(marketDates(market, view)),
      reason => update({ [market]: failedDate(reason) }),
    )
  }
  return cancel
}
