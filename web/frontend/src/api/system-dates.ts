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

function date(value: unknown, dayOnly = false): SystemDate {
  if (typeof value !== 'string' || !/^\d{4}-\d{2}-\d{2}/.test(value)) return 'error'
  const day = value.slice(0, 10)
  if (!Number.isFinite(Date.parse(day)) || new Date(day).toISOString().slice(0, 10) !== day) return 'error'
  if (dayOnly ? value !== day : !/^T.*(?:Z|[+-]\d{2}:\d{2})$/.test(value.slice(10)) || !Number.isFinite(Date.parse(value))) {
    return 'error'
  }
  return { dateTime: value }
}

function failed(reason: unknown) {
  return reason instanceof UnpublishedViewError ? 'unpublished' : 'error'
}

// Only the clocks are needed here. A missing report or unreadable holding must not
// hide a different view's publication time or retain entire account data in settings.
export function readSystemDates(update: (patch: SystemDates) => void) {
  const { read, cancel } = pageReads()
  read<DashboardView>('/api/dashboard', view => {
    const valuation = view.valuation_as_of
    update({
      generated: date(view.generated_at),
      ledger: view.ledger_error ? 'error' : view.ledger_as_of === null ? 'missing' : date(view.ledger_as_of),
      valuation: view.ledger_error || view.valuation_error ? 'error' : valuation === null ? 'missing' : date(valuation, true),
      mixedPrices: !!valuation && Array.isArray(view.holdings)
        && view.holdings.some(row => row?.market_price_as_of && row.market_price_as_of !== valuation),
    })
  }, reason => {
    const status = failed(reason)
    update({ generated: status, ledger: status, valuation: status })
  })
  for (const { market, path } of Object.values(OPPORTUNITY_MARKETS)) {
    read<OpportunityView>(path,
      view => update({ [market]: view.market === market ? date(view.published_at) : 'error' }),
      reason => update({ [market]: failed(reason) }),
    )
  }
  return cancel
}
