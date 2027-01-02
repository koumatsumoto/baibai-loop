import { ChevronRight } from 'lucide-react'
import { useEffect, useRef, useState } from 'react'
import { Link, useLocation, useNavigationType, useOutletContext, useSearchParams } from 'react-router'

import { FUND_BROKER, FUND_CONCLUSIONS, fundReadFailure, parseFundView } from '../api/funds'
import { pageReads } from '../api/page-reads'
import { failedDate, fundDates, type SetDisplayedDates } from '../api/system-dates'
import type { FundView } from '../api/types'
import { FundDetail, FundFee } from '../components/FundDetail'
import { LoadingIndicator } from '../components/LoadingIndicator'
import { PageShell } from '../components/PageShell'
import { ResearchNavigation } from '../components/ResearchNavigation'
import { SectionCard } from '../components/SectionCard'
import { Button } from '../components/ui/button'
import { etfCountry, ETF_COUNTRIES, ETF_PATH, etfResearchHref, startsMarketListAtTop, type EtfCountry } from '../lib/nav'
import { cn } from '../lib/utils'

type ReadState =
  | { status: 'loading' | 'unpublished' | 'unauthorized' | 'error' }
  | { status: 'loaded', view: FundView, refreshing?: boolean, refreshFailed?: boolean }

export function FundResearch({ view, country, assessment, selectCountry }: {
  view: FundView, country?: EtfCountry, assessment?: string | null, selectCountry: (country?: EtfCountry) => void,
}) {
  const rows = view.items.filter(item => !country || item.exposure_country === country)
    .sort((left, right) => right.as_of.localeCompare(left.as_of))
  if (assessment != null) {
    const item = rows.find(row => row.assessment_id === assessment)
    return <>
      <Link to={etfResearchHref(country)} state={{ pageTop: true }} className="type-body text-primary-ink underline underline-offset-2 focus-visible:outline-2 focus-visible:outline-ring">ETF一覧へ戻る</Link>
      {item ? <FundDetail item={item} /> : <p role="status" className="type-body">指定のETF評価は現在の対象一覧にありません。</p>}
    </>
  }
  return <>
    <div className="grid max-w-sm grid-cols-3 gap-1" role="group" aria-label="対象国">
      {([undefined, ...Object.keys(ETF_COUNTRIES)] as (EtfCountry | undefined)[]).map(id =>
        <button key={id ?? 'all'} type="button" aria-pressed={country === id}
          className={cn('route-choice min-h-11 px-2 type-body font-medium focus-visible:outline-2 focus-visible:outline-ring', country === id && 'bg-selection text-foreground font-semibold')}
          onClick={() => selectCountry(id)}>{id ? ETF_COUNTRIES[id] : 'すべて'}</button>)}
    </div>
    {rows.length === 0 ? <p className="type-body" role="status">{country ? ETF_COUNTRIES[country] + 'のETF評価は未収録です。' : '公開されたETF評価は0件です。'}</p> :
      <SectionCard title="ETF一覧" description={rows.length + '件'} padded>
        <ul className="grid divide-y">{rows.map(item => {
          const params = new URLSearchParams(country ? { country } : {})
          params.set('assessment', item.assessment_id)
          return <li key={item.assessment_id}>
            <Link to={ETF_PATH + '?' + params.toString()} state={{ pageTop: true }}
              className="route-choice grid min-h-11 min-w-0 grid-cols-[minmax(0,1fr)_auto] items-center gap-2 px-2 py-3 focus-visible:outline-2 focus-visible:outline-ring">
              <span className="grid min-w-0 gap-1">
                <span className="type-heading wrap-anywhere">{item.name}</span>
                <span className="type-meta text-muted-foreground">{item.ticker} · {item.market === 'JP' ? '日本上場' : '米国上場'} · {item.listing_currency} · {ETF_COUNTRIES[item.exposure_country]}</span>
                <span className="type-body wrap-anywhere">{item.benchmark.name}</span>
                <span className="type-meta text-muted-foreground">年率費用 <strong className="type-body text-foreground"><FundFee item={item} /></strong>{item.fee && ' · ' + item.fee.basis}</span>
                <span className="type-meta text-muted-foreground">{FUND_BROKER[item.broker.status]} · {item.broker.checked_on}</span>
                <span className="type-body font-medium">{FUND_CONCLUSIONS[item.conclusion]}</span>
              </span><ChevronRight aria-hidden="true" className="size-4 shrink-0 text-muted-foreground" />
            </Link>
          </li>
        })}</ul>
      </SectionCard>}
  </>
}

export function FundPage() {
  const setDisplayed = useOutletContext<SetDisplayedDates>()
  const location = useLocation()
  const navigation = useNavigationType()
  const [params, setParams] = useSearchParams()
  const rawCountry = params.get('country')
  const country = etfCountry(rawCountry)
  const assessment = params.get('assessment')
  const activeLink = useRef<HTMLAnchorElement>(null)
  const accepted = useRef<FundView | undefined>(undefined)
  const [state, setState] = useState<ReadState>({ status: 'loading' })
  const [request, setRequest] = useState({ lastPrimaryKey: location.key, retry: 0 })
  if (request.lastPrimaryKey !== location.key && startsMarketListAtTop(location, navigation)) {
    setRequest({ lastPrimaryKey: location.key, retry: request.retry + 1 })
  }
  const { retry } = request

  useEffect(() => () => { setDisplayed() }, [setDisplayed])
  useEffect(() => {
    const { read, cancel } = pageReads()
    const previous = accepted.current
    if (previous) setState({ status: 'loaded', view: previous, refreshing: true })
    else {
      setDisplayed({ source: 'etf', dates: { etf: undefined } })
      setState({ status: 'loading' })
    }
    read<unknown>('/api/opportunities/etf', body => {
      const view = parseFundView(body)
      accepted.current = view
      setDisplayed({ source: 'etf', dates: fundDates(view) })
      setState({ status: 'loaded', view })
    }, reason => {
      const status = fundReadFailure(reason)
      if (previous && status === 'error') {
        setState({ status: 'loaded', view: previous, refreshFailed: true })
        return
      }
      accepted.current = undefined
      setDisplayed({ source: 'etf', dates: { etf: failedDate(reason) } })
      setState({ status })
    })
    return cancel
  }, [retry, setDisplayed])

  useEffect(() => {
    if (navigation === 'PUSH' && location.state?.focusMarket === 'etf') activeLink.current?.focus({ preventScroll: true })
  }, [location, navigation])

  function selectCountry(next?: EtfCountry) {
    if (next === country && assessment === null) return
    setParams(next ? { country: next } : {}, { preventScrollReset: true })
  }

  return <PageShell title="ETF調査" width="reading">
    <div className="flex items-center gap-2">
      <ResearchNavigation current="etf" activeLink={activeLink} />
      <span className="inline-grid size-4 shrink-0 place-items-center">
        {state.status === 'loaded' && state.refreshing && <LoadingIndicator compact fromRouteStart={false} label="ETF評価を更新しています" />}
      </span>
    </div>
    {state.status === 'loading' && <LoadingIndicator fromRouteStart={retry === 0} label="ETF評価を読み込んでいます" />}
    {state.status === 'unpublished' && <p className="type-body" role="status">ETF評価はまだ公開されていません。</p>}
    {state.status === 'unauthorized' && <p className="type-body" role="alert">認証が必要です。</p>}
    {state.status === 'error' && <div className="space-y-3">
      <p className="type-body" role="alert">ETF評価を読み込めませんでした。</p>
      <Button type="button" variant="outline" onClick={() => setRequest(value => ({ ...value, retry: value.retry + 1 }))}>再読み込み</Button>
    </div>}
    {state.status === 'loaded' && state.refreshFailed && <p className="type-body text-muted-foreground" role="alert">更新できません。前回の表示です。</p>}
    {state.status === 'loaded' && (rawCountry !== null && country === undefined
      ? <div className="grid gap-2"><p role="status" className="type-body">指定の対象国はETF調査にありません。</p><Link to={ETF_PATH} className="type-body underline underline-offset-2">ETF一覧へ</Link></div>
      : <FundResearch view={state.view} country={country} assessment={assessment} selectCountry={selectCountry} />)}
  </PageShell>
}
