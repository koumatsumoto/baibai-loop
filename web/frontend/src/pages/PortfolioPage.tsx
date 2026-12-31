import { DashboardPage } from './DashboardPage'
import { ExecutionHistoryPage } from './ExecutionHistoryPage'

// Both destinations can use their already-loaded snapshot without a second lazy handoff.
export function PortfolioPage({ view }: { view: 'summary' | 'executions' }) {
  return view === 'summary' ? <DashboardPage /> : <ExecutionHistoryPage />
}
