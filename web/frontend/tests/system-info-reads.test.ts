import { Children, createElement, isValidElement, type ReactElement, type ReactNode } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { createMemoryRouter, MemoryRouter, Outlet, RouterProvider } from 'react-router'
import { afterEach, expect, it, vi } from 'vitest'

import { getViewPassword, setViewPassword, subscribeAuthRequired } from '../src/api/auth'
import { pageReads } from '../src/api/page-reads'
import type { DisplayedDates } from '../src/api/system-dates'
import { AppShell } from '../src/components/AppShell'
import { StrategyPage } from '../src/pages/StrategyPage'
import { WorldPage } from '../src/pages/WorldPage'
import { FundPage } from '../src/pages/FundPage'

type Effect = { onMount: () => void | (() => void); inputs: readonly unknown[] }
const hooks = vi.hoisted(() => ({ effects: [] as Effect[], contentKey: '' }))
vi.mock('react', async original => ({
  ...await original<typeof import('react')>(),
  useEffect: (onMount: Effect['onMount'], inputs: Effect['inputs']) => { hooks.effects.push({ onMount, inputs }) },
}))
vi.mock('../src/components/LoadingIndicator', () => ({ LoadingIndicator: () => null }))
// Expose the open portal to Node rendering. Radix's trigger and positioning are not under test.
vi.mock('../src/components/ui/popover', () => ({
  Popover: ({ children }: { children: ReactNode }) => children,
  PopoverTrigger: ({ children }: { children: ReactNode }) => children,
  PopoverContent: ({ children }: { children: ReactElement }) => {
    hooks.contentKey = String(children.key)
    return children
  },
}))

function settings() {
  let key = ''
  let effects: (Effect & { cleanup: void | (() => void) })[] = []
  function close() {
    effects.forEach(effect => effect.cleanup?.())
    effects = []
    key = ''
  }
  function render(path: string, displayed?: DisplayedDates) {
    hooks.effects = []
    let menuKey = ''
    function Shell() {
      const shell = AppShell({ displayed })
      // Preserve both real React keys when replaying effect lifetimes in Node.
      const children = (shell.props.children as ReactElement<{ children: ReactNode }>).props.children
      const menu = Children.toArray(children).find(child => isValidElement(child)
        && typeof child.type === 'function' && child.type.name === 'SystemInfoMenu') as ReactElement
      menuKey = String(menu.key)
      return shell
    }
    const html = renderToStaticMarkup(createElement(MemoryRouter, { initialEntries: [path] }, createElement(Shell)))
    const nextKey = menuKey + ':' + hooks.contentKey
    if (nextKey !== key) close()
    const same = (effect: Effect, previous?: Effect) => previous && effect.inputs.length === previous.inputs.length
      && effect.inputs.every((value, index) => Object.is(value, previous.inputs[index]))
    const prior = effects
    prior.forEach((effect, index) => {
      if (!hooks.effects[index] || !same(hooks.effects[index], effect)) effect.cleanup?.()
    })
    effects = hooks.effects.map((effect, index) => same(effect, prior[index]) ? prior[index] : { ...effect, cleanup: effect.onMount() })
    key = nextKey
    return html
  }
  return { close, render }
}

const DASHBOARD = '/api/dashboard'
const JP = '/api/opportunities/jp'
const US = '/api/opportunities/us'
const feeds = [DASHBOARD, JP, US] as const
function pendingFetch(password = 'synthetic-first-password') {
  const fetch = vi.fn((_path: string, _init: RequestInit) => new Promise<Response>(() => {}))
  vi.stubGlobal('fetch', fetch)
  vi.stubGlobal('localStorage', { getItem: () => password })
  return fetch
}

afterEach(() => vi.unstubAllGlobals())

it.each([
  ['/portfolio', 'dashboard', DASHBOARD],
  ['/portfolio/executions', 'dashboard', DASHBOARD],
  ['/opportunities/jp?assessment=exact#sources', 'JP', JP],
  ['/opportunities/us', 'US', US],
] as const)('does not restart reads for the other feeds when the lazy page becomes active at %s', (path, source, active) => {
  const fetch = pendingFetch()
  const panel = settings()
  const page = pageReads()
  try {
    panel.render(path) // The menu opens while the primary route chunk is still pending.
    expect(fetch.mock.calls.map(([url]) => url)).toEqual(feeds)
    page.read(active, vi.fn(), vi.fn())
    panel.render(path, { source, dates: {} })
    expect(fetch.mock.calls.map(([url]) => url)).toEqual([...feeds, active])
    for (const [url, init] of fetch.mock.calls.slice(0, 3)) expect(init.signal?.aborted).toBe(url === active)
    expect(fetch.mock.calls[3][1].signal?.aborted).toBe(false)
  } finally {
    panel.close()
    page.cancel()
  }
})

it('retains the independent fallback, current unpublished state, and a fresh open after navigation or password reset', () => {
  const fetch = pendingFetch()
  const panel = settings()
  try {
    // If the data route fails before it becomes an owner, all menu feeds remain usable.
    panel.render('/opportunities/jp')
    expect(fetch.mock.calls.map(([url]) => url)).toEqual(feeds)
    expect(fetch.mock.calls.every(([, init]) => !init.signal?.aborted)).toBe(true)

    // Opening a different market remounts the menu. The active page's unpublished status wins.
    const html = panel.render('/opportunities/us', { source: 'US', dates: { US: 'unpublished' } })
    expect(fetch.mock.calls.slice(0, 3).every(([, init]) => init.signal?.aborted)).toBe(true)
    expect(fetch.mock.calls.slice(3).map(([url]) => url)).toEqual([DASHBOARD, JP])
    expect(html).toMatch(/一覧公開 · 米国株[\s\S]*?>未公開<\/dd>/)

    // Auth recovery unmounts the protected view, just like closing the menu.
    panel.close()
    expect(fetch.mock.calls.every(([, init]) => init.signal?.aborted)).toBe(true)
    vi.stubGlobal('localStorage', { getItem: () => 'synthetic-next-password' })
    panel.render('/opportunities/us', { source: 'US', dates: { US: 'unpublished' } })
    const fresh = fetch.mock.calls.slice(5)
    expect(fresh.map(([url]) => url)).toEqual([DASHBOARD, JP])
    expect(fresh.every(([, init]) => new Headers(init.headers).get('Authorization') === 'Bearer synthetic-next-password')).toBe(true)
  } finally {
    panel.close()
  }
})


it.each([401, 403] as const)('retains the shared credential behavior when the open menu receives HTTP %s', async status => {
  let password: string | null = null
  vi.stubGlobal('localStorage', {
    getItem: () => password,
    setItem: (_key: string, value: string) => { password = value },
    removeItem: () => { password = null },
  })
  setViewPassword('synthetic-current-password')
  vi.stubGlobal('fetch', vi.fn(async (path: string) => path === US
    ? new Response(null, { status })
    : new Promise<Response>(() => {})))
  const listener = vi.fn()
  const unsub = subscribeAuthRequired(listener)
  const panel = settings()
  try {
    panel.render('/opportunities/jp', { source: 'JP', dates: {} })
    await new Promise(resolve => setTimeout(resolve, 0))
    expect(getViewPassword()).toBe(status === 401 ? null : 'synthetic-current-password')
    expect(listener.mock.calls).toEqual(status === 401 ? [['rejected']] : [])
  } finally {
    panel.close()
    unsub()
    setViewPassword('')
  }
})

const STRATEGY = '/api/strategy'
const strategyView = {
  schema_version: 8, market_observation: null, discovery_comparison: null, price_observation: null,
  reviews: { policy: null, discovery: null, price_observation: null },
  generation: 'a'.repeat(64), published_at: '2030-01-04T10:25:00Z',
  map_revision: 'synthetic', objective: '方針の検証例',
  source_receipt: null, input_seed_sha256: null, experiment: null,
  map: ['market', 'discovery', 'valuation', 'entry', 'hold', 'exit'].map(id => ({
    id, label: id, summary: '検証例', status: 'implemented', details: [],
  })),
}

function startReadPage(update: (value?: DisplayedDates) => void, path: string, Page: typeof StrategyPage, entry: string) {
  hooks.effects = []
  const router = createMemoryRouter([{ path, element: createElement(Outlet, { context: update }),
    children: [{ index: true, element: createElement(Page) }] }], { initialEntries: [entry] })
  renderToStaticMarkup(createElement(RouterProvider, { router }))
  const effects = hooks.effects.filter(item => item.inputs?.includes(update))
  expect(effects.length).toBeGreaterThan(0)
  const stops = effects.map(effect => effect.onMount())
  return () => { stops.forEach(stop => stop?.()); router.dispose() }
}

it.each([
  [() => Response.json(strategyView), { dateTime: strategyView.published_at }, '2030-01-04 19:25 JST'],
  [() => Response.json({ ...strategyView, published_at: 'not-a-time' }), 'error', '取得できません'],
  [() => Response.json({ detail: 'view not found' }, { status: 404 }), 'unpublished', '未公開'],
] as const)('uses only the strategy page response for its publication clock (%s)', async (response, expected, text) => {
  const fetch = vi.fn((path: string, _init: RequestInit) => path === STRATEGY
    ? Promise.resolve(response()) : new Promise<Response>(() => {}))
  vi.stubGlobal('fetch', fetch)
  vi.stubGlobal('localStorage', { getItem: () => 'synthetic' })
  const update = vi.fn<(value?: DisplayedDates) => void>()
  const stop = startReadPage(update, '/strategy', StrategyPage, '/strategy?view=lab')
  const panel = settings()
  try {
    expect(fetch.mock.calls.map(([path]) => path)).toEqual([STRATEGY])
    const loading = update.mock.calls[0]?.[0]
    expect(loading).toEqual({ source: 'strategy', dates: { strategy: undefined } })
    expect(panel.render('/strategy', loading)).toMatch(/戦略公開[\s\S]*?aria-hidden="true">—<\/span>/)
    await vi.waitFor(() => expect(update).toHaveBeenLastCalledWith({ source: 'strategy', dates: { strategy: expected } }))
    const loaded = update.mock.calls.at(-1)?.[0]
    const html = panel.render('/strategy?view=lab', loaded)
    expect(html.replace(/<[^>]*>/g, '')).toContain('戦略公開' + text)
    // The menu still has independent sources, but must not read strategy again.
    expect(fetch.mock.calls.map(([path]) => path)).toEqual([STRATEGY, ...feeds])
    // Returning to another tab never carries the page's strategy clock with it.
    expect(panel.render('/portfolio', loaded)).not.toContain('戦略公開')
    expect(fetch.mock.calls.filter(([path]) => path === STRATEGY)).toHaveLength(1)
  } finally {
    panel.close()
    stop()
  }
  expect(update).toHaveBeenLastCalledWith()
})

const WORLD = '/api/world'
const worldView = {
  schema_version: 1, generation: 'a'.repeat(64), as_of: '2030-01-04',
  known_at: '2030-01-04T10:00:00Z', published_at: '2030-01-04T10:25:00Z',
  common_quarter: '2029-10-01', capital_common_quarter: null,
  areas: [{ area_id: 'JP', name: '日本', kind: 'country', member_area_ids: [] }],
  macro: [], capital: [], policies: [], market_observation: null,
}

it.each([
  [() => Response.json(worldView), { dateTime: worldView.published_at }, '2030-01-04 19:25 JST'],
  [() => Response.json({ ...worldView, published_at: 'invalid' }), 'error', '取得できません'],
  [() => Response.json({ detail: 'view not found' }, { status: 404 }), 'unpublished', '未公開'],
] as const)('uses exactly one world page response for its publication clock (%s)', async (response, expected, text) => {
  const fetch = vi.fn((path: string, _init: RequestInit) => path === WORLD
    ? Promise.resolve(response()) : new Promise<Response>(() => {}))
  vi.stubGlobal('fetch', fetch)
  vi.stubGlobal('localStorage', { getItem: () => 'synthetic' })
  const update = vi.fn<(value?: DisplayedDates) => void>()
  const stop = startReadPage(update, '/world', WorldPage, '/world?area=HK&metric=yoy')
  const panel = settings()
  try {
    expect(fetch.mock.calls.map(([path]) => path)).toEqual([WORLD])
    const loading = update.mock.calls[0]?.[0]
    expect(loading).toEqual({ source: 'world', dates: { world: undefined } })
    expect(panel.render('/world', loading)).toContain('世界公開')
    await vi.waitFor(() => expect(update).toHaveBeenLastCalledWith({ source: 'world', dates: { world: expected } }))
    const loaded = update.mock.calls.at(-1)?.[0]
    expect(panel.render('/world?area=US', loaded).replace(/<[^>]*>/g, '')).toContain('世界公開' + text)
    expect(fetch.mock.calls.map(([path]) => path)).toEqual([WORLD, ...feeds])
    expect(panel.render('/strategy', loaded)).not.toContain('世界公開')
    expect(fetch.mock.calls.filter(([path]) => path === WORLD)).toHaveLength(1)
  } finally {
    panel.close()
    stop()
  }
  expect(update).toHaveBeenLastCalledWith()
})

const ETF = '/api/opportunities/etf'
const fundView = {
  schema_version: 1, generation: 'a'.repeat(64), artifact_generation: 'b'.repeat(64),
  published_at: '2030-01-04T10:25:00Z', status: 'empty', items: [],
}
it.each([
  [() => Response.json(fundView), { dateTime: fundView.published_at }, '2030-01-04 19:25 JST'],
  [() => Response.json({ ...fundView, published_at: 'invalid' }), 'error', '取得できません'],
  [() => Response.json({ detail: 'view not found' }, { status: 404 }), 'unpublished', '未公開'],
] as const)('uses exactly one ETF page response for its publication clock (%s)', async (response, expected, text) => {
  const fetch = vi.fn((path: string, _init: RequestInit) => path === ETF
    ? Promise.resolve(response()) : new Promise<Response>(() => {}))
  vi.stubGlobal('fetch', fetch)
  vi.stubGlobal('localStorage', { getItem: () => 'synthetic' })
  const update = vi.fn<(value?: DisplayedDates) => void>()
  const stop = startReadPage(update, '/opportunities/etf', FundPage, '/opportunities/etf?country=IN')
  const panel = settings()
  try {
    expect(fetch.mock.calls.map(([path]) => path)).toEqual([ETF])
    const loading = update.mock.calls[0]?.[0]
    expect(loading).toEqual({ source: 'etf', dates: { etf: undefined } })
    expect(panel.render('/opportunities/etf', loading)).toContain('ETF調査公開')
    await vi.waitFor(() => expect(update).toHaveBeenLastCalledWith({ source: 'etf', dates: { etf: expected } }))
    const loaded = update.mock.calls.at(-1)?.[0]
    expect(panel.render('/opportunities/etf?country=ID', loaded).replace(/<[^>]*>/g, '')).toContain('ETF調査公開' + text)
    expect(fetch.mock.calls.map(([path]) => path)).toEqual([ETF, ...feeds])
    expect(panel.render('/opportunities/jp', loaded)).not.toContain('ETF調査公開')
    expect(fetch.mock.calls.filter(([path]) => path === ETF)).toHaveLength(1)
  } finally {
    panel.close()
    stop()
  }
  expect(update).toHaveBeenLastCalledWith()
})
