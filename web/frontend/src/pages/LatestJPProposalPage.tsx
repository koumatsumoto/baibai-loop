import { useEffect, useState } from 'react'
import { ArrowLeft, ArrowUpRight, Clock3 } from 'lucide-react'
import { Link, useSearchParams } from 'react-router'

import { ApiError, fetchJson } from '../api/client'
import type { LatestProposalView, SavedProposalView } from '../api/types'
import { LoadingPage } from '../components/LoadingIndicator'
import { PageShell } from '../components/PageShell'
import { PageState } from '../components/PageState'
import { SavedBuySession } from '../components/SavedBuySession'
import { SectionCard } from '../components/SectionCard'
import { Badge } from '../components/ui/badge'
import { formatJstDateTime } from '../lib/format'
import { currentProposalHref, currentProposalSelection } from '../lib/current-proposal'
import { proposalActionLabel, reportListSummary } from '../lib/proposal-report'
import { ProposalReport } from './ProposalPage'

function BackToReports() {
  return <Link className="inline-flex w-fit items-center gap-2 rounded text-sm text-muted-foreground hover:text-foreground focus-visible:outline-2 focus-visible:outline-ring" to="/proposal"><ArrowLeft aria-hidden="true" className="size-4" />日本株の最新提案</Link>
}

// An omitted collection cannot establish that there are no saved corrections or reports.
function hasProposalRecordCollections({ corrections, human_reports }: SavedProposalView): boolean {
  return Array.isArray(corrections) && Array.isArray(human_reports)
}

function savedProposalId(row: unknown): string | undefined {
  return row !== null && typeof row === 'object' && 'proposal_id' in row
    && typeof row.proposal_id === 'string' ? row.proposal_id : undefined
}

// Check the fields this page traverses before choosing a current report.
function hasDisplayFields(row: unknown): row is SavedProposalView {
  if (savedProposalId(row) === undefined) return false
  const { published_at, items } = row as Partial<SavedProposalView>
  return typeof published_at === 'string' && Number.isFinite(Date.parse(published_at))
    && Array.isArray(items) && items.length > 0
    && items.every(item => item !== null && typeof item === 'object' && typeof item.ticker === 'string')
}

function ReportUnavailable({ message }: { message: string }) {
  return <PageShell title="日本株のレポートを表示できません" above={<BackToReports />} width="reading">
    <SectionCard padded title="最新の保存レポートを確認できません"><p>{message}</p></SectionCard>
  </PageShell>
}

export function CurrentJPProposal({ data, search = new URLSearchParams() }: { data: unknown; search?: URLSearchParams }) {
  if (data === undefined) return <LoadingPage label="日本株の提案を読み込んでいます" />
  const selection = currentProposalSelection(search)
  if (selection === false) return <ReportUnavailable message="提案IDと銘柄を確認してください。" />
  const view: Partial<LatestProposalView> | null = data !== null && typeof data === 'object' ? data : null
  const generatedAt = view?.generated_at
  const stamped = typeof generatedAt === 'string' && Number.isFinite(Date.parse(generatedAt))
  if (stamped && view?.status === 'empty' && view.proposal === null && view.error === null) {
    return <PageShell title="日本株の売買提案" width="reading">
      <SectionCard padded title="日本株の保存済みレポートはありません"><p>表示データ生成時点で、正式に保存された提案はありません。</p></SectionCard>
    </PageShell>
  }
  if (!stamped || view?.status !== 'ready' || view.error !== null || !hasDisplayFields(view.proposal) || !hasProposalRecordCollections(view.proposal)) {
    return <ReportUnavailable message={typeof view?.error === 'string' ? view.error : '日本株の売買提案を読み取れません。'} />
  }
  const proposal = view.proposal
  if (selection) {
    const item = selection.proposalId === proposal.proposal_id && proposal.items.find(row => row.ticker === selection.ticker)
    return item
      ? <ProposalReport key={selection.proposalId + ':' + selection.ticker} proposal={proposal} item={item} generatedAt={generatedAt} above={<BackToReports />} />
      : <ReportUnavailable message="指定した提案・銘柄は最新の提案にありません。別の提案では代用していません。" />
  }
  return <PageShell title="日本株の売買提案" lead="最新の円建て保存提案です。銘柄を選ぶと、判断と根拠を読めます。" width="reading">
    <div className="grid min-w-0 gap-3 md:grid-cols-2">
      {proposal.items.map(item => <Link key={`${proposal.proposal_id}:${item.ticker}`} to={currentProposalHref('/proposal', proposal.proposal_id, item.ticker)} className="group grid min-w-0 content-start gap-3 rounded-xl border bg-card p-4 transition-colors hover:border-border-strong hover:bg-primary-soft focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring sm:p-5">
        <div className="flex items-start justify-between gap-3">
          <div className="min-w-0"><h3 className="break-words text-lg font-semibold">{item.company_name ?? '会社名未記録'}</h3><p className="mt-1 flex flex-wrap gap-x-3 gap-y-1 text-xs text-muted-foreground"><span className="font-mono">{item.ticker}</span><span>{item.sector ?? '業種未記録'}</span></p></div>
          <ArrowUpRight aria-hidden="true" className="mt-1 size-4 shrink-0 text-muted-foreground group-hover:text-foreground" />
        </div>
        <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
          <Badge variant="secondary">{proposalActionLabel(item)}</Badge>
          <SavedBuySession item={item} />
        </div>
        <p className="break-words text-sm leading-6">{reportListSummary({ proposal, item })}</p>
        <div className="flex flex-wrap items-center justify-between gap-2 border-t pt-3 text-xs text-muted-foreground"><span className="inline-flex items-center gap-1.5"><Clock3 aria-hidden="true" className="size-3.5" /><time dateTime={proposal.published_at}>{formatJstDateTime(proposal.published_at)} JST 発行</time></span><span>提案基準日 {proposal.as_of}</span></div>
      </Link>)}
    </div>
    <p className="text-xs text-muted-foreground">表示データ生成 <time dateTime={generatedAt}>{formatJstDateTime(generatedAt)} JST</time></p>
  </PageShell>
}

export function ProposalPage() {
  const [data, setData] = useState<unknown>(undefined)
  const [error, setError] = useState<Error | null>(null)
  const [search] = useSearchParams()
  useEffect(() => {
    const controller = new AbortController()
    fetchJson<unknown>('/api/proposal/latest', { signal: controller.signal })
      .then(value => { if (!controller.signal.aborted) setData(value) })
      .catch((reason: unknown) => {
        if (!controller.signal.aborted) {
          setError(reason instanceof Error ? reason : new Error('売買提案を読み込めませんでした。'))
        }
      })
    return () => controller.abort()
  }, [])
  // A report chosen near the bottom of a long list must open at its summary.
  useEffect(() => { window.scrollTo(0, 0) }, [search])
  if (error instanceof ApiError && error.status === 404) {
    return <PageShell title="日本株の売買提案" width="reading">
      <SectionCard padded title="日本株の提案は配信準備中です">
        <p>表示データが未配信です。保存された提案がないという意味ではありません。</p>
      </SectionCard>
    </PageShell>
  }
  if (error !== null) return <PageState message={error.message} title="日本株の提案の通信エラー" />
  return <CurrentJPProposal data={data} search={search} />
}
