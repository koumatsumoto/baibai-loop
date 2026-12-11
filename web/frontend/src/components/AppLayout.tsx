import { Suspense, useLayoutEffect, useRef } from 'react'
import { Outlet, useLocation, useNavigationType } from 'react-router'

import { shouldStartAtTop } from '../lib/nav'
import { AppShell } from './AppShell'
import { LoadingPage } from './LoadingIndicator'
import { RouteErrorBoundary } from './RouteErrorBoundary'

// Navigation must remain usable when a page fails.
export function AppLayout() {
  const location = useLocation()
  const navigation = useNavigationType()
  const previousPath = useRef(location.pathname)

  // Fast reads can leave the next page midway down a list.
  useLayoutEffect(() => {
    if (shouldStartAtTop(previousPath.current, location, navigation)) window.scrollTo(0, 0)
    previousPath.current = location.pathname
  }, [location, navigation])

  return (
    <>
      <AppShell />
      <RouteErrorBoundary key={location.pathname}>
        <Suspense fallback={<LoadingPage label="Baibai Loop を読み込んでいます" />}>
          <Outlet />
        </Suspense>
      </RouteErrorBoundary>
    </>
  )
}
