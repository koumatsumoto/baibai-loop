import { ChevronRight, Workflow } from 'lucide-react'
import { useEffect, useState } from 'react'
import { Link, useOutletContext, useSearchParams } from 'react-router'

import { pageReads } from '../api/page-reads'
import { failedDate, worldDates, type SetDisplayedDates } from '../api/system-dates'
import { parseWorldView, worldReadFailure } from '../api/world'
import type { WorldView } from '../api/types'
import { LoadingIndicator } from '../components/LoadingIndicator'
import { PageShell } from '../components/PageShell'
import { Button } from '../components/ui/button'
import { WorldMapCard, WorldCountryDetail, WorldCapitalCard, WorldPolicyCard, WorldMarketObservations } from '../components/WorldEconomyCards'
import { WorldTradeCard } from '../components/WorldTradeCard'
import { WorldFxPanel } from '../components/WorldFxPanel'
import type { GrowthMetric } from '../lib/world-presentation'
import { strategyAreaHref, strategyNavigationState } from '../lib/nav'

type ReadState =
  | { status: 'loading' | 'unpublished' | 'unauthorized' | 'error' }
  | { status: 'loaded', view: WorldView }

export function WorldContent({ view, area, metric, selectArea, selectMetric }: {
  view: WorldView, area: string, metric: GrowthMetric,
  selectArea: (area: string) => void, selectMetric: (metric: GrowthMetric) => void,
}) {
  // The producer owns the fixed common quarter and the eligible economic areas.
  // A missing observation never changes the metric or silently selects another period.
  const selected = view.areas.find(item => item.area_id === area) ?? view.areas.find(item => item.area_id === 'JP') ?? view.areas[0]!
  return <>
    <WorldMapCard view={view} area={selected} metric={metric} selectArea={selectArea} selectMetric={selectMetric} />
    <WorldCountryDetail view={view} area={selected} />
    <WorldMarketObservations areaId={selected.area_id} observation={view.market_observation} />
    <WorldFxPanel view={view} areaId={selected.area_id} />
    <WorldTradeCard trade={view.trade} indices={view.trade_indices} areaId={selected.area_id} />
    <WorldCapitalCard view={view} area={selected} />
    <WorldPolicyCard view={view} area={selected} />
    <Link to={strategyAreaHref(selected.area_id)} state={strategyNavigationState({ area: selected.area_id, metric })} className="route-choice flex min-h-11 items-center justify-between gap-2 px-3 py-2 type-heading focus-visible:outline-2 focus-visible:outline-ring">
      <span className="flex items-center gap-2"><Workflow aria-hidden="true" className="size-4 shrink-0 text-primary-ink" />戦略を見る</span><ChevronRight aria-hidden="true" className="size-4 shrink-0" />
    </Link>
  </>
}

export function WorldPage() {
  const setDisplayed = useOutletContext<SetDisplayedDates>()
  const [params, setParams] = useSearchParams()
  const area = params.get('area') ?? 'JP'
  const metric = params.get('metric') === 'yoy' ? 'real_gdp_yoy' : 'real_gdp_qoq'
  const [state, setState] = useState<ReadState>({ status: 'loading' })
  const [retry, setRetry] = useState(0)

  useEffect(() => {
    const { read, cancel } = pageReads()
    setDisplayed({ source: 'world', dates: { world: undefined } })
    read<unknown>('/api/world', body => {
      const view = parseWorldView(body)
      setDisplayed({ source: 'world', dates: worldDates(view) })
      setState({ status: 'loaded', view })
    }, reason => {
      setDisplayed({ source: 'world', dates: { world: failedDate(reason) } })
      setState({ status: worldReadFailure(reason) })
    })
    return () => { cancel(); setDisplayed() }
  }, [retry, setDisplayed])

  function selectArea(next: string) {
    if (next === area) return
    setParams(previous => {
      const updated = new URLSearchParams(previous)
      if (next === 'JP') updated.delete('area')
      else updated.set('area', next)
      return updated
    }, { preventScrollReset: true })
  }

  function selectMetric(next: GrowthMetric) {
    if (next === metric) return
    setParams(previous => {
      const updated = new URLSearchParams(previous)
      if (next === 'real_gdp_qoq') updated.delete('metric')
      else updated.set('metric', 'yoy')
      return updated
    }, { preventScrollReset: true })
  }

  return <PageShell title="世界経済" width="reading">
    {state.status === 'loading' && <LoadingIndicator fromRouteStart={retry === 0} label="世界経済を読み込んでいます" />}
    {state.status === 'unpublished' && <p className="type-body" role="status">世界経済はまだ公開されていません。</p>}
    {state.status === 'unauthorized' && <p className="type-body" role="alert">認証が必要です。</p>}
    {state.status === 'error' && <div className="space-y-3">
      <p className="type-body" role="alert">世界経済を読み込めませんでした。</p>
      <Button onClick={() => { setState({ status: 'loading' }); setRetry(value => value + 1) }} type="button" variant="outline">再読み込み</Button>
    </div>}
    {state.status === 'loaded' && <WorldContent view={state.view} area={area} metric={metric} selectArea={selectArea} selectMetric={selectMetric} />}
  </PageShell>
}
