import { createElement, lazy, type ComponentType } from 'react'
import { Navigate, type RouteObject } from 'react-router'

import { AppLayout } from './components/AppLayout'
import { ETF_PATH, EXECUTION_HISTORY_PATH, NAV_TABS } from './lib/nav'

function lazyPage(load: () => Promise<{ default: ComponentType }>) {
  const Page = lazy(load)
  return <Page />
}

// The two portfolio views share one read as well as one lazy module.
const portfolioPage = lazy(() => import('./pages/PortfolioPage').then((m) => ({ default: m.PortfolioPage })))

export const applicationRoutes: RouteObject[] = [{
  element: <AppLayout />,
  children: [
    { index: true, element: <Navigate replace to={NAV_TABS.portfolio.to} /> },
    { path: ETF_PATH, element: lazyPage(() => import('./pages/FundPage').then((m) => ({ default: m.FundPage }))) },
    { path: '/opportunities/:market', element: lazyPage(() => import('./pages/OpportunityPage').then((m) => ({ default: m.OpportunityPage }))) },
    { path: NAV_TABS.portfolio.to, element: createElement(portfolioPage, { view: 'summary' }) },
    { path: NAV_TABS.world.to, element: lazyPage(() => import('./pages/WorldPage').then((m) => ({ default: m.WorldPage }))) },
    { path: NAV_TABS.strategy.to, element: lazyPage(() => import('./pages/StrategyPage').then((m) => ({ default: m.StrategyPage }))) },
    { path: EXECUTION_HISTORY_PATH, element: createElement(portfolioPage, { view: 'executions' }) },
    { path: '*', element: <main className="p-6"><h1 className="type-page">ページが見つかりません。</h1></main> },
  ],
}]
