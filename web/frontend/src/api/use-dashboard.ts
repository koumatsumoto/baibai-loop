import { createContext, createElement, useCallback, useContext, useEffect, useRef, useState, type ReactNode } from 'react'

import { UnpublishedViewError } from './client'
import { readableDashboard } from './dashboard'
import { pageReads } from './page-reads'
import { dashboardDates, dashboardDateFailure, type SetDisplayedDates } from './system-dates'
import type { DashboardView } from './types'

export const DASHBOARD_UNPUBLISHED_MESSAGE = 'まだ公開されていません。'

function readFailure(reason: unknown): string {
  if (reason instanceof UnpublishedViewError) return DASHBOARD_UNPUBLISHED_MESSAGE
  return '時間をおいて再読み込みしてください。'
}

function useDashboardRead(setDisplayed: SetDisplayedDates) {
  const [data, setData] = useState<DashboardView | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [pending, setPending] = useState(true)
  // The request owner also guards two clicks before React disables the button.
  const active = useRef<{ scope: ReturnType<typeof pageReads>; pending: boolean } | null>(null)

  const startRead = useCallback((previous: DashboardView | null) => {
    if (active.current?.pending) return false
    active.current?.scope.cancel()
    const request = { scope: pageReads(), pending: true }
    active.current = request
    // Keep the data and its dates from the last accepted response while refreshing.
    if (previous === null) setDisplayed({ source: 'dashboard', dates: {} })
    const finish = () => { request.pending = false; setPending(false) }
    request.scope.read<DashboardView>('/api/dashboard', value => {
      if (!readableDashboard(value)) {
        if (previous === null) setDisplayed({ source: 'dashboard', dates: dashboardDateFailure() })
        setError('資産状況の表示データが不正です。')
        finish()
        return
      }
      setDisplayed({ source: 'dashboard', dates: dashboardDates(value) })
      setData(value)
      setError(null)
      finish()
    }, reason => {
      if (previous === null) setDisplayed({ source: 'dashboard', dates: dashboardDateFailure(reason) })
      setError(readFailure(reason))
      finish()
    })
    return true
  }, [setDisplayed])

  useEffect(() => {
    startRead(null)
    return () => {
      active.current?.scope.cancel()
      active.current = null
      setDisplayed()
    }
  }, [setDisplayed, startRead])

  return { data, error, pending, refresh: () => { if (startRead(data)) setPending(true) } }
}

const DashboardReadContext = createContext<ReturnType<typeof useDashboardRead> | undefined>(undefined)

// One published snapshot serves the asset summary and its execution detail.
// Leaving that route family unmounts this scope; there is no persistent cache.
export function PortfolioReadScope({ children, setDisplayed }: { children: ReactNode, setDisplayed: SetDisplayedDates }) {
  const view = useDashboardRead(setDisplayed)
  return createElement(DashboardReadContext, { value: view }, children)
}

export function useDashboard() {
  const view = useContext(DashboardReadContext)
  if (view === undefined) throw new Error('Portfolio view requires its read scope')
  return view
}
