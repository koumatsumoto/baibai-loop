import { CircleCheck, CircleQuestionMark, CircleX, Search } from 'lucide-react'
import { useEffect, useMemo, useRef, useState, useSyncExternalStore, type ReactNode, type Ref } from 'react'
import { Link, useLinkClickHandler, useLocation, useNavigationType, useOutletContext, useParams, useSearchParams } from 'react-router'

import {
  OPPORTUNITY_CONCLUSIONS, OPPORTUNITY_DISCOUNT_EXPLANATION, OPPORTUNITY_MARKETS, OPPORTUNITY_QUOTE_BASIS, OPPORTUNITY_RETURN_BASIS, PROBABILITY_KINDS,
  opportunityComparison, opportunityMarket, opportunityReadFailure, parseOpportunityView, type OpportunityMarket,
} from '../api/opportunities'
import { pageReads } from '../api/page-reads'
import { failedDate, marketDates, type SetDisplayedDates } from '../api/system-dates'
import type { OpportunityItem, OpportunityScenario, OpportunityView } from '../api/types'
import { LoadingIndicator } from '../components/LoadingIndicator'
import { NumericText } from '../components/NumericText'
import { OpportunityDetail } from '../components/OpportunityDetail'
import { PageShell } from '../components/PageShell'
import { PageState } from '../components/PageState'
import { SectionCard } from '../components/SectionCard'
import { SectorIcon } from '../components/SectorIcon'
import { TradingViewButton } from '../components/TradingViewButton'
import { Button } from '../components/ui/button'
import { Input } from '../components/ui/input'
import { compareDecimalAmounts, formatComparisonFraction, formatLocalAmount, formatProbability } from '../lib/format'
import { REPORT_WIDE_VIEW, reportFocusTarget, startsMarketListAtTop } from '../lib/nav'
import { tradingViewStockLink } from '../lib/trading-view'
import { cn } from '../lib/utils'

type ReadState =
  | { status: 'loading' | 'unpublished' | 'unauthorized' | 'error' }
  | { status: 'loaded', view: OpportunityView, refreshing?: boolean, refreshFailed?: boolean }

const CONCLUSION_MARKS = {
  supported: { Icon: CircleCheck, color: 'text-positive', label: '割安を支持' },
  not_supported: { Icon: CircleX, color: 'text-destructive', label: '不支持' },
  undetermined: { Icon: CircleQuestionMark, color: 'text-muted-foreground', label: '判断保留' },
}

function scenarioRange(item: OpportunityItem) {
  const [first, ...others] = item.scenarios
  if (!first) return null
  let low = first
  let high = first
  for (const sample of others) {
    // Every scenario here has the same positive quote; exact terminal prices give the price-only order.
    if (compareDecimalAmounts(sample.terminal_value, low.terminal_value) < 0) low = sample
    if (compareDecimalAmounts(sample.terminal_value, high.terminal_value) > 0) high = sample
  }
  // A weighted value with no distributions already expresses the same single price outcome.
  if (low === high && item.expected_return != null && item.scenarios.every(s => Number(s.distributions) === 0)) return null
  return { low, high, count: item.scenarios.length }
}

function ScenarioOutcomes({ range, scale }: {
  range: { low: OpportunityScenario; high: OpportunityScenario; count: number }
  scale: number
}) {
  const { low, high, count } = range
  const lowRate = formatComparisonFraction(low.price_return_fraction)
  if (low === high && count > 1) return <span>全{count}条件で同じ価格収益率（配当抜き） <NumericText text={lowRate} /></span>
  const highRate = high === low ? lowRate : formatComparisonFraction(high.price_return_fraction)
  const accessibleLabel = low === high ? '価格収益率（配当抜き・期間累計）' : '条件別価格収益率（配当抜き・累計の最小・最大）'
  const describe = (scenario: OpportunityScenario, rate: string) => `${scenario.label}：${rate}`
  const x = (scenario: OpportunityScenario) => 50 + 50 * (Number(scenario.price_return_fraction) / scale)
  return (
    <span>
      <span className="sr-only">{accessibleLabel} {describe(low, lowRate)}{high !== low && ` ／ ${describe(high, highRate)}`}</span>
      {low === high ? (
        <span aria-hidden="true">価格収益率（配当抜き） {low.label}：<NumericText text={lowRate} /></span>
      ) : (
        <span aria-hidden="true" className="grid grid-cols-[4rem_minmax(0,1fr)_4rem] items-center gap-x-1">
          <NumericText text={lowRate} />
          <svg className="h-3 w-full" focusable="false" preserveAspectRatio="none" viewBox="0 0 100 12">
            <path className="stroke-border" d="M0 6h100" strokeWidth="2" />
            <line className="stroke-primary-ink" x1={x(low)} x2={x(high)} y1="6" y2="6" strokeWidth="5" />
            <path className="stroke-foreground" d="M50 0v12" vectorEffect="non-scaling-stroke" />
          </svg>
          <NumericText className="text-right" text={highRate} />
        </span>
      )}
    </span>
  )
}

// A holding link names an exact security. Never silently turn a missing code
// into a company-name or partial-code match. Typed text is a separate search.
function reportListSearch(params: URLSearchParams): string {
  const result = new URLSearchParams()
  const ticker = params.get('ticker')
  const query = params.get('q')
  if (ticker !== null) result.set('ticker', ticker)
  else if (query?.trim()) result.set('q', query)
  if (params.get('conclusion') === 'supported') result.set('conclusion', 'supported')
  return result.toString()
}

function normalizedSearch(value: string): string {
  return value.normalize('NFKC').trim().toLowerCase()
}

function candidateList(items: OpportunityItem[], search: string) {
  const filter = new URLSearchParams(search)
  const ticker = filter.get('ticker')
  const query = normalizedSearch(filter.get('q') ?? '')
  const supportedOnly = filter.get('conclusion') === 'supported'
  const byTicker = new Map<string, OpportunityItem[]>()
  // 一覧の中央はすべて0%。下振れの大きさを比べられるよう、銘柄ごとに目盛りを変えない。
  let scale = 0
  // 評価日が同じレポートは配信順を保つ。
  const rows = [...items].sort((a, b) => b.as_of.localeCompare(a.as_of))
    .map(item => ({ item, range: scenarioRange(item) }))
  for (const { item, range } of rows) {
    const peers = byTicker.get(item.ticker)
    if (peers) peers.push(item)
    else byTicker.set(item.ticker, [item])
    if (range && range.low !== range.high) {
      scale = Math.max(scale, Math.abs(Number(range.low.price_return_fraction)), Math.abs(Number(range.high.price_return_fraction)))
    }
  }
  const matches = rows.filter(({ item }) => ticker !== null
    ? normalizedSearch(item.ticker) === normalizedSearch(ticker)
    : normalizedSearch(item.ticker).includes(query) || normalizedSearch(item.company_name ?? '').includes(query)
      || normalizedSearch(item.sector ?? '').includes(query)
  )
  const choices = matches.filter(({ item }) => !supportedOnly || item.conclusion === 'supported').map(({ item, range }) => {
    const chart = tradingViewStockLink(item)
    const { Icon, color, label } = CONCLUSION_MARKS[item.conclusion]
    const kind = item.probability_kind && PROBABILITY_KINDS[item.probability_kind]
    const comparisonReady = item.comparison_quote_price != null
    // 普通株主に残る価値がゼロなら、割安度は定義できないが価値は未算出ではない。
    const valueOnly = comparisonReady && item.value_discount == null ? item.current_value_per_share : null
    const metric = valueOnly != null ? formatLocalAmount(valueOnly, item.currency)
      : comparisonReady && item.value_discount != null ? formatComparisonFraction(item.value_discount) : null
    const code = `${item.ticker} · ${shareClassName(item, byTicker.get(item.ticker) ?? [])}`
    const reportSearch = new URLSearchParams(search)
    reportSearch.set('assessment', item.assessment_id)
    return {
      id: item.assessment_id,
      sectorIcon: <SectorIcon ticker={item.ticker} sector={item.sector} />,
      chartButton: <TradingViewButton ticker={item.ticker} link={chart} className="absolute right-1 bottom-2" />,
      search: reportSearch.toString(),
      content: (
        <>
          <span className="grid min-h-11 grid-cols-[minmax(0,1fr)_auto] items-center gap-2 pl-10">
            <span>
              <span className="block type-heading text-foreground">{item.company_name || code}</span>
              {item.company_name && <span>{code}</span>}
            </span>
            <span className="text-right">
              <span className="flex items-center justify-end gap-1">
                <Icon aria-hidden="true" className={`size-4 ${color}`} />
                <span aria-hidden="true">{item.conclusion === 'supported' ? '支持' : label}</span>
                <span className="sr-only">{OPPORTUNITY_CONCLUSIONS[item.conclusion]}</span>
                {valueOnly != null ? '推定1株価値' : opportunityComparison(item).discountLabel}
              </span>
              {metric == null
                ? <span className="block type-meta font-normal text-muted-foreground">{comparisonReady ? '未算出' : '比較未確認'}</span>
                : <NumericText className="block type-heading text-foreground" text={metric} />}
            </span>
          </span>
          {item.expected_return != null && (
            <span className="flex flex-wrap gap-x-3">
              <span>期待収益率（期間累計{item.scenarios.some(scenario => Number(scenario.distributions) > 0) && '・分配込み'}） <NumericText text={formatComparisonFraction(item.expected_return)} /></span>
              {kind && <span>{item.probability_of_gain == null
                ? `確率：${kind}`
                : <>利益確率 <NumericText text={formatProbability(item.probability_of_gain)} />（{kind}）</>}</span>}
            </span>
          )}
          {range && <ScenarioOutcomes range={range} scale={scale} />}
          <span className={cn('grid min-h-10 content-center gap-1', chart && 'pr-10')}>
            <span>基準価格 <NumericText text={formatLocalAmount(item.quote_price, item.currency)} /></span>
            <span className="flex flex-wrap gap-x-1">
              <span>評価日 <time dateTime={item.as_of}>{item.as_of}</time></span>
            </span>
          </span>
        </>
      ),
    }
  })
  return { choices, scale, matchingCount: matches.length }
}

function OpportunityChoiceLink({ id, search, current, children }: {
  id: string; search: string; current: boolean; children: ReactNode
}) {
  const to = { search }
  const keyboardClick = useLinkClickHandler(to, { state: { focusAssessment: id } })
  return (
    <Link
      aria-current={current ? 'page' : undefined}
      id={`candidate-${id}`}
      className="route-choice grid min-w-0 gap-1.5 p-3 type-meta wrap-anywhere focus-visible:outline-2 focus-visible:outline-ring"
      onClick={event => {
        if (!event.defaultPrevented && event.detail === 0) keyboardClick(event)
      }}
      to={to}
    >
      {children}
    </Link>
  )
}

export function OpportunityList({ items, selected }: { items: OpportunityItem[]; selected: string | null }) {
  const [params, setParams] = useSearchParams()
  const location = useLocation()
  const navigation = useNavigationType()
  const search = reportListSearch(params)
  const ticker = params.get('ticker')
  const restored = {
    routeKey: location.key,
    value: ticker ?? params.get('q') ?? '',
    exactTicker: ticker !== null,
    supportedOnly: params.get('conclusion') === 'supported',
  }
  // BrowserRouter applies URL updates in a transition. Keep both edits urgent
  // so toggling the filter while typing cannot discard either edit.
  const [input, setInput] = useState(restored)
  if (input.routeKey !== location.key) {
    setInput(navigation === 'REPLACE' && location.state?.opportunitySearchEdit === true
      ? { ...input, routeKey: location.key } : restored)
  }
  function editList(value: string, exactTicker: boolean, supportedOnly: boolean) {
    setInput({ routeKey: location.key, value, exactTicker, supportedOnly })
    const next = new URLSearchParams(params)
    next.delete('ticker')
    next.delete('q')
    next.delete('conclusion')
    if (exactTicker) next.set('ticker', value)
    else if (value.trim()) next.set('q', value)
    if (supportedOnly) next.set('conclusion', 'supported')
    setParams(next, { replace: true, state: { opportunitySearchEdit: true } })
  }
  const { choices, scale, matchingCount } = useMemo(() => candidateList(items, search), [items, search])
  const shown = choices.length === items.length ? `${items.length}件` : `${choices.length}/${items.length}件`
  const showsDiscount = items.some(item => item.comparison_quote_price != null && item.value_discount != null)
  const showsPriceReturns = items.some(item => item.scenarios.length > 0)
  const showsExpectedReturns = items.some(item => item.expected_return != null)
  const includesDistributions = items.some(item => item.scenarios.some(scenario => Number(scenario.distributions) > 0))
  const showsGain = items.some(item => item.expected_return != null && item.probability_kind != null && item.probability_of_gain != null)
  return (
    <SectionCard
      title={`公開レポート · ${shown}`}
      description={choices.length > 0 && scale > 0 ? '条件別累計価格収益率（配当抜き）' : undefined}
      hint={items.length > 0 ? (
        <div className="grid gap-2">
          <div className="flex flex-wrap gap-x-3 gap-y-1">
            {Object.values(CONCLUSION_MARKS).map(({ Icon, label, color }) => (
              <span className="inline-flex items-center gap-1" key={label}><Icon aria-hidden="true" className={`size-4 ${color}`} />{label}</span>
            ))}
          </div>
          {scale > 0 && <p>棒は条件別累計価格収益率（配当抜き）の最小・最大で、実際の上下限ではありません。目盛りは共通（中央0.0%）。試算期間は銘柄によって異なります。詳細で確認できます。</p>}
          {showsPriceReturns && <p>価格収益率：配当抜き、{OPPORTUNITY_RETURN_BASIS}。{includesDistributions && '分配を含む試算は詳細で確認できます。'}</p>}
          {showsExpectedReturns && <p>期待収益率{showsGain && '・利益確率'}：{OPPORTUNITY_RETURN_BASIS}。元の分配条件を含む試算です。</p>}
          <p>{OPPORTUNITY_QUOTE_BASIS}</p>
          {showsDiscount && <p>{OPPORTUNITY_DISCOUNT_EXPLANATION}</p>}
        </div>
      ) : undefined}
      hintLabel="レポート一覧"
    >
      <div className="flex items-center gap-2 border-b px-3 py-2 sm:px-5">
        <div className="relative min-w-0 flex-1">
          <Search aria-hidden="true" className="pointer-events-none absolute top-1/2 left-3 size-4 -translate-y-1/2 text-muted-foreground" />
          <Input
            aria-label="銘柄コード・企業名・業種で検索"
            className="h-11 pl-9 type-body"
            placeholder="銘柄コード・企業名・業種"
            type="search"
            value={input.value}
            onChange={event => editList(event.currentTarget.value, false, input.supportedOnly)}
          />
        </div>
        <Button
          aria-pressed={input.supportedOnly}
          className="h-11 type-body"
          onClick={() => editList(input.value, input.exactTicker, !input.supportedOnly)}
          type="button"
          variant={input.supportedOnly ? 'default' : 'outline'}
        >
          <CircleCheck aria-hidden="true" />支持のみ
        </Button>
      </div>
      {choices.length === 0 && <p className="px-5 py-6 text-center type-body text-muted-foreground" role="status">{matchingCount > 0 ? `支持は0件。「支持のみ」を外すと${matchingCount}件表示されます。` : '該当する公開レポートはありません。'}</p>}
      <ul className="divide-y [&>li]:relative">
        {choices.map(({ id, search, sectorIcon, chartButton, content }) => (
          <li key={id}>
            <div className="absolute top-3 left-1">{sectorIcon}</div>
            <OpportunityChoiceLink id={id} search={search} current={id === selected}>{content}</OpportunityChoiceLink>
            {chartButton}
          </li>
        ))}
      </ul>
    </SectionCard>
  )
}

function subscribeReportWidth(onChange: () => void) {
  const media = window.matchMedia(REPORT_WIDE_VIEW)
  media.addEventListener('change', onChange)
  return () => media.removeEventListener('change', onChange)
}

const readReportWidth = () => window.matchMedia(REPORT_WIDE_VIEW).matches
const observeNoWidth = () => () => {}
const showReportList = () => true

function OpportunityListPane({ items, selected, withDetail }: {
  items: OpportunityItem[]; selected: string | null; withDetail: boolean
}) {
  // A direct narrow detail does not need the list, but keep it once the reader has opened it.
  const [mount, setMount] = useState<'kept-report-list' | 'deferred-report-list'>(withDetail ? 'deferred-report-list' : 'kept-report-list')
  const kept = mount === 'kept-report-list'
  const wide = useSyncExternalStore(kept ? observeNoWidth : subscribeReportWidth, kept ? showReportList : readReportWidth, showReportList)
  if (withDetail && !wide) return null
  if (!kept) setMount('kept-report-list')
  return (
    <div className={withDetail ? 'hidden min-w-0 md:block' : 'min-w-0'}>
      <OpportunityList items={items} selected={selected} />
    </div>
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

function MarketLink({ market, current, activeLink }: {
  market: OpportunityMarket; current: boolean; activeLink: Ref<HTMLAnchorElement>
}) {
  const to = `/opportunities/${market}`
  const keyboardClick = useLinkClickHandler(to, { state: { focusMarket: market } })
  return (
    <Link
      aria-current={current ? 'page' : undefined}
      className="route-choice flex min-h-11 items-center justify-center px-2 type-body font-medium focus-visible:outline-2 focus-visible:outline-ring"
      onClick={current ? undefined : event => {
        if (!event.defaultPrevented && event.detail === 0) keyboardClick(event)
      }}
      ref={current ? activeLink : undefined}
      to={to}
    >
      {OPPORTUNITY_MARKETS[market].label}
    </Link>
  )
}

function OpportunityMarketPage({ market }: { market: OpportunityMarket }) {
  const setDisplayed = useOutletContext<SetDisplayedDates>()
  const location = useLocation()
  const navigation = useNavigationType()
  const selected = new URLSearchParams(location.search).get('assessment')
  const previousSelection = useRef(selected)
  const detailPanel = useRef<HTMLElement>(null)
  const activeMarketLink = useRef<HTMLAnchorElement>(null)
  const accepted = useRef<OpportunityView | undefined>(undefined)
  const [state, setState] = useState<ReadState>({ status: 'loading' })
  const [request, setRequest] = useState({ lastPrimaryKey: location.key, retry: 0 })
  // Treat an explicit primary-tab reselect as a refresh, not ordinary report navigation.
  if (request.lastPrimaryKey !== location.key && startsMarketListAtTop(location, navigation)) {
    setRequest({ lastPrimaryKey: location.key, retry: request.retry + 1 })
  }
  const { retry } = request
  const current = OPPORTUNITY_MARKETS[market]
  const view = state.status === 'loaded' ? state.view : undefined

  useEffect(() => () => { setDisplayed() }, [setDisplayed])

  useEffect(() => {
    const { read, cancel } = pageReads()
    const previous = accepted.current
    // Keep the last accepted report list and its clock while an explicit refresh is pending.
    if (previous) setState({ status: 'loaded', view: previous, refreshing: true })
    else {
      setDisplayed({ source: current.market, dates: {} })
      setState(state => state.status === 'loading' ? state : { status: 'loading' })
    }
    read<unknown>(current.path, body => {
      const view = parseOpportunityView(body, market)
      accepted.current = view
      setDisplayed({ source: current.market, dates: marketDates(current.market, view) })
      setState({ status: 'loaded', view })
    }, reason => {
      const status = opportunityReadFailure(reason)
      if (previous && status === 'error') {
        setState({ status: 'loaded', view: previous, refreshFailed: true })
        return
      }
      accepted.current = undefined
      setDisplayed({ source: current.market, dates: { [current.market]: failedDate(reason) } })
      setState({ status })
    })
    return cancel
  }, [market, current, retry, setDisplayed])

  const detail = selected === null ? undefined : view?.items.find(item => item.assessment_id === selected)
  const shareClass = detail && view ? shareClassName(detail, view.items) : undefined
  // Only a fragment needs a second focus pass when the requested report finishes loading.
  const detailHash = detail ? location.hash : ''
  useEffect(() => {
    const previous = previousSelection.current
    previousSelection.current = selected
    if (previous === selected && location.state?.opportunitySearchEdit === true) return
    if (selected !== null) {
      const panel = detailPanel.current
      if (!panel) return
      const target = reportFocusTarget(panel, detailHash, navigation, previous === selected)
      // A visible wide report needs keyboard focus, not a second scroll.
      const keyboardSelection = !detailHash && navigation !== 'POP' && location.state?.focusAssessment === selected
      const focusTarget = target ?? (keyboardSelection && panel.getBoundingClientRect().top < window.innerHeight ? panel : null)
      focusTarget?.focus({ preventScroll: true })
      target?.scrollIntoView({ block: 'start' })
    } else if (previous !== null) {
      if (!startsMarketListAtTop(location, navigation)) document.getElementById(`candidate-${previous}`)?.focus()
    } else if (navigation === 'PUSH' && location.state?.focusMarket === market) {
      // The market route remounts the link that the user just activated.
      activeMarketLink.current?.focus({ preventScroll: true })
    }
  }, [location, navigation, selected, detailHash, market])

  return (
    <PageShell title={`割安評価 · ${current.label}`} width="reading">
      <div className="flex items-center gap-2">
        <nav aria-label="割安評価の市場" className="grid w-full max-w-64 grid-cols-2 gap-1">
          {(Object.keys(OPPORTUNITY_MARKETS) as OpportunityMarket[]).map(id => (
            <MarketLink activeLink={activeMarketLink} current={id === market} key={id} market={id} />
          ))}
        </nav>
        <span className="inline-grid size-4 shrink-0 place-items-center">
          {state.status === 'loaded' && state.refreshing && <LoadingIndicator compact fromRouteStart={false} label="評価を更新しています" />}
        </span>
      </div>
      {state.status === 'loaded' && state.refreshFailed && <p className="type-body text-muted-foreground" role="alert">更新できません。前回の表示です。</p>}
      {state.status === 'loading' && <LoadingIndicator fromRouteStart={retry === 0} label="評価を読み込んでいます" />}
      {state.status === 'unpublished' && <p className="type-body" role="status">この市場の評価は未公開です。</p>}
      {state.status === 'unauthorized' && <p className="type-body" role="alert">認証が必要です。</p>}
      {state.status === 'error' && (
        <div className="space-y-3">
          <p className="type-body" role="alert">評価を読み込めませんでした。</p>
          <Button onClick={() => {
            setRequest(value => ({ ...value, retry: value.retry + 1 }))
          }} type="button" variant="outline">再読み込み</Button>
        </div>
      )}
      {view?.status === 'ready' && selected !== null && detail === undefined && (
        <p className="type-body text-muted-foreground" role="status">この評価は現在公開されていません。</p>
      )}
      {view?.status === 'empty' && (
        <p className="type-body" role="status">
          {selected === null ? '公開された評価は0件です。' : 'この市場の公開レポートは0件のため、指定の評価は表示できません。'}
        </p>
      )}
      {view?.status === 'ready' && (
        <div className={detail ? 'grid items-start gap-5 md:grid-cols-[minmax(15rem,1fr)_minmax(0,2fr)]' : 'max-w-2xl'}>
          <OpportunityListPane items={view.items} selected={selected} withDetail={detail !== undefined} />
          {detail && (
            <section aria-label={`${current.label}、${detail.ticker}、${shareClass}の評価詳細`} className="grid min-w-0 scroll-mt-3 gap-2 md:scroll-mt-16" ref={detailPanel} tabIndex={-1}>
              <Link className="route-choice inline-flex min-h-11 w-fit items-center px-2 py-1 type-body underline focus-visible:outline-2 focus-visible:outline-ring md:hidden" to={{ search: reportListSearch(new URLSearchParams(location.search)) }}>一覧に戻る</Link>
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
