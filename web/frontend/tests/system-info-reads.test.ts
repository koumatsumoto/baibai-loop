import { Children, createElement, isValidElement, type ReactElement, type ReactNode } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { MemoryRouter } from 'react-router'
import { afterEach, expect, it, vi } from 'vitest'

import { getViewPassword, setViewPassword, subscribeAuthRequired } from '../src/api/auth'
import { pageReads } from '../src/api/page-reads'
import type { DisplayedDates } from '../src/api/system-dates'
import { AppShell } from '../src/components/AppShell'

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
