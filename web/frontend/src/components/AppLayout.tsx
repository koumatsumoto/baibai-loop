import { Suspense, useLayoutEffect, useRef, useState } from 'react'
import { Outlet, useLocation, useNavigationType } from 'react-router'

import type { DisplayedDates } from '../api/system-dates'
import { PortfolioReadScope } from '../api/use-dashboard'
import { NAV_TABS, shouldStartAtTop } from '../lib/nav'
import { AppShell } from './AppShell'
import { LoadingPage, RouteLoadingScope } from './LoadingIndicator'
import { RouteErrorBoundary } from './RouteErrorBoundary'

// Navigation must remain usable when a page fails.
export function AppLayout() {
  const location = useLocation()
  const navigation = useNavigationType()
  const previousPath = useRef(location.pathname)
  const [displayed, setDisplayed] = useState<DisplayedDates>()

  // Fast reads can leave the next page midway down a list.
  useLayoutEffect(() => {
    if (shouldStartAtTop(previousPath.current, location, navigation)) window.scrollTo(0, 0)
    previousPath.current = location.pathname
  }, [location, navigation])

  const page = (
    <RouteErrorBoundary key={location.pathname}>
      <RouteLoadingScope>
        <Suspense fallback={<LoadingPage label="Baibai Loop を読み込んでいます" />}>
          <Outlet context={setDisplayed} />
        </Suspense>
      </RouteLoadingScope>
    </RouteErrorBoundary>
  )
  // The home alias only redirects. The two actual portfolio destinations share
  // a read above the pathname-keyed error/loading boundary.
  const portfolio = location.pathname !== '/' && NAV_TABS.portfolio.activeHref(location.pathname) !== undefined
  return (
    <>
      <AppShell displayed={displayed} />
      {portfolio ? <PortfolioReadScope setDisplayed={setDisplayed}>{page}</PortfolioReadScope> : page}
    </>
  )
}
