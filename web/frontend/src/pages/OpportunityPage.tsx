import { useEffect, useRef, useState } from 'react'
import { Link, useLocation, useNavigationType, useParams } from 'react-router'

import {
  OPPORTUNITY_CONCLUSIONS, OPPORTUNITY_MARKETS, opportunityMarket, opportunityReadFailure, parseOpportunityView, type OpportunityMarket,
} from '../api/opportunities'
import { pageReads } from '../api/page-reads'
import type { OpportunityItem, OpportunityView } from '../api/types'
import { AssessmentPeriod, OpportunityDetail } from '../components/OpportunityDetail'
import { PageShell } from '../components/PageShell'
import { PageState } from '../components/PageState'
import { SectionCard } from '../components/SectionCard'
import { Button } from '../components/ui/button'
import { formatFraction, formatJstDateTime, formatLocalAmount } from '../lib/format'

type ReadState =
  | { status: 'loading' | 'unpublished' | 'unauthorized' | 'error' }
  | { status: 'loaded', view: OpportunityView }

export function MarketPublicationTime({ publishedAt }: { publishedAt: string }) {
  return <p className="text-sm text-muted-foreground">一覧公開：<time dateTime={publishedAt}>{formatJstDateTime(publishedAt)} JST</time></p>
}

// Compare only the explicitly authored cases. These are not odds or bounds on all outcomes.
function ScenarioOutcomes({ item }: { item: OpportunityItem }) {
  const [first, ...others] = item.scenarios
  if (!first) return null
  let low = first
  let high = first
  for (const sample of others) {
    if (Number(sample.profit_per_share) < Number(low.profit_per_share)) low = sample
    if (Number(sample.profit_per_share) > Number(high.profit_per_share)) high = sample
  }
  if (low === high && item.expected_return != null) return null
  const describe = (scenario: typeof first) => `${scenario.label}：${formatLocalAmount(scenario.profit_per_share, item.currency)}（${formatFraction(scenario.return_fraction)}）`
  return <span className="break-words text-sm">シナリオ別の1株損益（期間累計） {describe(low)}{high !== low && ` ／ ${describe(high)}`}</span>
}

export function OpportunityList({ items, selected }: { items: OpportunityItem[]; selected: string | null }) {
  const byTicker = new Map<string, OpportunityItem[]>()
  for (const item of items) {
    const peers = byTicker.get(item.ticker)
    if (peers) peers.push(item)
    else byTicker.set(item.ticker, [item])
  }
  return (
    <SectionCard title={`評価済み候補 · ${items.length}件${items.length > 1 ? '（銘柄コード順）' : ''}`}>
      <ul className="divide-y">
        {items.map(item => (
          <li key={item.assessment_id}>
            <Link
              aria-current={item.assessment_id === selected ? 'page' : undefined}
              id={`candidate-${item.assessment_id}`}
              className="route-choice grid gap-1 p-4 focus-visible:outline-2 focus-visible:outline-ring"
              to={{ search: new URLSearchParams({ assessment: item.assessment_id }).toString() }}
            >
              <span className="break-words font-medium">{item.ticker} · {shareClassName(item, byTicker.get(item.ticker) ?? [])}</span>
              <span className="text-sm text-muted-foreground">{OPPORTUNITY_CONCLUSIONS[item.conclusion]}</span>
              <span className="text-sm">基準価格 {formatLocalAmount(item.quote_price, item.currency)}（<time dateTime={item.quote_date}>{item.quote_date}</time>）</span>
              <AssessmentPeriod item={item} />
              <span className="line-clamp-2 break-words text-sm">{item.rationale}</span>
              {item.value_discount != null && <span className="text-sm">割安度（価値比） {formatFraction(item.value_discount)}</span>}
              {item.expected_return != null && <span className="text-sm">期待収益率（期間累計） {formatFraction(item.expected_return)}</span>}
              <ScenarioOutcomes item={item} />
              {item.expected_return == null && <span className="line-clamp-2 break-words text-sm text-muted-foreground">見直す条件：{item.revisit_when}</span>}
            </Link>
          </li>
        ))}
      </ul>
    </SectionCard>
  )
}

const SHARE_CLASS_NAMES = new Map([
  ['common', '普通株'], ['ordinary', '普通株'], ['adr', 'ADR'], ['preferred', '優先株'],
])

function shareClassName(item: OpportunityItem, items: OpportunityItem[]) {
  const label = (code: string) => SHARE_CLASS_NAMES.get(code) ?? code
  const name = label(item.share_class)
  const ambiguous = name !== item.share_class && items.some(other =>
    other.ticker === item.ticker && other.share_class !== item.share_class && label(other.share_class) === name)
  return ambiguous ? `${name}（${item.share_class}）` : name
}

function OpportunityMarketPage({ market }: { market: OpportunityMarket }) {
  const location = useLocation()
  const navigation = useNavigationType()
  const selected = new URLSearchParams(location.search).get('assessment')
  const previousSelection = useRef(selected)
  const detailPanel = useRef<HTMLElement>(null)
  const [state, setState] = useState<ReadState>({ status: 'loading' })
  const [retry, setRetry] = useState(0)
  const current = OPPORTUNITY_MARKETS[market]
  const view = state.status === 'loaded' ? state.view : undefined

  useEffect(() => {
    const { read, cancel } = pageReads()
    read<unknown>(current.path, body => {
      setState({ status: 'loaded', view: parseOpportunityView(body, market) })
    }, reason => {
      setState({ status: opportunityReadFailure(reason) })
    })
    return cancel
  }, [market, current.path, retry])

  const detail = selected === null ? undefined : view?.items.find(item => item.assessment_id === selected)
  const shareClass = detail && view ? shareClassName(detail, view.items) : undefined
  useEffect(() => {
    const previous = previousSelection.current
    previousSelection.current = selected
    // Reselecting a candidate can leave the URL unchanged even when its report is off screen.
    if (previous === selected && (location.hash || navigation === 'POP')) return
    if (selected !== null) {
      const panel = detailPanel.current
      if (!panel) return
      // A long list can put the adjacent report above the sticky header.
      if (window.matchMedia('(min-width: 48rem)').matches
        && panel.getBoundingClientRect().top >= parseFloat(getComputedStyle(panel).scrollMarginTop)) return
      panel.focus({ preventScroll: true })
      panel.scrollIntoView({ block: 'start' })
    } else if (previous !== null) {
      document.getElementById(`candidate-${previous}`)?.focus()
    }
  }, [location, navigation, selected])

  return (
    <PageShell
      title={`割安評価 · ${current.label}`}
      meta={view && <MarketPublicationTime publishedAt={view.published_at} />}
      width="reading"
    >
      <nav aria-label="割安評価の市場" className="grid w-full max-w-64 grid-cols-2 gap-1">
        {Object.entries(OPPORTUNITY_MARKETS).map(([id, tab]) => (
          <Link
            aria-current={id === market ? 'page' : undefined}
            className="route-choice flex min-h-11 items-center justify-center px-2 text-sm font-medium focus-visible:outline-2 focus-visible:outline-ring"
            key={id}
            to={`/opportunities/${id}`}
          >
            {tab.label}
          </Link>
        ))}
      </nav>
      {state.status === 'loading' && <p role="status">評価を読み込んでいます。</p>}
      {state.status === 'unpublished' && <p role="status">この市場の評価は未公開です。</p>}
      {state.status === 'unauthorized' && <p role="alert">認証が必要です。</p>}
      {state.status === 'error' && (
        <div className="space-y-3">
          <p role="alert">評価を読み込めませんでした。</p>
          <Button onClick={() => {
            setState({ status: 'loading' })
            setRetry(value => value + 1)
          }} type="button" variant="outline">再読み込み</Button>
        </div>
      )}
      {view && selected !== null && detail === undefined && (
        <p className="text-sm text-muted-foreground" role="status">この評価は現在公開されていません。</p>
      )}
      {view?.status === 'empty' && <p role="status">公開された評価は0件です。</p>}
      {view?.status === 'ready' && (
        <div className={detail ? 'grid items-start gap-5 md:grid-cols-[minmax(15rem,1fr)_minmax(0,2fr)]' : 'max-w-2xl'}>
          <div className={detail ? 'hidden min-w-0 md:block' : 'min-w-0'}>
            <OpportunityList items={view.items} selected={selected} />
          </div>
          {detail && (
            <section aria-label={`${current.label}、${detail.ticker}、${shareClass}の評価詳細`} className="grid min-w-0 scroll-mt-16 gap-2" ref={detailPanel} tabIndex={-1}>
              <Link className="route-choice w-fit px-2 py-1 text-sm underline focus-visible:outline-2 focus-visible:outline-ring md:hidden" to={{ search: '' }}>候補一覧に戻る</Link>
              <OpportunityDetail item={detail} shareClass={shareClass} />
            </section>
          )}
        </div>
      )}
    </PageShell>
  )
}

export function OpportunityPage() {
  const market = opportunityMarket(useParams().market)
  return market === undefined
    ? <PageState message="指定した市場が見つかりません。" />
    : <OpportunityMarketPage key={market} market={market} />
}
