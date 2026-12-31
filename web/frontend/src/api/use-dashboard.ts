import { createContext, createElement, useCallback, useContext, useEffect, useRef, useState, type ReactNode } from 'react'

import { UnpublishedViewError } from './client'
import { readableDashboard } from './dashboard'
import { parseExecutions } from './executions'
import { pageReads } from './page-reads'
import { dashboardDates, dashboardDateFailure, type SetDisplayedDates } from './system-dates'
import type { DashboardView, ExecutionView } from './types'

export const DASHBOARD_UNPUBLISHED_MESSAGE = 'まだ公開されていません。'

function readFailure(reason: unknown): string {
  if (reason instanceof UnpublishedViewError) return DASHBOARD_UNPUBLISHED_MESSAGE
  return '時間をおいて再読み込みしてください。'
}

interface DashboardReadState {
  data: DashboardView | null
  executions: ExecutionView[] | null
  error: string | null
  pending: boolean
}

function useDashboardRead(setDisplayed: SetDisplayedDates) {
  const [state, setState] = useState<DashboardReadState>({ data: null, executions: null, error: null, pending: true })
  // The request owner also guards two clicks before React disables the button.
  const active = useRef<{ scope: ReturnType<typeof pageReads>; pending: boolean } | null>(null)

  const startRead = useCallback((previous: DashboardView | null) => {
    if (active.current?.pending) return
    active.current?.scope.cancel()
    const request = { scope: pageReads(), pending: true }
    active.current = request
    // Keep the data and its dates from the last accepted response while refreshing.
    if (previous === null) setDisplayed({ source: 'dashboard', dates: {} })
    setState(current => current.pending ? current : { ...current, pending: true })
    const fail = (error: string, reason?: unknown) => {
      if (previous === null) setDisplayed({ source: 'dashboard', dates: dashboardDateFailure(reason) })
      request.pending = false
      setState(current => ({ ...current, error, pending: false }))
    }
    request.scope.read<DashboardView>('/api/dashboard', value => {
      if (!readableDashboard(value)) {
        fail('資産状況の表示データが不正です。')
        return
      }
      // A published ledger read error contains no portfolio facts. Keep a previously
      // read ledger and its dates, but accept a new ledger even if its market valuation fails.
      if (previous?.ledger_exists && previous.ledger_error === null && value.ledger_error !== null) {
        fail('時間をおいて再読み込みしてください。')
        return
      }
      setDisplayed({ source: 'dashboard', dates: dashboardDates(value) })
      request.pending = false
      setState({ data: value, executions: parseExecutions(value.executions), error: null, pending: false })
    }, reason => fail(readFailure(reason), reason))
  }, [setDisplayed])

  useEffect(() => {
    startRead(null)
    return () => {
      active.current?.scope.cancel()
      active.current = null
      setDisplayed()
    }
  }, [setDisplayed, startRead])

  return { ...state, refresh: () => { startRead(state.data) } }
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
