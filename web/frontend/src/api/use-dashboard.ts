import { useEffect, useState } from 'react'
import { useOutletContext } from 'react-router'

import { toInstant } from '../lib/format'
import { ApiError, UnpublishedViewError } from './client'
import { pageReads } from './page-reads'
import { dashboardDates, dashboardDateFailure, type SetDisplayedDates } from './system-dates'
import type { DashboardView } from './types'

function record(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

function recordRows<T>(rows: T[], readable: (row: T) => boolean): boolean {
  return Array.isArray(rows) && rows.every(row => record(row) && readable(row))
}

function displayDate(value: unknown): boolean {
  return typeof value === 'string' && Number.isFinite(toInstant(value).getTime())
}

function displayPrice(value: unknown): boolean {
  return typeof value === 'string' && Number(value) > 0 && Number.isFinite(Number(value))
}

function textOrNull(value: unknown): boolean {
  return value === null || typeof value === 'string'
}

function numberOrNull(value: unknown): value is number | null {
  return value === null || (typeof value === 'number' && Number.isFinite(value))
}

// The portfolio fields are required. Execution history is validated separately.
function readableDashboard(view: DashboardView): boolean {
  return record(view) && displayDate(view.generated_at)
    && [view.ledger_as_of, view.valuation_as_of].every(value => value === null || displayDate(value))
    && textOrNull(view.ledger_error) && textOrNull(view.valuation_error)
    && typeof view.ledger_exists === 'boolean' && typeof view.holding_quantity_unresolved === 'boolean'
    && [view.total_capital_yen, view.holdings_market_value_yen, view.available_cash_yen, view.reserved_cash_yen,
      view.deployed_cost_yen, view.realized_gross_pnl_yen, view.unrealized_pnl_yen, view.unrealized_pnl_pct,
      view.cash_pct, view.reserved_pct, view.deployed_pct].every(numberOrNull)
    && recordRows(view.holdings, row => typeof row.ticker === 'string' && typeof row.sector === 'string'
      && textOrNull(row.company_name) && Number.isInteger(row.quantity) && Number.isFinite(row.deployed_cost_yen)
      && (row.market_price_yen === null || displayPrice(row.market_price_yen))
      && (row.market_price_as_of === null || displayDate(row.market_price_as_of))
      && [row.market_value_yen, row.unrealized_pnl_yen, row.unrealized_pnl_pct].every(numberOrNull))
    && recordRows(view.reservations, row => typeof row.reservation_id === 'string'
      && typeof row.ticker === 'string' && typeof row.sector === 'string' && (row.side === 'buy' || row.side === 'sell')
      && Number.isInteger(row.remaining_quantity) && displayPrice(row.price_guard_yen)
      && textOrNull(row.expiry_label) && textOrNull(row.route_label)
      && Number.isFinite(row.reserved_yen) && (row.expires_at === null || displayDate(row.expires_at)))
    && recordRows(view.warnings, row => typeof row.code === 'string' && typeof row.scope === 'string'
      && typeof row.key === 'string' && typeof row.overridden === 'boolean'
      && Number.isFinite(row.actual_pct) && Number.isFinite(row.warning_pct))
}

export const DASHBOARD_UNPUBLISHED_MESSAGE = 'まだ公開されていません。'

function readFailure(reason: unknown): string {
  if (reason instanceof UnpublishedViewError) return DASHBOARD_UNPUBLISHED_MESSAGE
  if (reason instanceof ApiError) return `HTTP ${reason.status}`
  return '再読み込みしてください。'
}

export function useDashboard() {
  const setDisplayed = useOutletContext<SetDisplayedDates>()
  const [data, setData] = useState<DashboardView | null>(null)
  const [error, setError] = useState<string | null>(null)

  useEffect(() => {
    const { read, cancel } = pageReads()
    setDisplayed({ source: 'dashboard', dates: {} })
    read<DashboardView>('/api/dashboard', value => {
      if (!readableDashboard(value)) {
        setDisplayed({ source: 'dashboard', dates: dashboardDateFailure() })
        setError('資産状況の表示データが不正です。')
        return
      }
      setDisplayed({ source: 'dashboard', dates: dashboardDates(value) })
      setData(value)
    }, reason => {
      setDisplayed({ source: 'dashboard', dates: dashboardDateFailure(reason) })
      setError(readFailure(reason))
    })
    return () => { cancel(); setDisplayed() }
  }, [setDisplayed])

  return { data, error }
}
