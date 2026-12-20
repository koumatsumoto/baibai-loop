import { useEffect, useState } from 'react'
import { useOutletContext } from 'react-router'

import { ApiError, UnpublishedViewError } from './client'
import { readableDashboard } from './dashboard'
import { pageReads } from './page-reads'
import { dashboardDates, dashboardDateFailure, type SetDisplayedDates } from './system-dates'
import type { DashboardView } from './types'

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
