import { RefreshCw } from 'lucide-react'

import { useDashboard } from '../api/use-dashboard'
import { cn } from '../lib/utils'
import { Alert } from './ui/alert'
import { Button } from './ui/button'

export function DashboardRefreshButton() {
  const { data, error, pending, refresh } = useDashboard()
  const updating = pending && (data !== null || error !== null)
  return (
    <Button
      aria-busy={updating || undefined}
      aria-label="資産データを更新"
      className="size-11 text-muted-foreground"
      disabled={pending}
      onClick={refresh}
      size="icon-sm"
      type="button"
      variant="ghost"
    >
      <RefreshCw aria-hidden="true" className={cn('size-4', updating && 'motion-safe:animate-spin')} />
    </Button>
  )
}

export function DashboardRefreshFailure() {
  const { data, error } = useDashboard()
  return data?.ledger_error === null && error !== null
    ? <Alert title="更新できません。前回の表示です。" description={error} />
    : null
}
