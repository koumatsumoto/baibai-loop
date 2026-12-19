import { createElement, type ComponentProps, type MouseEvent } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { createMemoryRouter, RouterProvider } from 'react-router'
import { beforeEach, expect, it, vi } from 'vitest'

import { OpportunityPage } from '../src/pages/OpportunityPage'

type Effect = { run: () => unknown; deps?: readonly unknown[] }
const fixture = vi.hoisted(() => ({
  links: new Map<string, (event: MouseEvent<HTMLAnchorElement>) => void>(),
  effects: [] as Effect[],
  focus: vi.fn(),
  router: null as ReturnType<typeof createMemoryRouter> | null,
  status: 'unpublished',
}))
vi.mock('react', async original => {
  const react = await original<typeof import('react')>()
  return {
    ...react,
    useState: (initial: unknown) => react.useState(
      typeof initial === 'object' && initial !== null && 'status' in initial && initial.status === 'loading'
        ? { status: fixture.status }
        : initial,
    ),
    // SSR is only the tree reader here; the test invokes the actual focus effect.
    useEffect: (run: Effect['run'], deps?: readonly unknown[]) => { fixture.effects.push({ run, deps }) },
  }
})
vi.mock('react-router', async original => {
  const router = await original<typeof import('react-router')>()
  // The real helper delegates to useNavigate, which requires a client layout
  // effect. The fixture keeps a real memory history but supplies that dispatch.
  const dispatch: typeof router.useLinkClickHandler = (to, options) => event => {
    if (event.button !== 0 || event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return
    event.preventDefault()
    void fixture.router!.navigate(to, { state: options?.state })
  }
  return {
    ...router,
    useLinkClickHandler: dispatch,
    Link: (props: ComponentProps<typeof router.Link>) => {
      const ordinaryClick = dispatch(props.to, { state: props.state })
      if (typeof props.to === 'string' && /^\/opportunities\/(jp|us)$/.test(props.to)) {
        fixture.links.set(props.to, event => {
          props.onClick?.(event)
          if (!event.defaultPrevented) ordinaryClick(event)
        })
        if (props['aria-current'] === 'page' && props.ref && typeof props.ref === 'object') {
          props.ref.current = { focus: fixture.focus } as unknown as HTMLAnchorElement
        }
      }
      return createElement(router.Link, props)
    },
  }
})

function mount(router: ReturnType<typeof createMemoryRouter>) {
  fixture.router = router
  fixture.links.clear()
  fixture.effects.length = 0
  const html = renderToStaticMarkup(createElement(RouterProvider, { router }))
  const path = router.state.location.pathname
  const focusEffect = fixture.effects.find(({ deps }) => (
    (deps?.[0] as { pathname?: string } | undefined)?.pathname === path &&
      deps?.[1] === router.state.historyAction
  ))
  if (!focusEffect) throw new Error('Missing market navigation effect')
  focusEffect.run()
  return html
}
function makeRouter(path: string) {
  return createMemoryRouter([{ path: '/opportunities/:market', element: createElement(OpportunityPage) }], { initialEntries: [path] })
}
function click(to: string, detail: number, modifiers: Partial<MouseEvent<HTMLAnchorElement>> = {}) {
  const event = { detail, button: 0, defaultPrevented: false, ...modifiers, preventDefault() { this.defaultPrevented = true } }
  fixture.links.get(to)!(event as MouseEvent<HTMLAnchorElement>)
  return event.defaultPrevented
}
beforeEach(() => {
  fixture.focus.mockClear()
  fixture.status = 'unpublished'
})

it.each([
  ['jp', 'us', 'unpublished', 'この市場の評価は未公開です。'],
  ['us', 'jp', 'error', '評価を読み込めませんでした。'],
])('continues keyboard focus from %s to %s when the destination is %s', async (from, to, status, message) => {
  const router = makeRouter('/opportunities/' + from)
  try {
    mount(router)
    expect(fixture.focus).not.toHaveBeenCalled() // first entry
    expect(click('/opportunities/' + to, 0)).toBe(true)
    await vi.waitFor(() => expect(router.state.location.pathname).toBe('/opportunities/' + to))
    fixture.status = status
    expect(mount(router)).toContain(message)
    expect(fixture.focus).toHaveBeenCalledTimes(1)
    expect(fixture.focus).toHaveBeenCalledWith({ preventScroll: true })

    await router.navigate(-1)
    mount(router)
    await router.navigate(1)
    mount(router)
    expect(fixture.focus).toHaveBeenCalledTimes(1)
  } finally { router.dispose() }
})

it('does not override pointer or modified clicks, direct entry, or a report fragment', async () => {
  const router = makeRouter('/opportunities/jp')
  try {
    mount(router)
    expect(click('/opportunities/us', 0, { ctrlKey: true })).toBe(false)
    expect(router.state.location.pathname).toBe('/opportunities/jp')
    expect(click('/opportunities/us', 0, { defaultPrevented: true })).toBe(true)
    expect(router.state.location.pathname).toBe('/opportunities/jp')
    expect(click('/opportunities/us', 1)).toBe(true)
    await vi.waitFor(() => expect(router.state.location.pathname).toBe('/opportunities/us'))
    expect(router.state.location.state).toBeNull()
    mount(router)
    await router.navigate('/opportunities/us?assessment=removed#sources')
    mount(router)
    expect(fixture.focus).not.toHaveBeenCalled()
  } finally { router.dispose() }
})
