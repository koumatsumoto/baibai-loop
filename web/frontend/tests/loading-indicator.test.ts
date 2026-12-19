import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { afterEach, expect, it, vi } from 'vitest'

import { LoadingIndicator } from '../src/components/LoadingIndicator'

const state = vi.hoisted(() => ({
  visible: false,
  effect: undefined as (() => () => void) | undefined,
}))

vi.mock('react', async original => ({
  ...await original<typeof import('react')>(),
  useState: () => [state.visible, (visible: boolean) => { state.visible = visible }],
  useEffect: (setup: () => () => void) => { state.effect = setup },
}))

const label = '資産状況を読み込んでいます'
const render = () => renderToStaticMarkup(createElement(LoadingIndicator, { label }))

afterEach(() => {
  vi.useRealTimers()
  state.visible = false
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
  expect(loading).toContain(`<span class="sr-only">${label}</span>`)
  expect(loading).toContain('aria-hidden="true"')
  expect(loading).toContain('motion-safe:animate-spin')
  cleanup()
})

it('does not produce an announcement or a visible spinner after a quick read or unmount', () => {
  vi.useFakeTimers()
  render()
  const cleanup = state.effect!()
  vi.advanceTimersByTime(100)
  cleanup()
  vi.advanceTimersByTime(1000)
  expect(state.visible).toBe(false)
})
