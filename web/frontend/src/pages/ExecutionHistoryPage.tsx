import { ArrowLeft } from 'lucide-react'
import { Link } from 'react-router'

import { parseExecutions } from '../api/executions'
import { useDashboard } from '../api/use-dashboard'
import { ExecutionHistoryCard } from '../components/ExecutionHistoryCard'
import { PageShell } from '../components/PageShell'
import { Alert } from '../components/ui/alert'
import { Button } from '../components/ui/button'

export function ExecutionHistoryPage() {
  const { data, error } = useDashboard()
  const executions = parseExecutions(data?.executions)
  return (
    <PageShell title="約定履歴" width="reading">
      <Button asChild className="h-11 w-fit" variant="ghost">
        <Link to="/portfolio"><ArrowLeft aria-hidden="true" />資産状況に戻る</Link>
      </Button>
      {error !== null ? (
        <Alert title="約定履歴を読み込めません。" description={error} />
      ) : data === null ? (
        <p className="text-sm text-muted-foreground" role="status">約定履歴を読み込んでいます</p>
      ) : data.ledger_error !== null ? (
        <Alert title="台帳を読み込めません。" description={data.ledger_error} />
      ) : !data.ledger_exists ? (
        <p className="text-sm text-muted-foreground">資産台帳がありません。</p>
      ) : executions === undefined ? (
        <p className="text-sm text-muted-foreground" role="status">約定履歴はまだ公開されていません。</p>
      ) : executions === null ? (
        <p className="text-sm text-muted-foreground" role="alert">約定履歴を読み込めません。</p>
      ) : (
        <ExecutionHistoryCard executions={executions} />
      )}
    </PageShell>
  )
}
