import { useEffect, useState } from 'react'
import { Link, useLocation } from 'react-router'
import { Activity, ExternalLink, FileText, Globe, LayoutDashboard, Workflow } from 'lucide-react'

import { BrandMark } from './BrandMark'
import { LoadingIndicator } from './LoadingIndicator'
import { Button } from './ui/button'
import { Popover, PopoverContent, PopoverTrigger } from './ui/popover'
import { readSystemDateSource, type DisplayedDates, type SystemDate, type SystemDateFeed, type SystemDates } from '../api/system-dates'
import { formatJstDateTime } from '../lib/format'
import { ACTIONS_URL, ETF_PATH, NAV_TABS } from '../lib/nav'

const DATE_STATUS = {
  missing: '記録なし', unpublished: '未公開', error: '取得できません',
  partial: '一部未評価', unvalued: '未評価',
}

function DateRow({ label, value }: { label: string, value?: SystemDate }) {
  return (
    <div className="flex flex-wrap items-baseline justify-between gap-x-3">
      <dt className="text-muted-foreground">{label}</dt>
      <dd className="ml-auto tabular-nums whitespace-nowrap">
        {value === undefined ? <span aria-hidden="true">—</span> : typeof value === 'string' ? DATE_STATUS[value] : (
          <time dateTime={value.dateTime}>{formatJstDateTime(value.dateTime)}{value.dateTime.length > 10 && ' JST'}</time>
        )}
      </dd>
    </div>
  )
}

export function SystemInfo({ dates }: { dates: SystemDates }) {
  const worldVisible = Object.hasOwn(dates, 'world')
  const strategyVisible = Object.hasOwn(dates, 'strategy')
  const etfVisible = Object.hasOwn(dates, 'etf')
  const pending = [dates.generated, dates.ledger, dates.valuation, dates.JP, dates.US,
    ...(worldVisible ? [dates.world] : []), ...(strategyVisible ? [dates.strategy] : []), ...(etfVisible ? [dates.etf] : [])].some(date => date === undefined)
  return (
    <>
      <div className="flex items-center justify-between">
        <h2 className="type-heading">システム情報</h2>
        {pending && <LoadingIndicator compact label="システム情報を読み込んでいます" />}
      </div>
      <dl aria-live="polite" className="mt-2 grid gap-2 type-meta">
        <DateRow label="資産データ生成" value={dates.generated} />
        <DateRow label="台帳最終記録" value={dates.ledger} />
        <DateRow label={dates.mixedPrices ? '保有株の価格基準（銘柄別・最古）' : '保有株の価格基準'} value={dates.valuation} />
        <DateRow label="一覧公開 · 日本株" value={dates.JP} />
        <DateRow label="一覧公開 · 米国株" value={dates.US} />
        {worldVisible && <DateRow label="世界公開" value={dates.world} />}
        {strategyVisible && <DateRow label="戦略公開" value={dates.strategy} />}
        {etfVisible && <DateRow label="ETF調査公開" value={dates.etf} />}
      </dl>
      <div className="mt-3 border-t pt-2">
        <Button asChild variant="ghost">
          <a href={ACTIONS_URL} rel="noreferrer noopener" target="_blank">
            <ExternalLink aria-hidden="true" />GitHub Actions
          </a>
        </Button>
      </div>
    </>
  )
}

type SystemInfoProps = { displayed?: DisplayedDates }

function useSystemDateSource(source: SystemDateFeed, pageOwnsSource: boolean) {
  const [dates, setDates] = useState<SystemDates>()
  // Discard any earlier menu value as soon as the page takes over this source.
  if (pageOwnsSource && dates !== undefined) setDates(undefined)
  useEffect(() => {
    if (!pageOwnsSource) return readSystemDateSource(source, setDates)
  }, [source, pageOwnsSource])
  return pageOwnsSource ? undefined : dates
}

function SystemInfoContent({ displayed }: SystemInfoProps) {
  const active = displayed?.source
  // When a lazy page mounts, cancel only the feed it takes over.
  const dashboard = useSystemDateSource('dashboard', active === 'dashboard')
  const japan = useSystemDateSource('JP', active === 'JP')
  const america = useSystemDateSource('US', active === 'US')
  return <SystemInfo dates={{ ...dashboard, ...japan, ...america, ...displayed?.dates }} />
}

function SystemInfoMenu({ displayed }: SystemInfoProps) {
  return (
    <Popover>
      <PopoverTrigger asChild>
        <Button aria-label="システム情報" className="-mr-2 ml-auto size-11 md:mr-0 md:size-7" size="icon-sm" variant="ghost">
          <Activity aria-hidden="true" />
        </Button>
      </PopoverTrigger>
      <PopoverContent
        align="end"
        aria-label="システム情報"
        className="w-[23rem] max-w-[calc(100vw-1.5rem)]"
        collisionPadding={12}
      >
        <SystemInfoContent displayed={displayed} />
      </PopoverContent>
    </Popover>
  )
}

export function AppShell({ displayed }: SystemInfoProps) {
  const { pathname } = useLocation()
  const portfolioHref = NAV_TABS.portfolio.activeHref(pathname)
  const opportunityHref = NAV_TABS.opportunities.activeHref(pathname)
  // Do not carry a page-owned world or strategy clock into another tab before cleanup.
  const pageOwned = displayed?.source === 'world' || displayed?.source === 'strategy' ? displayed.source : null
  const menuDisplayed = (pageOwned && !NAV_TABS[pageOwned].activeHref(pathname))
    || (displayed?.source === 'etf' && opportunityHref !== ETF_PATH) ? undefined : displayed
  const [lastMarketHref, setLastMarketHref] = useState<string>(NAV_TABS.opportunities.to)
  // Remember only the market while this shell is mounted, not the report or its fragment.
  if (opportunityHref && pathname.replace(/\/+$/, '') === opportunityHref && opportunityHref !== lastMarketHref) {
    setLastMarketHref(opportunityHref)
  }

  return (
    <header className="border-b bg-surface md:sticky md:top-0 md:z-40 md:bg-surface/95 md:backdrop-blur md:supports-[backdrop-filter]:bg-surface/88">
      <div className="mx-auto flex h-14 max-w-[1600px] items-center gap-2 px-4 sm:gap-6 sm:px-6 lg:px-8">
        <Link aria-label="Baibai Loop ホーム" className="flex shrink-0 items-center gap-2.5 rounded-md type-heading tracking-tight focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring" to={NAV_TABS.portfolio.to}>
          <BrandMark />
          <span className="hidden sm:inline">Baibai Loop</span>
        </Link>
        <nav className="primary-nav grid min-w-0 grid-cols-4 gap-1 md:w-96 md:flex-none" aria-label="メインナビゲーション">
          {Object.values(NAV_TABS).map((item) => {
            const isOpportunity = item === NAV_TABS.opportunities
            const activeHref = item.activeHref(pathname)
            const inactiveHref = isOpportunity && (portfolioHref || NAV_TABS.world.activeHref(pathname) || NAV_TABS.strategy.activeHref(pathname)) ? lastMarketHref : item.to
            const Icon = item === NAV_TABS.portfolio ? LayoutDashboard : isOpportunity ? FileText : item === NAV_TABS.world ? Globe : Workflow
            return (
              <Link
                aria-current={activeHref ? 'page' : undefined}
                className="route-choice flex min-h-12 min-w-0 items-center justify-center gap-1.5 whitespace-nowrap px-1 type-body font-medium focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring sm:px-4 md:min-h-10"
                key={item.to}
                to={activeHref ?? inactiveHref}
                state={isOpportunity && activeHref ? { marketListTop: true } : item === NAV_TABS.strategy || item === NAV_TABS.world ? { pageTop: true } : undefined}
              >
                <Icon aria-hidden="true" className="size-4 shrink-0" />
                {item.label}
              </Link>
            )
          })}
        </nav>
        <SystemInfoMenu key={pathname} displayed={menuDisplayed} />
      </div>
    </header>
  )
}
