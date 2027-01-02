import { readFileSync } from 'node:fs'
import { createElement, isValidElement } from 'react'
import { renderToReadableStream, renderToStaticMarkup } from 'react-dom/server'
import { createMemoryRouter, createPath, matchRoutes, MemoryRouter, Navigate, NavigationType, RouterProvider, type NavigateProps } from 'react-router'
import { describe, expect, it, vi } from 'vitest'

import type { OpportunityItem, OpportunityView } from '../src/api/types'

import { AppShell } from '../src/components/AppShell'
import { ACTIONS_URL, readWorldReturn, reportFocusTarget, shouldStartAtTop, strategyAreaHref, strategyNavigationState, worldReturnHref } from '../src/lib/nav'
import { WORLD_AREA_IDS } from '../src/lib/world-area-ids'
import { WORLD_COUNTRY_PATHS, WORLD_SMALL_AREAS } from '../src/lib/world-geography'
import { applicationRoutes } from '../src/routes'

describe('world return navigation context', () => {
  it('derives the lightweight allowable areas from the existing geometry plus the euro area', () => {
    expect([...WORLD_AREA_IDS].sort()).toEqual([...Object.keys(WORLD_COUNTRY_PATHS), ...Object.keys(WORLD_SMALL_AREAS), 'EA'].sort())
    for (const area of WORLD_AREA_IDS) expect(readWorldReturn(strategyNavigationState({ area, metric: 'real_gdp_yoy' }))).toEqual({ area, metric: 'real_gdp_yoy' })
  })

  it('retains country and comparison metric through map/lab navigation and restored history state', async () => {
    const routes = [{ path: '/world' }, { path: '/strategy' }]
    const router = createMemoryRouter(routes, { initialEntries: ['/world?area=US&metric=yoy'] })
    const initial = { area: 'US', metric: 'real_gdp_yoy' } as const
    try {
      await router.navigate(strategyAreaHref(initial.area), { state: strategyNavigationState(initial) })
      expect(createPath(router.state.location)).toBe('/strategy')
      expect(readWorldReturn(router.state.location.state)).toEqual(initial)
      await router.navigate('/strategy?view=lab', { state: strategyNavigationState(readWorldReturn(router.state.location.state)) })
      expect(readWorldReturn(router.state.location.state)).toEqual(initial)
      await router.navigate('/strategy', { state: strategyNavigationState(readWorldReturn(router.state.location.state)) })
      const restored = JSON.parse(JSON.stringify(router.state.location.state))
      expect(worldReturnHref(readWorldReturn(restored))).toBe('/world?area=US&metric=yoy')
      await router.navigate(worldReturnHref(readWorldReturn(restored)))
      expect(createPath(router.state.location)).toBe('/world?area=US&metric=yoy')
      await router.navigate(-1)
      expect(readWorldReturn(router.state.location.state)).toEqual(initial)
    } finally { router.dispose() }
  })

  it('rejects malformed or unsupported return state and preserves direct ETF defaults', () => {
    for (const invalid of [undefined, null, '/world?area=US', {}, { worldReturn: '/world' },
      { worldReturn: { area: 'ZZ', metric: 'real_gdp_yoy' } }, { worldReturn: { area: 'US&metric=yoy', metric: 'real_gdp_qoq' } },
      { worldReturn: { area: 'DE', metric: 'policy_rate' } }, { worldReturn: { area: 'ID' } }]) {
      expect(readWorldReturn(invalid)).toBeUndefined()
      expect(worldReturnHref(readWorldReturn(invalid))).toBe('/world')
    }
    expect(worldReturnHref(undefined, 'IN')).toBe('/world?area=IN')
    expect(worldReturnHref(undefined, 'ID')).toBe('/world?area=ID')
    expect(strategyNavigationState()).toEqual({ pageTop: true })
    expect(worldReturnHref(readWorldReturn(strategyNavigationState({ area: 'JP', metric: 'real_gdp_qoq' })))).toBe('/world')
    expect(worldReturnHref(readWorldReturn(strategyNavigationState({ area: 'JP', metric: 'real_gdp_yoy' })))).toBe('/world?metric=yoy')
  })
})

describe('shared primary navigation', () => {
  it('pins only the four main links on mobile and reserves their space below the content', () => {
    const html = renderToStaticMarkup(createElement(MemoryRouter, null, createElement(AppShell)))
    const header = html.match(/<header class="([^"]+)"/)?.[1].split(' ') ?? []
    expect(header).toContain('md:sticky')
    expect(header).not.toContain('sticky')
    expect(header).not.toContain('backdrop-blur')
    expect(html).toMatch(/<nav class="primary-nav [\s\S]*?<\/nav>[\s\S]*?aria-label="システム情報"[\s\S]*?<\/header>/)

    const css = readFileSync(new URL('../src/styles.css', import.meta.url), 'utf8')
    expect(css).toMatch(/@media \(width < 48rem\)[\s\S]*?\.primary-nav \{[^}]*fixed inset-x-0 bottom-0/)
    expect(css).toContain('env(safe-area-inset-bottom')
    expect(css).toContain('scroll-padding-bottom: calc(var(--nav-height)')
    expect(css).toContain('padding-bottom: var(--nav-height, 0px)')
  })


  it('keeps the system information target large on narrow layouts without changing the wide size', () => {
    const html = renderToStaticMarkup(createElement(MemoryRouter, null, createElement(AppShell)))
    const button = html.match(/<button\b[^>]*aria-label="システム情報"[^>]*>[\s\S]*?<\/button>/)?.[0] ?? ''
    const classes = button.match(/class="([^"]+)"/)?.[1].split(' ') ?? []
    // Expand 8px on each side of the original centered 28px target.
    expect(classes).toEqual(expect.arrayContaining(['-mr-2', 'ml-auto', 'size-11', 'md:mr-0', 'md:size-7']))
    expect(classes).not.toContain('size-7')
    expect(classes).toEqual(expect.arrayContaining(['focus-visible:outline-2', 'focus-visible:outline-offset-2', 'focus-visible:outline-ring']))
    expect(button).toContain('aria-haspopup="dialog"')
    expect(button).toMatch(/<svg[^>]*aria-hidden="true"[^>]*lucide-activity|<svg[^>]*lucide-activity[^>]*aria-hidden="true"/)
    expect(html.indexOf('</nav>')).toBeLessThan(html.indexOf(button))
    expect(html.match(/aria-label="システム情報"/g)).toHaveLength(1)
  })

  it.each([
    [NavigationType.Push, '/portfolio', true],
    [NavigationType.Push, '/opportunities/us?assessment=123', false],
    [NavigationType.Push, '/opportunities/jp?assessment=321#countercase', false],
    [NavigationType.Pop, '/portfolio', false],
    [NavigationType.Replace, '/portfolio', false],
  ] as const)('resets scroll only for a new page: %s %s', (action, target, reset) => {
    expect(shouldStartAtTop('/opportunities/us', new URL(target, 'https://example.com'), action)).toBe(reset)
  })

  it('replaces the home URL with the portfolio without adding a history entry', () => {
    const element = matchRoutes(applicationRoutes, '/')?.at(-1)?.route.element
    expect(isValidElement(element) && element.type).toBe(Navigate)
    expect(isValidElement(element) && element.props).toMatchObject({ replace: true, to: '/portfolio' })
  })

  it.each([
    ['/portfolio', ['/portfolio']],
    ['/portfolio/executions', ['/portfolio/executions', '/portfolio']],
    ['/opportunities/us?assessment=sample#countercase', ['/opportunities/us', '/portfolio']],
  ] as const)('opens the portfolio directly from the home logo at %s', async (entry, expectedPathKeys) => {
    const back = entry === '/portfolio' ? '/opportunities/jp' : entry
    const initialEntries = back === entry ? [entry] : [back, entry]
    const router = createMemoryRouter(applicationRoutes, { initialEntries })
    const pathKeys = [router.state.location.pathname]
    const stop = router.subscribe(({ location: { pathname } }) => {
      if (pathKeys.at(-1) !== pathname) pathKeys.push(pathname)
    })
    try {
      const html = renderToStaticMarkup(createElement(MemoryRouter, { initialEntries: [entry] }, createElement(AppShell)))
      const href = html.match(/<a\b[^>]*aria-label="Baibai Loop ホーム"[^>]*href="([^"]+)"/)?.[1]
      expect(href).toBeDefined()
      await router.navigate(href!, { replace: href === entry })
      // SSR does not run the effect of the root alias. Follow its actual redirect options.
      const leaf = router.state.matches.at(-1)?.route.element
      if (isValidElement<NavigateProps>(leaf) && leaf.type === Navigate) {
        await router.navigate(leaf.props.to, { replace: leaf.props.replace })
      }
      // Each page boundary still resets by pathname; the portfolio read scope is shared.
      expect(pathKeys).toEqual(expectedPathKeys)
      expect(router.state.location.pathname).toBe('/portfolio')
      await router.navigate(-1)
      expect(createPath(router.state.location)).toBe(back)
    } finally {
      stop()
      router.dispose()
    }
  })

  it.each([
    ['/opportunities/jp', '割安評価 · 日本株'],
    ['/opportunities/us', '割安評価 · 米国株'],
    ['/opportunities/etf?country=IN', 'ETF調査'],
    ['/portfolio', '>資産状況</h1>'],
    ['/portfolio/executions', '>約定履歴</h1>'],
    ['/world?area=HK&metric=yoy', '>世界経済</h1>'],
    ['/strategy', '>戦略</h1>'],
    ['/strategy?view=lab', '>戦略</h1>'],
    ['/portfolio/not-a-page', 'ページが見つかりません。'],
    ['/proposal', 'ページが見つかりません。'],
    ['/us-proposal', 'ページが見つかりません。'],
  ])('renders the real page at %s independently', async (entry, label) => {
    // This checks the immediate loading branch, not real CPU/runner scheduling.
    vi.useFakeTimers({ toFake: ['performance'] })
    const router = createMemoryRouter(applicationRoutes, { initialEntries: [entry] })
    try {
      const stream = await renderToReadableStream(createElement(RouterProvider, { router }))
      await stream.allReady
      const html = await new Response(stream).text()
      expect(html).toContain(label)
      expect(html).not.toMatch(/href="\/(us-)?proposal"|保存済み提案を見る/)
      if (entry.startsWith('/opportunities/')) expect(html).not.toMatch(/買付株数|発注指値/)
      if (entry.startsWith('/opportunities/') || entry === '/portfolio' || entry === '/portfolio/executions' || entry.startsWith('/strategy') || entry.startsWith('/world')) {
        expect(html.match(/role="status"/g)).toHaveLength(1)
        expect(html).not.toMatch(/読み込んでいます|animate-spin/)
      }
    } finally {
      router.dispose()
      vi.useRealTimers()
    }
  })

  it.each(['IN', 'ID'] as const)('preserves the selected ETF lens when switching Strategy views (%s)', async country => {
    const entry = '/strategy?view=lab&area=' + country
    const router = createMemoryRouter(applicationRoutes, { initialEntries: [entry] })
    try {
      const stream = await renderToReadableStream(createElement(RouterProvider, { router }))
      await stream.allReady
      const html = await new Response(stream).text()
      expect(html).toContain('href="/strategy?area=' + country + '"')
      expect(html).toContain('href="/strategy?view=lab&amp;area=' + country + '"')
    } finally { router.dispose() }
  })

  it.each(['/strategy', '/strategy?view=lab'])('renders the selected sub-tab at %s without a separate route', async entry => {
    const router = createMemoryRouter(applicationRoutes, { initialEntries: [entry] })
    try {
      const stream = await renderToReadableStream(createElement(RouterProvider, { router }))
      await stream.allReady
      const html = await new Response(stream).text()
      const nav = html.match(/<nav\b[^>]*aria-label="戦略の表示"[^>]*>[\s\S]*?<\/nav>/)?.[0] ?? ''
      const links = [...nav.matchAll(/<a\b([^>]*)>([\s\S]*?)<\/a>/g)]
      expect(links.map(([, attrs, body]) => [attrs.match(/href="([^"]+)"/)?.[1], body.replace(/<[^>]*>/g, ''), attrs.includes('aria-current="page"')]))
        .toEqual([['/strategy', '戦略マップ', entry === '/strategy'], ['/strategy?view=lab', '戦略ラボ', entry !== '/strategy']])
      expect(router.state.location.pathname).toBe('/strategy')
      await router.navigate(entry === '/strategy' ? '/strategy?view=lab' : '/strategy')
      expect(router.state.location.pathname).toBe('/strategy')
      await router.navigate(-1)
      expect(createPath(router.state.location)).toBe(entry)
    } finally {
      router.dispose()
    }
  })

  it('only resets scroll for deliberate strategy tab navigation, not back/forward', () => {
    const location = { pathname: '/strategy', hash: '', state: { pageTop: true } }
    expect(shouldStartAtTop('/strategy', location, NavigationType.Push)).toBe(true)
    expect(shouldStartAtTop('/strategy', location, NavigationType.Pop)).toBe(false)
  })

  it('loads the execution history as a child destination in browser history and retains a direct return link', async () => {
    const router = createMemoryRouter(applicationRoutes, { initialEntries: ['/portfolio'] })
    try {
      await router.navigate('/portfolio/executions')
      expect(router.state.location.pathname).toBe('/portfolio/executions')
      const stream = await renderToReadableStream(createElement(RouterProvider, { router }))
      await stream.allReady
      const html = await new Response(stream).text()
      expect(html).toMatch(/<h1[^>]*>約定履歴<\/h1>/)
      const backLink = [...html.matchAll(/<a\b([^>]*)>([\s\S]*?)<\/a>/g)]
        .find(([, , contents]) => contents.endsWith('資産状況に戻る'))
      expect(backLink?.[1]).toContain('href="/portfolio"')
      expect(html).not.toContain('資産状況を読み込んでいます')
      await router.navigate(-1)
      expect(router.state.location.pathname).toBe('/portfolio')
    } finally {
      router.dispose()
    }
  })

  it.each([
    ['/', '/portfolio'],
    ['/portfolio', '/portfolio'],
    ['/portfolio/', '/portfolio'],
    ['/portfolio/executions', '/portfolio'],
    ['/portfolio/executions/', '/portfolio'],
    ['/portfolio/not-a-page', null],
    ['/nowhere', null],
    ['/tasks', null],
    ['/opportunities/jp', '/opportunities/jp'],
    ['/opportunities/us?assessment=sample', '/opportunities/us'],
    ['/opportunities/etf?country=ID&assessment=sample', '/opportunities/etf'],
    ['/strategy', '/strategy'],
    ['/strategy?view=lab', '/strategy'],
    ['/world', '/world'],
    ['/world?area=HK&metric=yoy', '/world'],
    ['/world/invalid', null],
    ['/strategy/invalid', null],
  ])('shows assets, world, strategy and research in the requested order at %s', (entry, activeHref) => {
    const html = renderToStaticMarkup(createElement(MemoryRouter, { initialEntries: [entry] }, createElement(AppShell)))
    const nav = html.match(/<nav\b[^>]*>[\s\S]*?<\/nav>/)?.[0] ?? ''
    const links = [...nav.matchAll(/<a\b([^>]*)>([\s\S]*?)<\/a>/g)]

    const opportunityHref = activeHref?.startsWith('/opportunities/') ? activeHref : '/opportunities/jp'
    expect(links.map((link) => link[1].match(/href="([^"]*)"/)?.[1])).toEqual(['/portfolio', '/world', '/strategy', opportunityHref])
    expect(links.map((link) => link[2].replace(/<[^>]*>/g, ''))).toEqual(['資産', '世界', '戦略', '調査'])
    expect(nav).toContain('grid-cols-4')
    expect(html).toContain('aria-label="システム情報"')
    expect(html).toContain('lucide-activity')
    expect(html).not.toContain('lucide-settings')
    expect(html).not.toMatch(/一覧公開|資産・保有・注文の集計/)
    for (const [, attributes, contents] of links) {
      expect(attributes).toContain('min-h-12')
      expect(attributes).toContain('md:min-h-10')
      expect(attributes).toContain('justify-center')
      expect(attributes).toContain('whitespace-nowrap')
      expect(attributes).toContain('focus-visible:outline-2')
      const selected = attributes.includes(`href="${activeHref}"`)
      expect(attributes.includes('aria-current="page"')).toBe(selected)
      expect(attributes).toContain('route-choice')
      expect(attributes).toContain('type-body')
      expect(attributes).not.toMatch(/underline|bg-primary|before:/)
      expect(contents).toContain('aria-hidden="true"')
      expect(contents).toContain('size-4')
      expect(contents).not.toMatch(/class="[^"]*\bhidden\b/)
    }
  })
  it.each([
    ['us', '/portfolio'], ['us', '/portfolio/executions'],
    ['jp', '/portfolio'], ['jp', '/portfolio/executions'],
    ['us', '/strategy'], ['jp', '/strategy'],
    ['us', '/world'], ['jp', '/world'],
    ['etf', '/portfolio'], ['etf', '/world'], ['etf', '/strategy'],
  ] as const)('returns from %s via %s to that market list without replacing report history', async (market, assetRoute) => {
    // SSR mounts a fresh tree for each route snapshot. Preserve just the
    // AppShell state slot between snapshots to model its mounted lifetime.
    let mountedMarket: string | undefined
    const remembered: string[] = []
    vi.resetModules()
    vi.doMock('react', async original => {
      const react = await original<typeof import('react')>()
      return { ...react, useState: (initial: unknown) => {
        if (initial !== '/opportunities/jp') return react.useState(initial)
        const [value, set] = react.useState(mountedMarket ?? initial)
        return [value, (next: string) => { remembered.push(next); mountedMarket = next; set(next) }]
      } }
    })
    const { applicationRoutes: routes } = await import('../src/routes')
    const marketRoute = `/opportunities/${market}`
    const report = marketRoute + '/?assessment=sample#countercase'
    const readNav = async (router: ReturnType<typeof createMemoryRouter>, label: string) => {
      const stream = await renderToReadableStream(createElement(RouterProvider, { router }))
      await stream.allReady
      const html = await new Response(stream).text()
      const nav = html.match(/<nav\b[^>]*aria-label="メインナビゲーション"[^>]*>([\s\S]*?)<\/nav>/)?.[1] ?? ''
      const link = [...nav.matchAll(/<a\b([^>]*)>([\s\S]*?)<\/a>/g)]
        .find(([, , contents]) => contents.replace(/<[^>]*>/g, '') === label)
      return [link?.[1].match(/href="([^"]*)"/)?.[1], link?.[1].includes('aria-current="page"')] as const
    }

    const router = createMemoryRouter(routes, { initialEntries: [report] })
    try {
      const [portfolio] = await readNav(router, '資産')
      expect(portfolio).toBe('/portfolio')
      const beforeFragment = remembered.length
      await router.navigate(marketRoute + '/?assessment=other#sources')
      expect(await readNav(router, '調査')).toEqual([marketRoute, true])
      expect(remembered).toHaveLength(beforeFragment)
      await router.navigate(-1)
      const topLevel = assetRoute === '/strategy' || assetRoute === '/world'
      await router.navigate(topLevel ? assetRoute : portfolio!)
      if (assetRoute !== portfolio && !topLevel) {
        await readNav(router, '資産')
        await router.navigate(assetRoute)
      }
      const [target, active] = await readNav(router, '調査')
      expect(target).toBe(marketRoute)
      expect(active).toBe(false)
      await router.navigate(target!)
      expect(await readNav(router, '調査')).toEqual([marketRoute, true])
      expect(router.state.location).toMatchObject({ pathname: marketRoute, search: '', hash: '' })

      const hops = assetRoute === '/portfolio/executions' ? 3 : 2
      for (let i = 0; i < hops; i++) await router.navigate(-1)
      expect(router.state.location).toMatchObject({ pathname: marketRoute + '/', search: '?assessment=sample', hash: '#countercase' })
      for (let i = 0; i < hops; i++) await router.navigate(1)
      expect(router.state.location).toMatchObject({ pathname: marketRoute, search: '', hash: '' })

      const beforeInvalid = remembered.length
      // Preserve the old active-link semantics even though a capitalized market is not a report route.
      await router.navigate('/opportunities/JP')
      expect(await readNav(router, '調査')).toEqual(['/opportunities/jp', true])
      await router.navigate('/opportunities/invalid')
      expect(await readNav(router, '調査')).toEqual(['/opportunities/jp', false])
      expect(remembered).toHaveLength(beforeInvalid)
      await router.navigate(assetRoute)
      expect(await readNav(router, '調査')).toEqual([marketRoute, false])
      mountedMarket = undefined // Fresh shell, as at a reload or after the auth gate unmounts it.
      expect(await readNav(router, '調査')).toEqual(['/opportunities/jp', false])
    } finally {
      router.dispose()
      vi.doUnmock('react')
    }
  })

})

describe('ACTIONS_URL', () => {
  it('points at the daily batch workflow over https', () => {
    expect(ACTIONS_URL.startsWith('https://github.com/')).toBe(true)
    expect(ACTIONS_URL).toContain('cloud-daily-batch-current.yml')
  })
})

describe('deep links into the current market publication', () => {
  it.each(['#countercase', '#sources'])('restores %s rather than the report top on history return', hash => {
    const heading = {}
    const panel = { querySelector: (selector: string) => selector === hash ? heading : null } as unknown as HTMLElement
    for (const same of [false, true]) expect(reportFocusTarget(panel, hash, NavigationType.Pop, same)).toBe(heading)
    expect(reportFocusTarget(panel, hash, NavigationType.Push, true)).toBe(heading)
  })

  it('keeps ordinary history restoration and mobile report selection independent', () => {
    const panel = {} as HTMLElement
    vi.stubGlobal('window', { matchMedia: () => ({ matches: false }) })
    try {
      expect(reportFocusTarget(panel, '', NavigationType.Pop, true)).toBeNull()
      expect(reportFocusTarget(panel, '', NavigationType.Pop, false)).toBe(panel)
      expect(reportFocusTarget(panel, '', NavigationType.Push, true)).toBe(panel)
    } finally {
      vi.unstubAllGlobals()
    }
  })

  async function renderPublication(path: string, view: OpportunityView | 'unpublished' | 'error') {
    // SSR cannot run the page's fetch effect. Provide its completed state only;
    // route matching, search parameters, document order, and links are the real page.
    const state = typeof view === 'string' ? { status: view } : { status: 'loaded', view }
    vi.resetModules()
    vi.doMock('react', async original => {
      const react = await original<typeof import('react')>()
      return { ...react, useState: (initial: unknown) => react.useState(
        typeof initial === 'object' && initial !== null && 'status' in initial && initial.status === 'loading'
          ? state
          : initial,
      ) }
    })
    const routes = (await import('../src/routes')).applicationRoutes
    const { TooltipProvider } = await import('../src/components/ui/tooltip')
    const router = createMemoryRouter(routes, { initialEntries: [path] })
    try {
      const stream = await renderToReadableStream(createElement(TooltipProvider, null, createElement(RouterProvider, { router })))
      await stream.allReady
      return await new Response(stream).text()
    } finally {
      router.dispose()
      vi.doUnmock('react')
    }
  }

  const entry = {
    assessment_id: 'current', market: 'US', currency: 'USD', ticker: 'CURRENT', share_class: '普通株',
    as_of: '2026-12-09', quote_date: '2026-12-08', quote_price: '100', horizon_end: '2027-12-09',
    conclusion: 'undetermined', rationale: '調査中', countercase: '需要減少', revisit_when: '次回決算',
    evidence: [], scenarios: [], current_value_per_share: null, value_discount: null, value_upside: null,
  } satisfies OpportunityItem
  const view: OpportunityView = {
    schema_version: 1, status: 'ready', market: 'US', generation: 'a'.repeat(64), published_at: '2026-12-09T12:00:00Z',
    items: [entry],
  }

  it.each([
    ['A', 'B', 'B'],
    ['A', 'common', '普通株'],
    ['ordinary', 'adr', 'ADR'],
    ['common', 'preferred', '優先株'],
    ['common', 'ordinary', '普通株（ordinary）'],
    ['普通株', 'common', '普通株（common）'],
    ['common', '普通株', '普通株'],
    ['B', 'class-a', 'class-a'],
  ])('distinguishes the focused report for the same ticker (%s → %s)', async (first, second, label) => {
    const html = await renderPublication('/opportunities/us?assessment=second', {
      ...view, items: [{ ...entry, share_class: first }, { ...entry, assessment_id: 'second', share_class: second }],
    })
    expect(html).toContain(`aria-label="米国株、CURRENT、${label}の評価詳細"`)
    const backLink = html.match(/<a\b([^>]*)>一覧に戻る<\/a>/)?.[1]
    expect(backLink).toContain('href="/opportunities/us"')
    expect(backLink).toMatch(/class="[^"]*\bmin-h-11\b[^"]*md:hidden/)
    expect(backLink).not.toMatch(/\brole=|\btabindex=/)
    const row = html.match(/id="candidate-second"[^>]*>([\s\S]*?)<\/a>/)?.[1]
    expect(row?.replace(/<[^>]*>/g, '')).toContain(`CURRENT · ${label}`)
    expect(html.slice(html.indexOf('<section aria-label="米国株'))).toContain(`>CURRENT · ${label}<`)
  })

  it('jumps from the rationale to the allowed source in the same report', async () => {
    const official = 'https://disclosure2dl.edinet-fsa.go.jp/searchdocument/pdf/S100Z7NE.pdf'
    const jp = {
      ...entry, market: 'JP', currency: 'JPY', ticker: '5078',
      evidence: [{ label: '半期報告書', public_url: official }, { label: '保存資料' }],
    } satisfies OpportunityItem
    const html = await renderPublication('/opportunities/jp?assessment=current#sources', { ...view, market: 'JP', items: [jp] })
    expect(html).toMatch(/評価の概要<\/h3><p[^>]*>割安の判断は保留<\/p>[\s\S]*企業と評価<\/h3><a[^>]*href="#sources">出典へ<\/a><a[^>]*href="#countercase">反証へ<\/a>/)
    expect(html).toMatch(/企業と評価<\/h3><a [^>]*href="#sources">出典へ<\/a>/)
    expect(html).toMatch(/id="sources" tabindex="-1">出典<\/h3>[\s\S]*?href="https:\/\/disclosure2dl\.edinet-fsa\.go\.jp\/searchdocument\/pdf\/S100Z7NE\.pdf"[\s\S]*?>半期報告書<\/a>/)
    expect(html).toMatch(/半期報告書<\/a>[\s\S]*<details class="type-body"><summary[^>]*>その他の参照資料<\/summary>[\s\S]*<li>保存資料<\/li>[\s\S]*?<\/details>/)
    const evidenceLinks = [...html.matchAll(/<a\b([^>]*)>(反証へ|出典へ|半期報告書)<\/a>/g)]
    expect(evidenceLinks.map(([, , label]) => label)).toEqual(['出典へ', '反証へ', '半期報告書'])
    for (const [, attributes] of evidenceLinks) {
      const classes = attributes.match(/class="([^"]*)"/)?.[1].split(' ')
      expect(classes).toEqual(expect.arrayContaining([
        'underline', 'focus-visible:outline-2', 'focus-visible:outline-offset-2', 'focus-visible:outline-ring',
      ]))
    }
    expect(evidenceLinks[2][1]).toContain('rel="noreferrer noopener" target="_blank"')
  })

  it.each([
    { evidence: [], label: 'no sources' },
    { evidence: [{ label: '保存資料', public_url: 'https://example.com/report' }], label: 'label-only sources' },
  ])('does not offer a source shortcut for $label', async ({ evidence }) => {
    const html = await renderPublication('/opportunities/us?assessment=current', { ...view, items: [{ ...entry, evidence }] })
    expect(html).not.toContain('href="#sources"')
    expect(html).toContain('href="#countercase"')
    if (evidence.length) {
      expect(html).toMatch(/id="sources" tabindex="-1">出典<\/h3>[\s\S]*<details class="type-body"><summary[^>]*>参照資料<\/summary>[\s\S]*<li>保存資料<\/li>/)
    } else expect(html).not.toContain('id="sources"')
  })

  it('opens the reviewed list without a tutorial or order disclaimer', async () => {
    const html = await renderPublication('/opportunities/us', view)
    expect(html).toContain('公開レポート · 1件')
    expect(html).not.toMatch(/市場探索または銘柄指定|売買を指示|候補を選ぶと/)
  })

  it('explains a missing bookmarked assessment before the ready market list', async () => {
    const html = await renderPublication('/opportunities/us?assessment=removed', view)
    const missing = html.indexOf('この評価は現在公開されていません。')
    expect(missing).toBeGreaterThanOrEqual(0)
    expect(html.indexOf('公開レポート')).toBeGreaterThan(missing)
  })

  it.each([
    ['', '公開された評価は0件です。'],
    ['?assessment=removed', 'この市場の公開レポートは0件のため、指定の評価は表示できません。'],
  ])('renders one status for a published empty market (%s)', async (search, message) => {
    const html = await renderPublication('/opportunities/us' + search, { ...view, status: 'empty', items: [] })
    const statuses = [...html.matchAll(/<p\b[^>]*role="status"[^>]*>([^<]+)<\/p>/g)].map(([, text]) => text)
    expect(statuses).toEqual([message])
    expect(html).toMatch(/<h1\b[^>]*>割安評価 · 米国株<\/h1>/)
    expect(html).not.toContain('の評価詳細"')
  })

  it.each([
    ['unpublished', 'status', 'この市場の評価は未公開です。'],
    ['error', 'alert', '評価を読み込めませんでした。'],
  ] as const)('preserves the %s message when visiting an old link', async (state, role, message) => {
    const html = await renderPublication('/opportunities/us?assessment=removed', state)
    expect(html).toContain('<p class="type-body" role="' + role + '">' + message + '</p>')
    expect(html).not.toMatch(/0件|現在公開されていません/)
  })
})
