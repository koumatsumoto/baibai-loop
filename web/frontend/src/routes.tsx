import { lazy, type ComponentType } from 'react'
import { Navigate, type RouteObject } from 'react-router'

import { AppLayout } from './components/AppLayout'
import { EXECUTION_HISTORY_PATH, NAV_TABS } from './lib/nav'

function lazyPage(load: () => Promise<{ default: ComponentType }>) {
  const Page = lazy(load)
  return <Page />
}

export const applicationRoutes: RouteObject[] = [{
  element: <AppLayout />,
  children: [
    { index: true, element: <Navigate replace to={NAV_TABS.portfolio.to} /> },
    { path: '/opportunities/:market', element: lazyPage(() => import('./pages/OpportunityPage').then((m) => ({ default: m.OpportunityPage }))) },
    { path: NAV_TABS.portfolio.to, element: lazyPage(() => import('./pages/DashboardPage').then((m) => ({ default: m.DashboardPage }))) },
    { path: NAV_TABS.strategy.to, element: lazyPage(() => import('./pages/StrategyPage').then((m) => ({ default: m.StrategyPage }))) },
    { path: EXECUTION_HISTORY_PATH, element: lazyPage(() => import('./pages/ExecutionHistoryPage').then((m) => ({ default: m.ExecutionHistoryPage }))) },
    { path: '*', element: <main className="p-6"><h1 className="type-page">ページが見つかりません。</h1></main> },
  ],
}]
