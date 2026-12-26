import { ArrowDown, ArrowRight, CircleCheck, CircleDashed, Hand, Workflow, FlaskConical, ChevronRight } from 'lucide-react'
import { useEffect, useState } from 'react'
import { Link, useLocation } from 'react-router'

import { pageReads } from '../api/page-reads'
import { parseStrategyView, strategyReadFailure, type StrategyExperiment, type StrategyRow, type StrategyStage } from '../api/strategy'
import type { StrategyView } from '../api/types'
import { LoadingIndicator } from '../components/LoadingIndicator'
import { NumericText } from '../components/NumericText'
import { PageShell } from '../components/PageShell'
import { SectionCard } from '../components/SectionCard'
import { Button } from '../components/ui/button'
import { CardDisclosureSummary } from '../components/ui/card'
import { formatComparisonFraction } from '../lib/format'
import { STRATEGY_PATH } from '../lib/nav'

const MAP_PATH = STRATEGY_PATH
const LAB_PATH = `${STRATEGY_PATH}?view=lab`

type ReadState =
  | { status: 'loading' | 'unpublished' | 'unauthorized' | 'error' }
  | { status: 'loaded', view: StrategyView }

const STAGE_STATUS = {
  implemented: { label: '実装済み', Icon: CircleCheck, color: 'text-positive' },
  manual: { label: '人が判断', Icon: Hand, color: 'text-muted-foreground' },
  planned: { label: '検討中', Icon: CircleDashed, color: 'text-muted-foreground' },
} as const satisfies Record<StrategyStage['status'], { label: string; Icon: typeof CircleCheck; color: string }>

const GROUPS = [
  { id: 'both', label: '両方で適合', color: 'bg-chart-1' },
  { id: 'baseline_only', label: '変更で脱落', color: 'bg-chart-edge' },
  { id: 'proposal_only', label: '変更で追加', color: 'bg-chart-3' },
  { id: 'unknown', label: '比較不能', color: 'bg-border-strong' },
  { id: 'neither', label: '両方で非適合', color: 'bg-muted' },
] as const satisfies ReadonlyArray<{ id: StrategyRow['cohort']; label: string; color: string }>

const DECISIONS = {
  meets: '適合', not_meet: '非適合', unavailable: '不明',
} as const satisfies Record<StrategyRow['baseline_status'], string>

function StrategyNavigation({ lab }: { lab: boolean }) {
  const links = [
    { label: '戦略マップ', to: MAP_PATH, active: !lab, Icon: Workflow },
    { label: '戦略ラボ', to: LAB_PATH, active: lab, Icon: FlaskConical },
  ]
  return <nav aria-label="戦略の表示" className="grid w-full max-w-sm grid-cols-2 gap-1">
    {links.map(({ label, to, active, Icon }) => (
      <Link key={to} to={to} state={{ pageTop: true }} aria-current={active ? 'page' : undefined}
        className="route-choice flex min-h-11 items-center justify-center gap-1.5 px-2 type-body font-medium focus-visible:outline-2 focus-visible:outline-ring">
        <Icon aria-hidden="true" className="size-4 shrink-0" />{label}
      </Link>
    ))}
  </nav>
}

function StageCard({ item, index, last }: { item: StrategyStage; index: number; last: boolean }) {
  const { Icon, label, color } = STAGE_STATUS[item.status]
  return <li className="relative grid min-w-0 content-start gap-2 rounded-lg border bg-surface p-3">
    <div className="flex flex-wrap items-center justify-between gap-2">
      <span className="grid size-7 shrink-0 place-items-center rounded-full bg-selection type-numeric font-semibold">{index + 1}</span>
      <span className={`inline-flex items-center gap-1 type-meta ${color}`}><Icon aria-hidden="true" className="size-4" />{label}</span>
    </div>
    <h3 className="type-heading">{item.label}</h3>
    <p className="type-body report-prose">{item.summary}</p>
    {item.details.length > 0 && <details className="type-meta text-muted-foreground">
      <CardDisclosureSummary>詳しく見る</CardDisclosureSummary>
      <ul className="grid list-disc gap-1.5 pl-4">{item.details.map((detail, i) => <li key={i}>{detail}</li>)}</ul>
    </details>}
    {!last && <><ArrowDown aria-hidden="true" className="absolute -bottom-[21px] left-[calc(50%-8px)] size-4 text-muted-foreground sm:hidden" /><ArrowRight aria-hidden="true" className="absolute top-[calc(50%-8px)] -right-5 z-10 hidden size-4 text-muted-foreground xl:block" /></>}
  </li>
}

export function StrategyMap({ view }: { view: StrategyView }) {
  return <>
    <SectionCard title="現行の戦略" padded>
      <p className="report-prose type-body">{view.objective}</p>
    </SectionCard>
    <SectionCard title="判断の流れ" hint="現状の判断の流れを示します。実装済みはシステムが処理している段階、人が判断は人の判断が必要な段階、検討中は未実装のものです。" padded>
      <ol className="grid gap-6 sm:grid-cols-2 lg:grid-cols-3 xl:grid-cols-6">
        {view.map.map((item, index) => <StageCard key={item.id} item={item} index={index} last={index === view.map.length - 1} />)}
      </ol>
    </SectionCard>
    {view.experiment !== null && <SectionCard title="次の改善案" padded>
      <div className="flex flex-wrap items-center justify-between gap-3">
        <p className="report-prose type-body">{view.experiment.proposal.label}</p>
        <Button asChild variant="outline" className="min-h-11"><Link to={LAB_PATH} state={{ pageTop: true }}>戦略ラボを見る<ChevronRight aria-hidden="true" /></Link></Button>
      </div>
    </SectionCard>}
  </>
}

function Rate({ value, className }: { value: string | null; className?: string }) {
  if (value === null) return <span className="type-meta text-muted-foreground">未確認</span>
  return <NumericText text={formatComparisonFraction(value)} className={className} />
}

function Criteria({ title, rule }: { title: string; rule: StrategyExperiment['baseline'] }) {
  return <div className="grid content-start gap-2 rounded-lg border bg-surface p-3">
    <p className="type-meta font-medium text-muted-foreground">{title}</p>
    <h3 className="type-heading">{rule.label}</h3>
    <dl className="grid gap-1.5 type-body">
      <div className="flex flex-wrap items-baseline justify-between gap-x-2">
        <dt>通常想定</dt><dd><Rate value={rule.usual_minimum_return} className="font-semibold" />以上</dd>
      </div>
      <div className="flex flex-wrap items-baseline justify-between gap-x-2">
        <dt>景気悪化想定</dt><dd>{rule.recession_minimum_return === null ? '条件なし' : <><Rate value={rule.recession_minimum_return} className="font-semibold" />以上</>}</dd>
      </div>
    </dl>
  </div>
}

function reportHref(item: StrategyRow, market: StrategyExperiment['source']['market']) {
  return `/opportunities/${market.toLowerCase()}?${new URLSearchParams({ assessment: item.assessment_id })}`
}

function TradeoffExample({ title, item, market }: { title: string; item: StrategyRow; market: StrategyExperiment['source']['market'] }) {
  return <Link to={reportHref(item, market)} className="route-choice grid min-w-0 gap-1.5 rounded-lg border p-3 focus-visible:outline-2 focus-visible:outline-ring">
    <span className="type-meta">{title}</span>
    <span className="flex items-center justify-between gap-2 type-heading text-foreground"><span className="min-w-0 wrap-anywhere">{item.company_name ?? item.ticker}</span><ChevronRight aria-hidden="true" className="size-4 shrink-0" /></span>
    <span className="grid grid-cols-2 gap-x-2 type-meta"><span>通常想定 <Rate value={item.usual_return} className="type-heading text-foreground" /></span><span>景気悪化想定 <Rate value={item.recession_return} className="type-heading text-foreground" /></span></span>
  </Link>
}

function ComparisonSummary({ experiment }: { experiment: StrategyExperiment }) {
  const { counts, coverage } = experiment
  const paired = coverage.paired_decidable
  const before = counts.both + counts.baseline_only
  const after = counts.both + counts.proposal_only
  // Show the actual trade-off, not an additional candidate ranking. The example
  // that meets both is a representative row; among dropped rows, the strongest
  // already-computed normal case illustrates the upside forgone.
  const retained = experiment.rows.find(item => item.cohort === 'both')
  const dropped = experiment.rows.filter(item => item.cohort === 'baseline_only' && item.usual_return !== null)
    .sort((a, b) => Number(b.usual_return) - Number(a.usual_return))[0]
  return <SectionCard title="条件変更の比較" description={`比較可能 ${paired} / ${coverage.total}件`} hint="同じ評価原稿から条件適合だけを比較しています。発掘全体・価格の約定可能性・将来損益の検証ではありません。通常・景気悪化の収益率は、各社原稿の条件ごとの期末価格試算（配当抜き、売買費用控除後、税引前）です。各社の景気悪化想定の強さは異なります。" padded>
    <div className="grid gap-4">
      <div className="flex flex-wrap items-center justify-center gap-4" aria-label={`試案間の適合数：${before}件から${after}件`}>
        <div className="grid justify-items-center"><p className="type-meta text-muted-foreground">仮基準 B0</p><span className="type-page type-numeric">{before}<span className="ml-1 type-meta font-normal">件</span></span></div>
        <ArrowRight className="size-7 text-muted-foreground" aria-hidden="true" />
        <div className="grid justify-items-center"><p className="type-meta text-muted-foreground">変更案 B1</p><span className="type-page type-numeric text-primary-ink">{after}<span className="ml-1 type-meta font-normal text-foreground">件</span></span></div>
      </div>
      {coverage.total > 0 && <div className="flex h-5 overflow-hidden rounded-md border border-border-strong" aria-hidden="true">
        {GROUPS.map(group => counts[group.id] > 0 && <span key={group.id} className={group.color} style={{ flexGrow: counts[group.id] }} />)}
      </div>}
      <dl className="grid grid-cols-2 gap-2 sm:grid-cols-5">
        {GROUPS.map(group => <div key={group.id} className="grid content-start gap-1 rounded-lg bg-surface-subtle p-2">
          <dt className="flex items-center gap-1.5 type-meta"><span aria-hidden="true" className={`size-2.5 shrink-0 rounded-sm border border-border-strong ${group.color}`} />{group.label}</dt>
          <dd className="type-heading type-numeric">{counts[group.id]}<span className="ml-1 type-meta font-normal text-muted-foreground">件</span></dd>
        </div>)}
      </dl>
      {(retained || dropped) && <div className="grid gap-2 sm:grid-cols-2">
        {retained && <TradeoffExample title="残った例" item={retained} market={experiment.source.market} />}
        {dropped && <TradeoffExample title="通常想定の高い脱落例" item={dropped} market={experiment.source.market} />}
      </div>}
      <div className="grid gap-1 type-meta text-muted-foreground"><p>通常想定 {coverage.usual_bound}/{coverage.total}件 · 景気悪化想定 {coverage.recession_bound}/{coverage.total}件</p><p>同一レポートの机上比較。将来の運用実績は未検証です。</p></div>
    </div>
  </SectionCard>
}

function ReportRow({ item, market }: { item: StrategyRow; market: StrategyExperiment['source']['market'] }) {
  const href = reportHref(item, market)
  return <li className="grid gap-2 py-3 lg:grid-cols-[minmax(12rem,1.3fr)_minmax(0,1fr)_minmax(0,1fr)_minmax(0,0.8fr)] lg:items-start">
    <Link to={href} className="route-choice flex min-h-11 min-w-0 items-center justify-between gap-1 p-1.5 focus-visible:outline-2 focus-visible:outline-ring">
      <div className="min-w-0"><span className="block type-heading wrap-anywhere text-foreground">{item.company_name ?? item.ticker}</span><span className="type-meta">{item.ticker} · 評価レポート</span></div>
      <ChevronRight aria-hidden="true" className="size-4 shrink-0" />
    </Link>
    <div className="grid grid-cols-2 gap-x-2 gap-y-1 px-1.5 lg:col-span-2 lg:px-0">
      <div className="min-w-0">
        <p className="type-meta text-muted-foreground">通常想定</p>
        <Rate value={item.usual_return} className="type-heading" />
        {item.usual_label !== null && <p className="type-meta wrap-anywhere text-muted-foreground">{item.usual_label}</p>}
      </div>
      <div className="min-w-0">
        <p className="type-meta text-muted-foreground">景気悪化想定</p>
        <Rate value={item.recession_return} className="type-heading" />
        {item.recession_label !== null && <p className="type-meta wrap-anywhere text-muted-foreground">{item.recession_label}</p>}
        {item.recession_unavailable_reason !== null && <p className="type-meta text-muted-foreground">{item.recession_unavailable_reason}</p>}
      </div>
    </div>
    <div className="flex flex-wrap items-center gap-2 px-1.5 type-meta lg:px-0"><span>B0 {DECISIONS[item.baseline_status]}</span><ArrowRight aria-hidden="true" className="size-3" /><span className="font-medium">B1 {DECISIONS[item.proposal_status]}</span></div>
  </li>
}

function ReportComparison({ experiment }: { experiment: StrategyExperiment }) {
  return <SectionCard title="銘柄別の比較" hint="固定時の元レポートへのリンクです。再評価で元レポートが現行一覧にない場合は表示できません。" padded>
    <div className="divide-y">
      {GROUPS.filter(group => experiment.counts[group.id] > 0).map(group => (
        <details key={group.id}>
          <summary className="min-h-11 cursor-pointer rounded-sm py-3 type-heading focus-visible:outline-2 focus-visible:outline-ring">
            <span className="ml-1">{group.label} · {experiment.counts[group.id]}件</span>
          </summary>
          <ul className="divide-y border-t">{experiment.rows.filter(item => item.cohort === group.id).map(item => <ReportRow key={item.assessment_id} item={item} market={experiment.source.market} />)}</ul>
        </details>
      ))}
    </div>
  </SectionCard>
}

export function StrategyLab({ view }: { view: StrategyView }) {
  const experiment = view.experiment
  if (experiment === null) return <p role="status" className="type-body">改善案はまだ公開されていません。</p>
  const { source, reference, cost } = experiment
  return <>
    <SectionCard title="AIの改善提案" description="試案 · 本番戦略には未採用" padded>
      <div className="grid gap-4">
        <p className="type-body report-prose">{experiment.change_reason}</p>
        <p className="type-meta text-muted-foreground">期末収益率（配当抜き・売買費用控除後、税引前）</p>
        <div className="grid gap-2 sm:grid-cols-[1fr_auto_1fr] sm:items-center">
          <Criteria title="仮基準 B0" rule={experiment.baseline} />
          <ArrowDown aria-hidden="true" className="mx-auto size-5 text-muted-foreground sm:hidden" /><ArrowRight aria-hidden="true" className="hidden size-5 text-muted-foreground sm:block" />
          <Criteria title="変更案 B1" rule={experiment.proposal} />
        </div>
      </div>
    </SectionCard>
    <ComparisonSummary experiment={experiment} />
    <SectionCard title="比較の対象" hint="既刊の正式評価は参照資料です。B0とB1の比較は同一資料を用いた条件変更の机上検証であり、正式評価の判定・発掘戦略・投資成果を変更するものではありません。" padded>
      <div className="grid gap-3 type-body">
        <div><p>{source.market === 'JP' ? '日本株' : '米国株'} · {source.report_count}件{view.source_receipt && <span className="type-meta text-muted-foreground">（固定時の公開一覧 {view.source_receipt.public_report_count}件中）</span>} · 評価日 <time dateTime={source.as_of}>{source.as_of}</time></p><p className="type-meta text-muted-foreground">価格基準 <time dateTime={source.quote_date}>{source.quote_date}</time> · 期間末 <time dateTime={source.horizon_end}>{source.horizon_end}</time> · 売買費用：買付 <Rate value={cost.buy_fraction} /> / 売却 <Rate value={cost.sell_fraction} /></p></div>
        <div className="rounded-lg bg-surface-subtle p-3">
          <p className="type-meta font-medium">既刊の査読結果（A・参照）</p>
          <p className="mt-1">支持 {reference.supported}件 · 判断保留 {reference.undetermined}件 · 不支持 {reference.not_supported}件</p>
        </div>
      </div>
    </SectionCard>
    <ReportComparison experiment={experiment} />
  </>
}

export function StrategyPage() {
  const location = useLocation()
  const lab = new URLSearchParams(location.search).get('view') === 'lab'
  const [state, setState] = useState<ReadState>({ status: 'loading' })
  const [retry, setRetry] = useState(0)
  useEffect(() => {
    const { read, cancel } = pageReads()
    read<unknown>('/api/strategy', body => setState({ status: 'loaded', view: parseStrategyView(body) }), reason => setState({ status: strategyReadFailure(reason) }))
    return cancel
  }, [retry])

  return <PageShell title="戦略" width="reading">
    <StrategyNavigation lab={lab} />
    {state.status === 'loading' && <LoadingIndicator fromRouteStart={retry === 0} label="戦略を読み込んでいます" />}
    {state.status === 'unpublished' && <p className="type-body" role="status">戦略はまだ公開されていません。</p>}
    {state.status === 'unauthorized' && <p className="type-body" role="alert">認証が必要です。</p>}
    {state.status === 'error' && <div className="space-y-3">
      <p className="type-body" role="alert">戦略を読み込めませんでした。</p>
      <Button onClick={() => { setState({ status: 'loading' }); setRetry(value => value + 1) }} type="button" variant="outline">再読み込み</Button>
    </div>}
    {state.status === 'loaded' && (lab ? <StrategyLab view={state.view} /> : <StrategyMap view={state.view} />)}
  </PageShell>
}
