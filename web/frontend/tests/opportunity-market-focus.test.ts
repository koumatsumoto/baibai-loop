import { createElement, type ComponentProps, type MouseEvent } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { createMemoryRouter, RouterProvider } from 'react-router'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'

import type { OpportunityView } from '../src/api/types'

import { TooltipProvider } from '../src/components/ui/tooltip'
import { OpportunityPage } from '../src/pages/OpportunityPage'

type Effect = { run: () => unknown; deps?: readonly unknown[] }
const fixture = vi.hoisted(() => ({
  links: new Map<string, (event: MouseEvent<HTMLAnchorElement>) => void>(),
  effects: [] as Effect[],
  focus: vi.fn(),
  detailFocus: vi.fn(),
  detailScroll: vi.fn(),
  fragmentFocus: vi.fn(),
  fragmentScroll: vi.fn(),
  view: null as OpportunityView | null,
  wide: true,
  panelTop: 144,
  router: null as ReturnType<typeof createMemoryRouter> | null,
  status: 'unpublished',
}))
vi.mock('react', async original => {
  const react = await original<typeof import('react')>()
  return {
    ...react,
    useState: (initial: unknown) => react.useState(
      typeof initial === 'object' && initial !== null && 'status' in initial && initial.status === 'loading'
        ? (fixture.view ? { status: 'loaded', view: fixture.view } : { status: fixture.status })
        : initial,
    ),
    // SSR is only the tree reader here; the test invokes the actual focus effect.
    useEffect: (run: Effect['run'], deps?: readonly unknown[]) => { fixture.effects.push({ run, deps }) },
  }
})
type SectionProps = { 'aria-label'?: string; ref?: { current: unknown } }
function attachDetailRef(type: unknown, props: SectionProps) {
  if (type !== 'section' || !props['aria-label']?.endsWith('の評価詳細') || !props.ref) return
  props.ref.current = {
    focus: fixture.detailFocus,
    scrollIntoView: fixture.detailScroll,
    getBoundingClientRect: () => ({ top: fixture.panelTop }),
    querySelector: (hash: string) => ['#sources', '#countercase'].includes(hash)
      ? { focus: fixture.fragmentFocus, scrollIntoView: fixture.fragmentScroll }
      : null,
  }
}
vi.mock('react/jsx-dev-runtime', async original => {
  const runtime = await original<typeof import('react/jsx-dev-runtime')>()
  return { ...runtime, jsxDEV: (...args: Parameters<typeof runtime.jsxDEV>) => {
    attachDetailRef(args[0], args[1] as SectionProps)
    return runtime.jsxDEV(...args)
  } }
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
      const selection = typeof props.to === 'object' ? new URLSearchParams(props.to.search).get('assessment') : null
      const link = selection
        ? `?assessment=${selection}`
        : typeof props.to === 'string' && /^\/opportunities\/(jp|us)$/.test(props.to) ? props.to : null
      if (link) {
        fixture.links.set(link, event => {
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
  const html = renderToStaticMarkup(createElement(TooltipProvider, null, createElement(RouterProvider, { router })))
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
  fixture.detailFocus.mockClear()
  fixture.detailScroll.mockClear()
  fixture.fragmentFocus.mockClear()
  fixture.fragmentScroll.mockClear()
  fixture.status = 'unpublished'
  fixture.view = null
  fixture.wide = true
  fixture.panelTop = 144
  vi.stubGlobal('window', { innerHeight: 700, matchMedia: () => ({ matches: fixture.wide }) })
  vi.stubGlobal('getComputedStyle', () => ({ scrollMarginTop: '64px' }))
  vi.stubGlobal('document', { getElementById: () => null })
})

afterEach(() => { vi.unstubAllGlobals() })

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

const report = {
  assessment_id: 'current', market: 'JP', currency: 'JPY', ticker: '5078', share_class: 'ordinary',
  as_of: '2026-12-09', quote_date: '2026-12-08', quote_price: '100', horizon_end: '2027-12-09',
  conclusion: 'undetermined', rationale: '設備投資後に残る現金で判断', countercase: '需要減少', revisit_when: '次回決算',
  report_context: { company_overview: '製造業', finance_and_growth: '保守が増収' },
  evidence: [{ label: '半期報告書', public_url: 'https://disclosure2dl.edinet-fsa.go.jp/searchdocument/pdf/S100Z7NE.pdf' }],
  scenarios: [], current_value_per_share: null, value_discount: null, value_upside: null,
} satisfies OpportunityView['items'][number]
const reportView = {
  schema_version: 1, status: 'ready', market: 'JP', generation: 'a'.repeat(64), published_at: '2026-12-09T12:00:00Z',
  items: [report, { ...report, assessment_id: 'next', ticker: '5079' }],
} satisfies OpportunityView

it.each([
  [144, true], [699, true], [700, false], [740, false],
])('focuses the wide report without scrolling only when its top %i is visible (%s)', async (top, visible) => {
  fixture.view = reportView
  fixture.panelTop = top
  const router = makeRouter('/opportunities/jp')
  try {
    mount(router)
    expect(click('?assessment=current', 0)).toBe(true)
    await vi.waitFor(() => expect(router.state.location.search).toBe('?assessment=current'))
    const html = mount(router)
    expect(html.indexOf('id="candidate-next"')).toBeLessThan(html.indexOf('href="#sources"'))
    expect(html).toMatch(/評価の根拠<\/h3><a[^>]*href="#countercase">反証へ/)
    if (visible) expect(fixture.detailFocus).toHaveBeenCalledExactlyOnceWith({ preventScroll: true })
    else expect(fixture.detailFocus).not.toHaveBeenCalled()
    expect(fixture.detailScroll).not.toHaveBeenCalled()

    await router.navigate(-1)
    mount(router)
    await router.navigate(1)
    mount(router)
    expect(fixture.detailFocus).toHaveBeenCalledTimes(visible ? 1 : 0)
    expect(fixture.detailScroll).not.toHaveBeenCalled()
  } finally { router.dispose() }
})

it('retains report pointer clicks, modified and cancelled links, narrow scroll, and direct fragments', async () => {
  fixture.view = reportView
  const router = makeRouter('/opportunities/jp')
  try {
    mount(router)
    for (const options of [{ altKey: true }, { ctrlKey: true }, { metaKey: true }, { shiftKey: true }, { button: 1 }]) {
      expect(click('?assessment=current', 0, options)).toBe(false)
      expect(router.state.location.search).toBe('')
    }
    expect(click('?assessment=current', 0, { defaultPrevented: true })).toBe(true)
    expect(router.state.location.search).toBe('')
    expect(click('?assessment=current', 1)).toBe(true)
    await vi.waitFor(() => expect(router.state.location.search).toBe('?assessment=current'))
    mount(router)
    expect(router.state.location.state).toBeNull()
    expect(fixture.detailFocus).not.toHaveBeenCalled()
    expect(fixture.detailScroll).not.toHaveBeenCalled()

    fixture.panelTop = 32
    expect(click('?assessment=next', 1)).toBe(true)
    await vi.waitFor(() => expect(router.state.location.search).toBe('?assessment=next'))
    mount(router)
    expect(fixture.detailFocus).toHaveBeenCalledExactlyOnceWith({ preventScroll: true })
    expect(fixture.detailScroll).toHaveBeenCalledExactlyOnceWith({ block: 'start' })

    fixture.wide = false
    expect(click('?assessment=current', 0)).toBe(true)
    await vi.waitFor(() => expect(router.state.location.search).toBe('?assessment=current'))
    mount(router)
    expect(fixture.detailFocus).toHaveBeenCalledTimes(2)
    expect(fixture.detailScroll).toHaveBeenCalledTimes(2)
  } finally { router.dispose() }

  const deep = makeRouter('/opportunities/jp?assessment=current#sources')
  try {
    fixture.wide = true
    const html = mount(deep)
    expect(html).toMatch(/id="sources" tabindex="-1">出典/)
    expect(fixture.detailFocus).toHaveBeenCalledTimes(2)
    expect(fixture.detailScroll).toHaveBeenCalledTimes(2)
    expect(fixture.fragmentFocus).toHaveBeenCalledExactlyOnceWith({ preventScroll: true })
    expect(fixture.fragmentScroll).toHaveBeenCalledExactlyOnceWith({ block: 'start' })
  } finally { deep.dispose() }
})
