import { lazy, type ComponentType } from 'react'
import { Navigate, type RouteObject } from 'react-router'

import { AppLayout } from './components/AppLayout'

function lazyPage(load: () => Promise<{ default: ComponentType }>) {
  const Page = lazy(load)
  return <Page />
}

export const applicationRoutes: RouteObject[] = [{
  element: <AppLayout />,
  children: [
    { index: true, element: <Navigate replace to="/opportunities/jp" /> },
    { path: '/opportunities/:market', element: lazyPage(() => import('./pages/OpportunityPage').then((m) => ({ default: m.OpportunityPage }))) },
    { path: '/portfolio', element: lazyPage(() => import('./pages/DashboardPage').then((m) => ({ default: m.DashboardPage }))) },
    { path: '*', element: <main className="p-6">ページが見つかりません。</main> },
  ],
}]
