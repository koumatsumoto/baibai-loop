import { ArrowDown, ArrowRight, ArrowLeftRight, Globe, Search, Scale, ShieldCheck, Target, Workflow, FlaskConical, ChevronRight } from 'lucide-react'
import { useEffect, useState } from 'react'
import { Link, useLocation, useOutletContext } from 'react-router'

import { pageReads } from '../api/page-reads'
import { failedDate, strategyDates, type SetDisplayedDates } from '../api/system-dates'
import { OPPORTUNITY_CONCLUSIONS, OPPORTUNITY_MARKETS, publicOpportunityEvidence } from '../api/opportunities'
import { parseStrategyView, strategyReadFailure, type StrategyExperiment, type StrategyRow, type StrategyStage } from '../api/strategy'
import type { StrategyView, TrialReview } from '../api/types'
import { LoadingIndicator } from '../components/LoadingIndicator'
import { NumericText } from '../components/NumericText'
import { PageShell } from '../components/PageShell'
import { SectionCard } from '../components/SectionCard'
import { StrategyScatter } from '../components/StrategyScatter'
import { StrategyDiscoveryCard } from '../components/StrategyDiscoveryCard'
import { StrategyPriceObservationCard } from '../components/StrategyPriceObservationCard'
import { StrategyYenCashCard } from '../components/StrategyYenCashCard'
import { TrialReviewSummary } from '../components/StrategyTrialReview'
import { Button } from '../components/ui/button'
import { CardDisclosureSummary } from '../components/ui/card'
import { Table, TableHeader, TableBody, TableRow, TableHead, TableCell } from '../components/ui/table'
import { formatComparisonFraction, formatEstimatedAmount, formatGroupedDecimal, formatJstDateTime, formatLocalAmount } from '../lib/format'
import { ETF_COUNTRIES, etfCountry, etfResearchHref, STRATEGY_PATH, strategyAreaHref, strategyNavigationState, readWorldReturn, worldReturnHref, type EtfCountry, type WorldReturnContext } from '../lib/nav'
import { STRATEGY_GROUPS, strategyReportHref } from '../lib/strategy-presentation'

const MAP_PATH = STRATEGY_PATH
const LAB_PATH = `${STRATEGY_PATH}?view=lab`
const labHref = (country?: EtfCountry) => country ? LAB_PATH + '&area=' + country : LAB_PATH

type ReadState =
  | { status: 'loading' | 'unpublished' | 'unauthorized' | 'error' }
  | { status: 'loaded', view: StrategyView }

// Presentation groups the actual strategy's ordered decisions. Their financial
// content remains in the versioned strategy map, not in the frontend.
const PHASES = [
  { label: '候補を見つける', ids: ['market', 'discovery'] },
  { label: '価値と買値を決める', ids: ['valuation', 'entry'] },
  { label: '保有と出口を見直す', ids: ['hold', 'exit'] },
] as const

const STAGE_ICONS = { market: Globe, discovery: Search, valuation: Scale, entry: Target, hold: ShieldCheck, exit: ArrowLeftRight } as const satisfies Record<StrategyStage['id'], typeof Globe>

const DECISIONS = {
  meets: '適合', not_meet: '非適合', unavailable: '不明',
} as const satisfies Record<StrategyRow['baseline_status'], string>

function StrategyNavigation({ lab, country, worldReturn }: { lab: boolean, country?: EtfCountry, worldReturn?: WorldReturnContext }) {
  const links = [
    { label: '戦略マップ', to: country ? strategyAreaHref(country) : MAP_PATH, active: !lab, Icon: Workflow },
    { label: '戦略ラボ', to: labHref(country), active: lab, Icon: FlaskConical },
  ]
  return <nav aria-label="戦略の表示" className="grid w-full max-w-sm grid-cols-2 gap-1">
    {links.map(({ label, to, active, Icon }) => (
      <Link key={to} to={to} state={strategyNavigationState(worldReturn)} aria-current={active ? 'page' : undefined}
        className="route-choice flex min-h-11 items-center justify-center gap-1.5 px-2 type-body font-medium focus-visible:outline-2 focus-visible:outline-ring">
        <Icon aria-hidden="true" className="size-4 shrink-0" />{label}
      </Link>
    ))}
  </nav>
}

function StageNode({ item, country, worldReturn }: { item: StrategyStage, country?: EtfCountry, worldReturn?: WorldReturnContext }) {
  const Icon = STAGE_ICONS[item.id]
  return <article className="grid min-w-0 content-start gap-2 rounded-lg border p-3 sm:p-4">
    <div className="flex items-center gap-2">
      <span className="grid size-8 shrink-0 place-items-center rounded-lg bg-surface-subtle text-primary-ink"><Icon aria-hidden="true" className="size-5" strokeWidth={1.8} /></span>
      <h4 className="type-heading">{item.label}</h4>
    </div>
    <p className="type-body report-prose">{item.summary}</p>
    {item.details.length > 0 && <ul className={item.id === 'discovery' ? 'grid gap-2 sm:grid-cols-2' : 'grid list-disc gap-1.5 pl-4 type-body text-muted-foreground'}>
      {item.details.map((detail, index) => <li key={index} className={item.id === 'discovery' ? 'min-w-0 rounded-lg bg-surface-subtle p-2 type-body text-foreground report-prose' : 'report-prose'}>{detail}</li>)}
    </ul>}
    {item.id === 'market' && <Link to={worldReturnHref(worldReturn, country)} className="route-choice flex min-h-11 items-center justify-between gap-2 px-2 type-body font-medium focus-visible:outline-2 focus-visible:outline-ring">
      世界経済の観測を見る<ChevronRight aria-hidden="true" className="size-4 shrink-0 text-muted-foreground" />
    </Link>}
  </article>
}

function MarketAssessmentCard({ assessment }: { assessment: NonNullable<StrategyView['market_assessment']> }) {
  // Multiple claims can cite different selections from the same saved original.
  // Only collapse identical visible original references with the same dates/status;
  // an unlinked private reference cannot identify another source.
  const sources: typeof assessment.sources = []
  const sourceNumbers = new Map<string, number>()
  for (const source of assessment.sources) {
    const existing = source.reference === null ? -1 : sources.findIndex(row => row.reference === source.reference
      && row.observation_as_of === source.observation_as_of && row.available_at === source.available_at && row.status === source.status)
    const index = existing < 0 ? sources.push(source) - 1 : existing
    sourceNumbers.set(source.input_id, index + 1)
  }
  const multipleSources = sources.length > 1
  const sourceStatus = (source: typeof sources[number]) => source.status === 'missing' ? '未確認' : source.status === 'failed' ? '取得失敗' : null
  function claimContent(claim: typeof assessment.changes[number]) {
    const numbers = [...new Set((claim.source_ids ?? []).flatMap(id => {
      const number = sourceNumbers.get(id)
      return number === undefined ? [] : [number]
    }))].sort((a, b) => a - b)
    return <>{claim.summary}{multipleSources && numbers.length > 0 && <span className="type-meta text-muted-foreground">
      {' ［'}{numbers.map((number, index) => {
        const source = sources[number - 1]!
        const url = publicOpportunityEvidence(source.reference)
        const label = '出典' + number
        const status = sourceStatus(source)
        return <span key={number}>{index > 0 && '・'}
          {url ? <a className="text-foreground underline underline-offset-2 focus-visible:outline-2 focus-visible:outline-ring" href={url} target="_blank" rel="noreferrer noopener">{label}</a> : label}
          {status && '（' + status + '）'}
        </span>
      })}］
    </span>}</>
  }
  const groups = [
    ['観測した変化', assessment.changes],
    ['反対の見方', assessment.counter_evidence],
    ['未確認の条件', assessment.uncertainties],
  ] as const
  return <SectionCard title="市場判断" description={<time dateTime={assessment.as_of}>{assessment.as_of}</time>} padded
    hint="観測をもとにしたその時点の判断です。実際の個社の需要・費用・資金調達への波及を確認してから評価します。恒久的な戦略や固定の検証結果は変更しません。">
    <div className="grid gap-3">
      <p className="type-body report-prose">{assessment.summary}</p>
      {assessment.implications.length > 0 && <div className="grid gap-2 border-t pt-3">
        <h3 className="type-heading">次の銘柄調査で確認すること</h3>
        <ul className="grid list-disc gap-2 pl-4 type-body">{assessment.implications.map((claim, i) =>
          <li className="report-prose" key={i}>{claimContent(claim)}</li>)}</ul>
      </div>}
      {groups.some(([, claims]) => claims.length > 0) && <details className="border-t pt-2 type-body">
        <CardDisclosureSummary>根拠・反証</CardDisclosureSummary>
        <div className="mt-2 grid gap-3">
          {groups.map(([title, claims]) => claims.length > 0 && <div key={title} className="grid gap-1.5">
            <h4 className="type-heading">{title}</h4>
            <ul className="grid list-disc gap-1.5 pl-4">{claims.map((claim, i) =>
              <li className="report-prose" key={i}>{claimContent(claim)}</li>)}</ul>
          </div>)}
        </div>
      </details>}
      <details className="border-t pt-2 type-body">
        <CardDisclosureSummary>{sources.length > 0 ? '出典・情報時点（' + sources.length + '件）' : '情報時点'}</CardDisclosureSummary>
        <div className="mt-2 grid gap-3">
          {sources.length > 0 && <ul className="grid gap-1.5 type-meta text-muted-foreground">
            {sources.map((source, index) => {
              const url = publicOpportunityEvidence(source.reference)
              const title = source.reference?.startsWith('baibai-serving/views/world.json#')
                ? '世界経済の固定観測版' : url ? new URL(url).hostname : '保存資料'
              return <li key={source.input_id}>
                {multipleSources && <>出典{index + 1} · </>}
                {url ? <a className="text-foreground underline underline-offset-2" href={url} target="_blank" rel="noreferrer noopener">{title}</a> : title}
                {source.observation_as_of && <> · {source.observation_as_of}</>}
                {sourceStatus(source) && ' · ' + sourceStatus(source)}
                {' · 利用可能 '}<time dateTime={source.available_at}>{formatJstDateTime(source.available_at)} JST</time>
              </li>
            })}
          </ul>}
          <p className="type-meta text-muted-foreground">
            情報締切 <time dateTime={assessment.known_at}>{formatJstDateTime(assessment.known_at)} JST</time>
            {' · 判断受付 '}<time dateTime={assessment.recorded_at}>{formatJstDateTime(assessment.recorded_at)} JST</time>
          </p>
        </div>
      </details>
    </div>
  </SectionCard>
}

export function StrategyMap({ view, country, worldReturn }: { view: StrategyView, country?: EtfCountry, worldReturn?: WorldReturnContext }) {
  const byId = new Map(view.map.map(stage => [stage.id, stage]))
  const reviewedTopics = [
    ...(view.discovery_comparison !== null ? ['発掘方法'] : []),
    ...(view.price_observation !== null ? ['過去の値動き'] : []),
    ...(view.experiment !== null ? ['買付条件'] : []),
    ...(view.yen_cash_comparison ? ['米国株と円現金'] : []),
  ]
  return <>
  <div className="flex items-start gap-2.5 border-l-2 border-primary-action pl-3">
    <Target aria-hidden="true" className="mt-0.5 size-4 shrink-0 text-primary-ink" />
    <p className="type-body report-prose">{view.objective}</p>
  </div>
  {view.market_assessment && <MarketAssessmentCard assessment={view.market_assessment} />}
  <SectionCard title="現行の戦略" padded>
    <div className="grid gap-4">
      <ol className="grid gap-3">
        {PHASES.map((phase, index) => <li key={phase.label} className="grid gap-3">
          <div className="grid gap-2">
            <h3 className="type-body font-medium text-muted-foreground">{phase.label}</h3>
            <div className="grid items-stretch gap-2 md:grid-cols-[minmax(0,1fr)_auto_minmax(0,1fr)]">
              <StageNode item={byId.get(phase.ids[0])!} country={country} worldReturn={worldReturn} />
              <div aria-hidden="true" className="grid place-items-center text-primary-ink"><ArrowDown className="size-5 md:hidden" /><ArrowRight className="hidden size-5 md:block" /></div>
              <StageNode item={byId.get(phase.ids[1])!} country={country} worldReturn={worldReturn} />
            </div>
          </div>
          {index < PHASES.length - 1 && <ArrowDown aria-hidden="true" className="mx-auto size-5 text-primary-ink" />}
        </li>)}
      </ol>
      {reviewedTopics.length > 0 && <div className="border-t pt-3">
        <Link to={labHref(country)} state={strategyNavigationState(worldReturn)} className="route-choice flex min-h-11 items-center justify-between gap-3 p-2 focus-visible:outline-2 focus-visible:outline-ring">
          <span className="min-w-0">
            <span className="block type-heading text-foreground">改善の判断・検証結果を見る</span>
            <span className="mt-0.5 block type-meta text-muted-foreground">{reviewedTopics.join('・')}</span>
          </span>
          <ChevronRight aria-hidden="true" className="size-4 shrink-0 text-muted-foreground" />
        </Link>
      </div>}
    </div>
  </SectionCard>
  <nav aria-label="調査へ進む" className="grid grid-cols-2 gap-2 sm:grid-cols-3">
    {Object.entries(OPPORTUNITY_MARKETS).map(([id, market]) => <Link key={id} to={'/opportunities/' + id} className="route-choice flex min-h-11 items-center justify-between gap-2 px-3 py-2 type-heading focus-visible:outline-2 focus-visible:outline-ring">
      <span className="flex items-center gap-1.5"><Search aria-hidden="true" className="size-4 shrink-0 text-primary-ink" />{market.label}の調査</span><ChevronRight aria-hidden="true" className="size-4 shrink-0" />
    </Link>)}
    <Link to={etfResearchHref(country)} className="route-choice col-span-2 flex min-h-11 items-center justify-between gap-2 px-3 py-2 type-heading focus-visible:outline-2 focus-visible:outline-ring sm:col-span-1">
      <span className="flex items-center gap-1.5"><Search aria-hidden="true" className="size-4 shrink-0 text-primary-ink" />{country ? ETF_COUNTRIES[country] + 'のETF調査' : 'ETFの調査'}</span><ChevronRight aria-hidden="true" className="size-4 shrink-0" />
    </Link>
  </nav>
  </>
}

function Rate({ value, className }: { value: string | null; className?: string }) {
  if (value === null) return <span className="type-meta text-muted-foreground">未確認</span>
  return <NumericText text={formatComparisonFraction(value)} className={className} />
}

function CriteriaComparison({ experiment }: { experiment: StrategyExperiment }) {
  const { baseline, proposal } = experiment
  return <Table className="table-fixed type-body">
    <caption className="sr-only">比較する期末収益率の条件</caption>
    <TableHeader className="bg-muted/60"><TableRow className="hover:bg-transparent">
      <TableHead scope="col" className="h-auto py-2 type-meta text-muted-foreground">条件</TableHead>
      <TableHead scope="col" className="h-auto py-2 text-right type-meta text-muted-foreground">基準案</TableHead>
      <TableHead scope="col" className="h-auto py-2 text-right type-meta text-muted-foreground">変更案</TableHead>
    </TableRow></TableHeader>
    <TableBody className="border-b">
      <TableRow className="hover:bg-transparent">
        <TableHead scope="row" className="h-auto whitespace-normal">通常想定</TableHead>
        <TableCell className="text-right whitespace-normal"><Rate value={baseline.usual_minimum_return} />以上</TableCell>
        <TableCell className="text-right font-medium whitespace-normal"><Rate value={proposal.usual_minimum_return} />以上</TableCell>
      </TableRow>
      <TableRow className="hover:bg-transparent">
        <TableHead scope="row" className="h-auto whitespace-normal">景気悪化想定</TableHead>
        <TableCell className="text-right whitespace-normal">{baseline.recession_minimum_return === null ? '条件なし' : <><Rate value={baseline.recession_minimum_return} />以上</>}</TableCell>
        <TableCell className="text-right font-medium whitespace-normal text-primary-ink">{proposal.recession_minimum_return === null ? '条件なし' : <><Rate value={proposal.recession_minimum_return} />以上</>}</TableCell>
      </TableRow>
    </TableBody>
  </Table>
}

function TrialPriceBasis({ item, market }: { item: StrategyRow; market: StrategyExperiment['source']['market'] }) {
  const currency = market === 'JP' ? 'JPY' : 'USD'
  const terminalPrice = (value: string | null) => value === null ? '未確認' : <NumericText text={formatEstimatedAmount(value, currency).replace(` ${currency}`, '')} />
  const bound = item.proposal_entry_bound
  const entryPrice = bound.status === 'bounded' && bound.maximum_price !== null
    ? Number(bound.maximum_price) === 0 ? '成立する買値なし' : <NumericText text={formatGroupedDecimal(bound.maximum_price)} />
    : bound.status === 'below_display_unit' ? <NumericText text={market === 'JP' ? '1未満' : '0.01未満'} />
      : bound.status === 'unbounded' ? '制限なし' : '未確認'
  return <span className="col-span-full min-w-0 type-meta text-muted-foreground">
    基準株価 <NumericText text={formatLocalAmount(item.quote_price, currency)} /> · 期末試算（通常／悪化） {terminalPrice(item.usual_terminal_value)}／{terminalPrice(item.recession_terminal_value)}
    {' · 試案買値上限 '}{entryPrice}
  </span>
}

function TradeoffExample({ title, item, market }: { title: string; item: StrategyRow; market: StrategyExperiment['source']['market'] }) {
  return <Link to={strategyReportHref(item, market)} className="route-choice grid min-w-0 gap-1.5 p-3 type-meta focus-visible:outline-2 focus-visible:outline-ring">
    <span className="type-meta">{title}{item.cohort === 'proposal_only' && <> · 元の評価：{OPPORTUNITY_CONCLUSIONS[item.conclusion]}</>}</span>
    <span className="flex items-center justify-between gap-2 type-heading text-foreground"><span className="min-w-0 wrap-anywhere">{item.company_name ?? item.ticker}</span><ChevronRight aria-hidden="true" className="size-4 shrink-0" /></span>
    <span className="grid grid-cols-2 gap-x-2 type-meta"><span>通常想定<span className="block"><Rate value={item.usual_return} className="type-heading text-foreground" /></span></span><span>景気悪化想定<span className="block"><Rate value={item.recession_return} className="type-heading text-foreground" /></span></span></span>
    <TrialPriceBasis item={item} market={market} />
  </Link>
}

function ComparisonSummary({ view, experiment, review }: { view: StrategyView; experiment: StrategyExperiment; review: TrialReview }) {
  const { counts, coverage, source, cost, reference } = experiment
  const paired = coverage.paired_decidable
  const before = counts.both + counts.baseline_only
  const after = counts.both + counts.proposal_only
  const retained = experiment.rows.find(item => item.cohort === 'both')
  const added = experiment.rows.find(item => item.cohort === 'proposal_only')
  // A representative trade-off, not a ranking or a new recommendation.
  const excluded = experiment.rows.filter(item => item.cohort === 'baseline_only')
  const excludedSupported = excluded.filter(item => item.conclusion === 'supported').length
  const dropped = excluded.filter(item => item.usual_return !== null)
    .sort((a, b) => Number(b.usual_return) - Number(a.usual_return))[0]
  const width = (count: number) => 100 * count / paired
  return <SectionCard title="買付条件の比較" description={`${experiment.proposal.label}（試案）`} hint={<div className="grid gap-2">
    <p>{experiment.change_reason}</p>
    <p>同一資料の条件適合を比較しており、全市場の発掘成績、約定可能性や将来損益の検証ではありません。各社の景気悪化想定の強さは異なります。通常想定が条件を満たさなければ、景気悪化想定が未確認でも非適合と判定します。</p>
    <p>価格基準 <time dateTime={source.quote_date}>{source.quote_date}</time>。株価・期末試算は固定評価の1株価格（現地通貨）で、現在値・注文価格ではありません。期末試算・収益率は表示用に丸め、条件適否は丸め前の値で判定します。試案買値上限は設定条件をすべて満たす参考価格（円／セント単位で切捨て、呼値や注文価格ではありません）。費用仮定：買付 <Rate value={cost.buy_fraction} />、売却 <Rate value={cost.sell_fraction} />。</p>
    <p>既刊の正式評価（参照のみ）：支持 {reference.supported}件、判断保留 {reference.undetermined}件、不支持 {reference.not_supported}件。</p>
  </div>} padded>
    <div className="grid min-w-0 gap-4">
      <p className="type-meta text-muted-foreground">{source.market === 'JP' ? '日本株' : '米国株'} {source.report_count}件{view.source_receipt && `（固定時の公開一覧${view.source_receipt.public_report_count}件中）`} · 評価日 <time dateTime={source.as_of}>{source.as_of}</time> · 期末 <time dateTime={source.horizon_end}>{source.horizon_end}</time>。同一レポートの机上比較で、将来の運用実績は未検証です。</p>
      <TrialReviewSummary review={review} comparisonFact={excluded.length > 0
        ? `試案で外れる${excluded.length}件のうち、元の評価で「${OPPORTUNITY_CONCLUSIONS.supported}」だったのは${excludedSupported}件です。`
        : undefined} />
      <div className="rounded-lg bg-surface-subtle p-3 sm:p-4">
        {paired === 0 ? <p role="status" className="type-body text-muted-foreground">両案を比較できる銘柄は未確認（0/{coverage.total}件）</p> : <>
          <p className="type-meta text-muted-foreground">条件適合数（両案の適否判定 {paired}/{coverage.total}件）</p>
          <div className="mt-2 flex items-center gap-3" aria-label={`両案の適否を判定できた銘柄の適合数：${before}件から${after}件`}>
            <div className="grid justify-items-start gap-0.5"><p className="type-meta text-muted-foreground">基準案</p><span className="text-lg font-semibold type-numeric">{before}<span className="ml-1 type-meta font-normal">件</span></span></div>
            <ArrowRight className="size-5 shrink-0 text-muted-foreground" aria-hidden="true" />
            <div className="grid justify-items-start gap-0.5"><p className="type-meta text-muted-foreground">変更案</p><span className="text-lg font-semibold type-numeric text-primary-ink">{after}<span className="ml-1 type-meta font-normal text-foreground">件</span></span></div>
            <div aria-hidden="true" className="ml-auto grid min-w-0 flex-1 gap-2 self-center">
              <div className="h-2 rounded-full bg-surface"><div className="h-2 rounded-full bg-muted-foreground" style={{width: width(before) + '%'}} /></div>
              <div className="h-2 rounded-full bg-surface"><div className="h-2 rounded-full bg-primary-ink" style={{width: width(after) + '%'}} /></div>
            </div>
          </div>
        </>}
      </div>
      <CriteriaComparison experiment={experiment} />
      <div className="grid gap-1 border-t pt-3">
        <h3 className="type-heading">利益余地と景気悪化時の収益率</h3>
        <p className="type-meta text-muted-foreground">期末価格試算に基づく収益率（配当抜き・売買費用控除後、税引前）</p>
      </div>
      <div className="grid min-w-0 gap-4 lg:grid-cols-[minmax(0,1.1fr)_minmax(0,.9fr)] lg:items-start">
        <StrategyScatter experiment={experiment} />
        {(retained || dropped || added) && <div className="divide-y border-y">
          {retained && <TradeoffExample title="変更後も適合する例" item={retained} market={source.market} />}
          {dropped && <TradeoffExample title="通常想定の高い脱落例" item={dropped} market={source.market} />}
          {added && <TradeoffExample title="変更後に加わった例" item={added} market={source.market} />}
        </div>}
      </div>
    </div>
  </SectionCard>
}

function ReportRow({ item, market }: { item: StrategyRow; market: StrategyExperiment['source']['market'] }) {
  const href = strategyReportHref(item, market)
  return <li className="grid gap-2 py-3 lg:grid-cols-[minmax(12rem,1.3fr)_minmax(0,1fr)_minmax(0,1fr)_minmax(0,0.8fr)] lg:items-start">
    <Link to={href} className="route-choice flex min-h-11 min-w-0 items-center justify-between gap-1 p-1.5 focus-visible:outline-2 focus-visible:outline-ring">
      <div className="min-w-0"><span className="block type-heading wrap-anywhere text-foreground">{item.company_name ?? item.ticker}</span><span className="type-meta wrap-anywhere">{item.ticker} · 元の評価：{OPPORTUNITY_CONCLUSIONS[item.conclusion]}</span></div>
      <ChevronRight aria-hidden="true" className="size-4 shrink-0" />
    </Link>
    <div className="grid grid-cols-2 gap-x-2 gap-y-1 px-1.5 lg:col-span-2 lg:px-0">
      <TrialPriceBasis item={item} market={market} />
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
    <div className="flex flex-wrap items-center gap-2 px-1.5 type-meta lg:px-0"><span>基準案 {DECISIONS[item.baseline_status]}</span><ArrowRight aria-hidden="true" className="size-3" /><span className="font-medium">変更案 {DECISIONS[item.proposal_status]}</span></div>
  </li>
}

function ReportComparison({ experiment }: { experiment: StrategyExperiment }) {
  return <SectionCard title="銘柄別の比較（配当抜き・費用後）" hint="条件名に配当があっても比較収益率には含めません。売買費用控除後・税引前です。株価・期末試算は固定評価の1株価格（現地通貨）で、現在値・注文価格ではありません。期末試算・収益率は表示用に丸め、条件適否は丸め前の値で判定します。試案買値上限は設定条件をすべて満たす参考価格（円／セント単位で切捨て、呼値や注文価格ではありません）。比較に使った評価を開きます。公開終了時は、同じ銘柄コードの公開レポートだけを一覧に示します。" padded>
    <div className="divide-y">
      {STRATEGY_GROUPS.filter(group => experiment.counts[group.id] > 0).map(group => (
        <details key={group.id} className="type-body">
          <CardDisclosureSummary>{group.label} · {experiment.counts[group.id]}件</CardDisclosureSummary>
          <ul className="divide-y border-t">{experiment.rows.filter(item => item.cohort === group.id).map(item => <ReportRow key={item.assessment_id} item={item} market={experiment.source.market} />)}</ul>
        </details>
      ))}
    </div>
  </SectionCard>
}

export function StrategyLab({ view }: { view: StrategyView }) {
  const experiment = view.experiment
  const discovery = view.discovery_comparison
  const observation = view.price_observation
  const yenCash = view.yen_cash_comparison
  if (experiment === null && discovery === null && observation === null && !yenCash) return <p role="status" className="type-body">改善案はまだ公開されていません。</p>
  return <>
    <p className="type-body text-muted-foreground report-prose">利益につながる候補を見逃さず、下振れに耐える買値を探すための検証。</p>
    {discovery && view.reviews.discovery && <StrategyDiscoveryCard comparison={discovery} review={view.reviews.discovery} />}
    {observation && view.reviews.price_observation && <StrategyPriceObservationCard observation={observation} review={view.reviews.price_observation}
      cashComparison={view.historical_price_cash_comparison} cashReview={view.reviews.price_cash} />}
    {experiment && view.reviews.policy && <>
      <ComparisonSummary view={view} experiment={experiment} review={view.reviews.policy} />
      <ReportComparison experiment={experiment} />
    </>}
    {yenCash && view.reviews.yen_cash && <StrategyYenCashCard comparison={yenCash} review={view.reviews.yen_cash} />}
  </>
}

export function StrategyPage() {
  const setDisplayed = useOutletContext<SetDisplayedDates>()
  const location = useLocation()
  const params = new URLSearchParams(location.search)
  const lab = params.get('view') === 'lab'
  const country = etfCountry(params.get('area'))
  const worldReturn = readWorldReturn(location.state)
  const [state, setState] = useState<ReadState>({ status: 'loading' })
  const [retry, setRetry] = useState(0)
  useEffect(() => {
    const { read, cancel } = pageReads()
    setDisplayed({ source: 'strategy', dates: { strategy: undefined } })
    read<unknown>('/api/strategy', body => {
      const view = parseStrategyView(body)
      setDisplayed({ source: 'strategy', dates: strategyDates(view) })
      setState({ status: 'loaded', view })
    }, reason => {
      setDisplayed({ source: 'strategy', dates: { strategy: failedDate(reason) } })
      setState({ status: strategyReadFailure(reason) })
    })
    return () => { cancel(); setDisplayed() }
  }, [retry, setDisplayed])

  return <PageShell title="戦略" width="reading">
    <StrategyNavigation lab={lab} country={country} worldReturn={worldReturn} />
    {state.status === 'loading' && <LoadingIndicator fromRouteStart={retry === 0} label="戦略を読み込んでいます" />}
    {state.status === 'unpublished' && <p className="type-body" role="status">戦略はまだ公開されていません。</p>}
    {state.status === 'unauthorized' && <p className="type-body" role="alert">認証が必要です。</p>}
    {state.status === 'error' && <div className="space-y-3">
      <p className="type-body" role="alert">戦略を読み込めませんでした。</p>
      <Button onClick={() => { setState({ status: 'loading' }); setRetry(value => value + 1) }} type="button" variant="outline">再読み込み</Button>
    </div>}
    {state.status === 'loaded' && (lab ? <StrategyLab view={state.view} /> : <StrategyMap view={state.view} country={country} worldReturn={worldReturn} />)}
  </PageShell>
}
