import { ArrowLeft } from 'lucide-react'
import { Link } from 'react-router'

import { parseExecutions } from '../api/executions'
import { DASHBOARD_UNPUBLISHED_MESSAGE, useDashboard } from '../api/use-dashboard'
import { DashboardRefreshButton, DashboardRefreshFailure } from '../components/DashboardRefresh'
import { LoadingIndicator } from '../components/LoadingIndicator'
import { InfoHint } from '../components/InfoHint'
import { ExecutionHistoryCard } from '../components/ExecutionHistoryCard'
import { PageShell } from '../components/PageShell'
import { Alert } from '../components/ui/alert'
import { Button } from '../components/ui/button'
import { NAV_TABS } from '../lib/nav'

export function ExecutionHistoryPage() {
  const { data, error } = useDashboard()
  const executions = parseExecutions(data?.executions)
  const readError = data === null ? error : null
  const showSaleBasis = data?.ledger_exists === true && data.ledger_error == null
    && executions?.some(item => item.side === 'sell')
  const unpublished = <p className="type-body text-muted-foreground" role="status">約定履歴は{DASHBOARD_UNPUBLISHED_MESSAGE}</p>
  return (
    <PageShell title="約定履歴" width="reading" action={<div className="flex items-center gap-1">
      <DashboardRefreshButton />
      {showSaleBasis && <InfoHint label="売却損益">売却損益は税・手数料前。税務上の損益とは別</InfoHint>}
    </div>}>
      <Button asChild className="h-11 w-fit" variant="ghost">
        <Link to={NAV_TABS.portfolio.to}><ArrowLeft aria-hidden="true" />資産状況に戻る</Link>
      </Button>
      <DashboardRefreshFailure />
      {readError === DASHBOARD_UNPUBLISHED_MESSAGE ? unpublished : readError !== null || data?.ledger_error != null ? (
        <Alert title="約定履歴を読み込めません。" description="時間をおいて再読み込みしてください。" />
      ) : data === null ? (
        <LoadingIndicator label="約定履歴を読み込んでいます" />
      ) : executions === null ? (
        <p className="type-body text-muted-foreground" role="alert">約定履歴を読み込めません。</p>
      ) : (
        <ExecutionHistoryCard executions={data.ledger_exists ? executions : []} />
      )}
    </PageShell>
  )
}
