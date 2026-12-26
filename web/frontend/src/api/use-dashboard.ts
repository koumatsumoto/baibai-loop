import { createContext, createElement, useContext, useEffect, useState, type ReactNode } from 'react'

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
