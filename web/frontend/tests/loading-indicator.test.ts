import { createElement, type ReactNode } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { MemoryRouter, Route, Routes } from 'react-router'
import { afterEach, expect, it, vi } from 'vitest'

import { AppLayout } from '../src/components/AppLayout'
import { LoadingIndicator } from '../src/components/LoadingIndicator'
import { DashboardPage } from '../src/pages/DashboardPage'

const state = vi.hoisted(() => ({
  visible: undefined as boolean | undefined,
  deadline: undefined as number | undefined,
  effect: undefined as (() => void | (() => void)) | undefined,
}))

vi.mock('react', async original => {
  const react = await original<typeof import('react')>()
  return {
    ...react,
    useState: (initial: unknown) => {
      const seed = typeof initial === 'function' ? initial() : initial
      if (typeof seed === 'number') return [state.deadline ??= seed, vi.fn()]
      if (typeof seed === 'boolean') return [state.visible ??= seed, (visible: boolean) => { state.visible = visible }]
      return react.useState(initial)
    },
    useEffect: (setup: () => void | (() => void)) => { state.effect = setup },
  }
})
vi.mock('../src/components/AppShell', () => ({ AppShell: () => null }))
vi.mock('../src/api/use-dashboard', () => ({
  PortfolioReadScope: ({ children }: { children: ReactNode }) => children,
  useDashboard: () => ({ data: null, error: null }),
  DASHBOARD_UNPUBLISHED_MESSAGE: 'まだ公開されていません。',
}))

const label = '資産状況を読み込んでいます'
const render = () => renderToStaticMarkup(createElement(LoadingIndicator, { label }))
const route = (page: ReactNode, pathname = '/portfolio') => renderToStaticMarkup(
  createElement(MemoryRouter, { initialEntries: [pathname] },
    createElement(Routes, null,
      createElement(Route, { element: createElement(AppLayout) },
        createElement(Route, { path: pathname, element: page }),
      ),
    ),
  ),
)
const pendingChunk = new Promise<never>(() => {})
function PendingRoute(): never { throw pendingChunk }
const chunk = (pathname = '/portfolio') => route(createElement(PendingRoute), pathname)
const asset = () => route(createElement(DashboardPage))

afterEach(() => {
  vi.useRealTimers()
  state.visible = undefined
  state.deadline = undefined
  state.effect = undefined
})

it('reserves the same space and announces only a sustained load', () => {
  vi.useFakeTimers()
  const first = render()
  expect(first).toContain('min-h-28')
  expect(first).toContain('role="status"')
  expect(first).not.toContain(label)
  expect(first).not.toContain('animate-spin')

  const cleanup = state.effect!()
  vi.advanceTimersByTime(199)
  expect(render()).toBe(first)
  vi.advanceTimersByTime(1)

  const loading = render()
  expect(loading).toContain('min-h-28')
  expect(loading).toContain('<span class="sr-only">' + label + '</span>')
  expect(loading).toContain('aria-hidden="true"')
  expect(loading).toContain('motion-safe:animate-spin')
  cleanup?.()
})

it('does not produce an announcement or a visible spinner after a quick read or unmount', () => {
  vi.useFakeTimers()
  render()
  const cleanup = state.effect!()
  vi.advanceTimersByTime(100)
  cleanup?.()
  vi.advanceTimersByTime(1000)
  expect(state.visible).toBe(false)
})

it('shows the already-delayed spinner during the asset page handoff without a blank timer gap', () => {
  vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'performance'] })
  expect(chunk()).not.toContain('animate-spin')
  const cleanup = state.effect!()
  vi.advanceTimersByTime(240)
  expect(chunk()).toContain('animate-spin')
  cleanup?.()
  state.visible = undefined // Only the indicator remounts; the path's scope stays.
  const handoff = asset()
  expect(handoff).toContain('>資産状況</h1>')
  expect(handoff).toContain('motion-safe:animate-spin')
  expect(handoff).toContain(label)
  expect(handoff.match(/role="status"/g)).toHaveLength(1)
})

it('gives a quick handoff only the remainder of the initial route delay', () => {
  vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'performance'] })
  expect(chunk()).not.toContain('animate-spin')
  const cleanup = state.effect!()
  vi.advanceTimersByTime(80)
  cleanup?.()
  state.visible = undefined
  expect(asset()).not.toContain('animate-spin')
  const stop = state.effect!()
  vi.advanceTimersByTime(119)
  expect(asset()).not.toContain('animate-spin')
  vi.advanceTimersByTime(1)
  expect(asset()).toContain('animate-spin')
  stop?.()
})

it('starts a fresh delay on an explicit retry or a new pathname scope', () => {
  vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'performance'] })
  chunk()
  vi.advanceTimersByTime(250)
  state.visible = undefined
  const retry = () => route(createElement(LoadingIndicator, { label, fromRouteStart: false }))
  expect(retry()).not.toContain('animate-spin')
  const cleanup = state.effect!()
  vi.advanceTimersByTime(199)
  expect(retry()).not.toContain('animate-spin')
  vi.advanceTimersByTime(1)
  expect(retry()).toContain('animate-spin')
  cleanup?.()
  state.visible = undefined
  state.deadline = undefined // AppLayout keys the scope by pathname.
  expect(chunk('/opportunities/jp')).not.toContain('animate-spin')
})
