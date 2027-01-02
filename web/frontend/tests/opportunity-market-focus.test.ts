import { createElement, Fragment, type ChangeEvent, type ComponentProps, type MouseEvent } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { createMemoryRouter, RouterProvider } from 'react-router'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'

import { ApiError, fetchJson, UnpublishedViewError } from '../src/api/client'
import type { OpportunityView } from '../src/api/types'

import { AppShell } from '../src/components/AppShell'
import { TooltipProvider } from '../src/components/ui/tooltip'
import { shouldStartAtTop } from '../src/lib/nav'
import { OpportunityPage } from '../src/pages/OpportunityPage'

type Effect = { run: () => unknown; deps?: readonly unknown[] }
const fixture = vi.hoisted(() => ({
  links: new Map<string, (event: MouseEvent<HTMLAnchorElement>) => void>(),
  editQuery: null as null | ((value: string) => void),
  toggleSupported: null as null | (() => void),
  inputDraft: null as null | { routeKey: string; value: string; exactTicker: boolean; supportedOnly: boolean },
  deferQuery: false,
  pendingQuery: null as null | (() => void),
  selection: null as { current: string | null } | null,
  selectionRefNext: false,
  effects: [] as Effect[],
  focus: vi.fn(),
  detailFocus: vi.fn(),
  detailScroll: vi.fn(),
  fragmentFocus: vi.fn(),
  fragmentScroll: vi.fn(),
  view: null as OpportunityView | null,
  wide: true,
  listMount: null as null | string,
  widthSubscription: null as null | ((change: () => void) => () => void),
  widthListeners: new Set<() => void>(),
  panelTop: 144,
  router: null as ReturnType<typeof createMemoryRouter> | null,
  status: 'unpublished',
  actualRead: false,
  readState: undefined as unknown,
  requestState: undefined as { lastPrimaryKey: string, retry: number } | undefined,
  pageRefIndex: -1,
  pageRefs: [] as { current: unknown }[],
  displayed: vi.fn(),
}))
vi.mock('react', async original => {
  const react = await original<typeof import('react')>()
  return {
    ...react,
    useRef: (initial: unknown) => {
      const ref = react.useRef(initial)
      if (fixture.actualRead && fixture.pageRefIndex >= 0 && fixture.pageRefIndex < 4) {
        const index = fixture.pageRefIndex++
        fixture.pageRefs[index] ??= ref
        return fixture.pageRefs[index]
      }
      if (!fixture.selectionRefNext) return ref
      fixture.selectionRefNext = false
      return fixture.selection ?? ref
    },
    useState: (initial: unknown) => {
      if (fixture.actualRead && typeof initial === 'object' && initial !== null && 'status' in initial && initial.status === 'loading') {
        fixture.readState ??= initial
        return [fixture.readState, (value: unknown) => { fixture.readState = typeof value === 'function' ? value(fixture.readState) : value }]
      }
      if (fixture.actualRead && typeof initial === 'object' && initial !== null && 'lastPrimaryKey' in initial && 'retry' in initial) {
        fixture.requestState ??= initial as NonNullable<typeof fixture.requestState>
        return [fixture.requestState, (value: NonNullable<typeof fixture.requestState> | ((previous: NonNullable<typeof fixture.requestState>) => NonNullable<typeof fixture.requestState>)) => {
          fixture.requestState = typeof value === 'function' ? value(fixture.requestState!) : value
        }]
      }
      if (initial === 'kept-report-list' || initial === 'deferred-report-list') {
        // Keep the pane's state across snapshots of this one router.
        const pair = react.useState(fixture.listMount ?? initial)
        fixture.listMount = pair[0]
        return pair
      }
      if (typeof initial === 'object' && initial !== null && 'routeKey' in initial && 'value' in initial) {
        const pair = react.useState(fixture.inputDraft ?? initial as NonNullable<typeof fixture.inputDraft>)
        fixture.inputDraft = pair[0]
        return [pair[0], (value: NonNullable<typeof fixture.inputDraft>) => {
          fixture.inputDraft = value
          pair[1](value)
        }]
      }
      return react.useState(
        typeof initial === 'object' && initial !== null && 'status' in initial && initial.status === 'loading'
          ? (fixture.view ? { status: 'loaded', view: fixture.view } : { status: fixture.status })
          : initial,
      )
    },
    useSyncExternalStore: (subscribe: (change: () => void) => () => void, read: () => unknown, server?: () => unknown) => {
      if (read.name === 'readReportWidth') {
        fixture.widthSubscription = subscribe
        // Only sample the real viewport store in the non-browser route fixture.
        return react.useSyncExternalStore(subscribe, read, read)
      }
      return react.useSyncExternalStore(subscribe, read, server)
    },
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
vi.mock('../src/api/client', async original => ({ ...await original<typeof import('../src/api/client')>(), fetchJson: vi.fn() }))
vi.mock('../src/components/ui/input', async original => {
  const real = await original<typeof import('../src/components/ui/input')>()
  return {
    ...real,
    Input: (props: ComponentProps<typeof real.Input>) => {
      if (props['aria-label'] === '銘柄コード・企業名・業種で検索') {
        fixture.editQuery = value => props.onChange?.({ currentTarget: { value } } as ChangeEvent<HTMLInputElement>)
      }
      return createElement(real.Input, props)
    },
  }
})
vi.mock('../src/components/ui/button', async original => {
  const real = await original<typeof import('../src/components/ui/button')>()
  return {
    ...real,
    Button: (props: ComponentProps<typeof real.Button>) => {
      if (props['aria-pressed'] !== undefined) {
        fixture.toggleSupported = () => props.onClick?.({} as MouseEvent<HTMLButtonElement>)
      }
      return createElement(real.Button, props)
    },
  }
})
vi.mock('react-router', async original => {
  const router = await original<typeof import('react-router')>()
  // The real helper delegates to useNavigate, which requires a client layout
  // effect. The fixture keeps a real memory history but supplies that dispatch.
  const dispatch: typeof router.useLinkClickHandler = (to, options) => event => {
    if (event.button !== 0 || event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return
    event.preventDefault()
    void fixture.router!.navigate(to, { state: options?.state, replace: options?.replace })
  }
  return {
    ...router,
    useOutletContext: () => {
      fixture.selectionRefNext = fixture.selection !== null
      if (fixture.actualRead) { fixture.pageRefIndex = 0; return fixture.displayed }
      return router.useOutletContext()
    },
    useLinkClickHandler: dispatch,
    useSearchParams: (initial?: Parameters<typeof router.useSearchParams>[0]): ReturnType<typeof router.useSearchParams> => {
      const [params] = router.useSearchParams(initial)
      return [params, (next, options) => {
        const resolved = typeof next === 'function' ? next(params) : next
        const navigate = () => { void fixture.router!.navigate({ search: router.createSearchParams(resolved).toString() }, options) }
        if (fixture.deferQuery) fixture.pendingQuery = navigate
        else navigate()
      }]
    },
    Link: (props: ComponentProps<typeof router.Link>) => {
      const isPrimaryAssessment = Array.isArray(props.children) && props.children.includes('調査')
      const replace = isPrimaryAssessment && props.to === router.createPath(fixture.router!.state.location) ? true : undefined
      const ordinaryClick = dispatch(props.to, { state: props.state, replace })
      const selection = typeof props.to === 'object' ? new URLSearchParams(props.to.search).get('assessment') : null
      const link = isPrimaryAssessment ? 'primary-assessment' : props.children === '一覧に戻る' ? 'detail-return'
        : selection ? `?assessment=${selection}`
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

function mount(router: ReturnType<typeof createMemoryRouter>, runFocus = true) {
  fixture.router = router
  fixture.links.clear()
  fixture.editQuery = null
  fixture.toggleSupported = null
  fixture.effects.length = 0
  const html = renderToStaticMarkup(createElement(TooltipProvider, null, createElement(RouterProvider, { router })))
  const path = router.state.location.pathname
  const focusEffect = fixture.effects.find(({ deps }) => (
    deps?.length === 5 && (deps?.[0] as { pathname?: string } | undefined)?.pathname === path &&
      deps?.[1] === router.state.historyAction
  ))
  if (!focusEffect) throw new Error('Missing market navigation effect')
  if (runFocus) focusEffect.run()
  return html
}
function makeRouter(path: string, withPrimaryTab = false) {
  fixture.listMount = null
  fixture.inputDraft = null
  fixture.widthSubscription = null
  fixture.widthListeners.clear()
  const page = createElement(OpportunityPage)
  const element = withPrimaryTab ? createElement(Fragment, null, createElement(AppShell), page) : page
  return createMemoryRouter([{ path: '/opportunities/:market', element }], { initialEntries: [path] })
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
  fixture.selection = null
  fixture.deferQuery = false
  fixture.pendingQuery = null
  fixture.selectionRefNext = false
  fixture.status = 'unpublished'
  fixture.actualRead = false
  fixture.readState = undefined
  fixture.requestState = undefined
  fixture.pageRefIndex = -1
  fixture.pageRefs = []
  fixture.displayed.mockClear()
  vi.mocked(fetchJson).mockReset()
  fixture.view = null
  fixture.wide = true
  fixture.panelTop = 144
  vi.stubGlobal('window', { innerHeight: 700, matchMedia: () => ({
    matches: fixture.wide,
    addEventListener: (_name: string, listener: () => void) => fixture.widthListeners.add(listener),
    removeEventListener: (_name: string, listener: () => void) => fixture.widthListeners.delete(listener),
  }) })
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

it('starts the newest list on primary assessment reselect but restores the report on return', async () => {
  const base = '/opportunities/jp'
  const oldId = 'current'
  const selection = '?assessment=' + oldId
  const oldCard = vi.fn()
  fixture.view = { ...reportView, items: [report, { ...report, assessment_id: 'newer', as_of: '2026-12-22' }] }
  fixture.wide = false
  fixture.selection = { current: oldId }
  vi.stubGlobal('document', { getElementById: (id: string) => id === 'candidate-' + oldId ? { focus: oldCard } : null })
  const router = makeRouter(base + selection + '#countercase', true)
  const startsAtTop = () => shouldStartAtTop(base, router.state.location, router.state.historyAction)
  try {
    expect(mount(router)).toContain('id="countercase"')
    expect(click('primary-assessment', 1)).toBe(true)
    await vi.waitFor(() => expect(router.state.location.search).toBe(''))
    expect(router.state.historyAction).toBe('PUSH')
    expect(startsAtTop()).toBe(true)
    const list = mount(router)
    expect(list.indexOf('id="candidate-newer"')).toBeLessThan(list.indexOf('id="candidate-current"'))
    expect(oldCard).not.toHaveBeenCalled()
    expect(fixture.focus).not.toHaveBeenCalled()

    expect(click('primary-assessment', 0)).toBe(true)
    await vi.waitFor(() => expect(router.state.historyAction).toBe('REPLACE'))
    expect(startsAtTop()).toBe(true)
    mount(router)

    expect(click(selection, 1)).toBe(true)
    await vi.waitFor(() => expect(router.state.location.search).toBe(selection))
    mount(router)
    await router.navigate(-1)
    expect(startsAtTop()).toBe(false)
    mount(router)
    expect(oldCard).toHaveBeenCalledTimes(1)

    await router.navigate(-1)
    expect(router.state.location.hash).toBe('#countercase')
    mount(router)
    expect(click('detail-return', 1)).toBe(true)
    await vi.waitFor(() => expect(router.state.location.search).toBe(''))
    expect(startsAtTop()).toBe(false)
    mount(router)
    expect(oldCard).toHaveBeenCalledTimes(2)
  } finally { router.dispose() }
})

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

it('does not mount a hidden list for a cold narrow direct report, but keeps it once shown', async () => {
  fixture.view = { ...reportView, items: [report, ...Array.from({ length: 38 }, (_, i) => ({ ...report, assessment_id: 'row-' + i }))] }
  fixture.wide = false
  const router = makeRouter('/opportunities/jp?assessment=current#countercase')
  const listCount = (html: string) => (html.match(/id="candidate-/g) ?? []).length
  try {
    const direct = mount(router)
    expect(listCount(direct)).toBe(0)
    expect(direct).toContain('>一覧に戻る</a>')
    expect(direct).toContain('id="countercase"')
    expect(fixture.fragmentFocus).toHaveBeenCalledExactlyOnceWith({ preventScroll: true })
    expect(fixture.fragmentScroll).toHaveBeenCalledExactlyOnceWith({ block: 'start' })
    const notified = vi.fn()
    const stop = fixture.widthSubscription!(notified)
    fixture.wide = true
    fixture.widthListeners.forEach(change => change())
    expect(notified).toHaveBeenCalledOnce()
    expect(listCount(mount(router, false))).toBe(39)
    stop()
    expect(fixture.widthListeners.size).toBe(0)
    fixture.wide = false
    const narrowed = mount(router, false)
    expect(listCount(narrowed)).toBe(39)
    expect(narrowed).toContain('class="hidden min-w-0 md:block"')
    expect(fixture.fragmentFocus).toHaveBeenCalledOnce()
    expect(fixture.fragmentScroll).toHaveBeenCalledOnce()
  } finally { router.dispose() }
})

it('retains normal narrow list visits, shows the list on return from a cold detail, and preserves POP', async () => {
  fixture.view = reportView
  fixture.wide = false
  const consecutive = makeRouter('/opportunities/jp')
  try {
    expect(mount(consecutive)).toContain('id="candidate-current"')
    expect(click('?assessment=current', 1)).toBe(true)
    await vi.waitFor(() => expect(consecutive.state.location.search).toBe('?assessment=current'))
    expect(mount(consecutive)).toContain('id="candidate-current"')
    expect(fixture.widthSubscription).toBeNull()
    await consecutive.navigate(-1)
    expect(mount(consecutive)).toContain('id="candidate-current"')
  } finally { consecutive.dispose() }

  const cold = makeRouter('/opportunities/jp?assessment=current#sources')
  try {
    expect(mount(cold)).not.toContain('id="candidate-current"')
    await cold.navigate('/opportunities/jp')
    expect(mount(cold)).toContain('id="candidate-current"')
    await cold.navigate(-1)
    expect(cold.state.location.hash).toBe('#sources')
    expect(mount(cold)).toContain('id="candidate-current"')
  } finally { cold.dispose() }
})

it('keeps a retired lab assessment unavailable without showing unrelated companies or selecting a replacement', () => {
  fixture.view = { ...reportView, items: [report, { ...report, ticker: '5079', company_name: '別会社5078', assessment_id: 'other' }] }
  const router = makeRouter('/opportunities/jp?ticker=5078&assessment=retired')
  try {
    const html = mount(router)
    expect(html).toContain('この評価は現在公開されていません。')
    expect(html).toContain('公開レポート · 1/2件')
    expect(html).toContain('id="candidate-current"')
    expect(html).not.toContain('id="candidate-other"')
    expect(html).not.toContain('の評価詳細')
    expect(router.state.location.search).toBe('?ticker=5078&assessment=retired')
  } finally { router.dispose() }
})

it('finds the exact holding security without guessing a similar report and retains its search on detail return', async () => {
  const same = { ...report, assessment_id: 'newest', as_of: '2026-12-22', company_name: 'ＷＤＢココ株式会社' }
  const older = { ...report, company_name: same.company_name }
  const unrelated = { ...report, assessment_id: 'other', ticker: '5079', company_name: '5078より別の会社' }
  fixture.view = { ...reportView, items: [older, unrelated, same] }
  fixture.wide = false
  const router = makeRouter('/opportunities/jp?ticker=5078')
  try {
    const list = mount(router)
    expect(list).toContain('公開レポート · 2/3件')
    expect(list).toContain('value="5078"')
    expect(list).not.toContain('id="candidate-other"')
    expect(list.indexOf('id="candidate-newest"')).toBeLessThan(list.indexOf('id="candidate-current"'))
    expect(click('?assessment=newest', 1)).toBe(true)
    await vi.waitFor(() => expect(router.state.location.search).toBe('?ticker=5078&assessment=newest'))
    const detail = mount(router)
    expect(detail).toContain('の評価詳細')
    expect(detail).toContain('class="hidden min-w-0 md:block"')
    expect(click('detail-return', 1)).toBe(true)
    await vi.waitFor(() => expect(router.state.location.search).toBe('?ticker=5078'))
    expect(mount(router)).toContain('公開レポート · 2/3件')
    await router.navigate(-1)
    expect(mount(router)).toContain('の評価詳細')
    expect(router.state.location.search).toBe('?ticker=5078&assessment=newest')
  } finally { router.dispose() }
})

it('keeps empty exact-code results honest, edits Unicode search locally and resets it on market change', async () => {
  fixture.view = { ...reportView, items: [
    { ...report, company_name: 'ＷＤＢココ株式会社', sector: 'サービス業' },
    { ...report, assessment_id: 'other', ticker: '5079', company_name: '別会社（5077）', sector: '医薬品' },
  ] }
  const router = makeRouter('/opportunities/jp?ticker=5077')
  try {
    const empty = mount(router)
    expect(empty).toContain('公開レポート · 0/2件')
    expect(empty).toContain('該当する公開レポートはありません。')
    expect(empty).not.toContain('id="candidate-')
    const readDeps = fixture.effects.find(effect => effect.deps?.length === 4)?.deps
    expect(readDeps).toBeDefined()
    fixture.editQuery!('wdb')
    await vi.waitFor(() => expect(router.state.location.search).toBe('?q=wdb'))
    const result = mount(router)
    expect(result).toContain('公開レポート · 1/2件')
    expect(result).toContain('id="candidate-current"')
    expect(result).not.toContain('id="candidate-other"')
    expect(fixture.effects.find(effect => effect.deps?.length === 4)?.deps).toEqual(readDeps)
    expect(router.state.historyAction).toBe('REPLACE')
    fixture.editQuery!('医薬品')
    await vi.waitFor(() => expect(new URLSearchParams(router.state.location.search).get('q')).toBe('医薬品'))
    const industry = mount(router)
    expect(industry).toContain('公開レポート · 1/2件')
    expect(industry).toContain('id="candidate-other"')
    expect(industry).not.toContain('id="candidate-current"')
    expect(fixture.effects.find(effect => effect.deps?.length === 4)?.deps).toEqual(readDeps)
    fixture.editQuery!('５０７')
    await vi.waitFor(() => expect(new URLSearchParams(router.state.location.search).get('q')).toBe('５０７'))
    expect(mount(router)).toContain('公開レポート · 2件')
    fixture.editQuery!('')
    await vi.waitFor(() => expect(router.state.location.search).toBe(''))
    expect(mount(router)).toContain('公開レポート · 2件')
    fixture.editQuery!('ココ')
    await vi.waitFor(() => expect(new URLSearchParams(router.state.location.search).get('q')).toBe('ココ'))
    expect(mount(router)).toContain('id="candidate-current"')
    expect(click('/opportunities/us', 0)).toBe(true)
    await vi.waitFor(() => expect(router.state.location.pathname).toBe('/opportunities/us'))
    expect(router.state.location.search).toBe('')
  } finally { router.dispose() }
})

it('filtering the wide list does not refocus a separately selected report or alter its deep link', async () => {
  fixture.view = { ...reportView, items: reportView.items.map(item => item.assessment_id === 'next' ? { ...item, conclusion: 'supported' } : item) }
  fixture.wide = true
  const router = makeRouter('/opportunities/jp?assessment=current')
  try {
    expect(mount(router)).toContain('の評価詳細')
    fixture.detailFocus.mockClear()
    fixture.detailScroll.mockClear()
    fixture.panelTop = 32
    fixture.editQuery!('5079')
    await vi.waitFor(() => expect(router.state.location.search).toBe('?assessment=current&q=5079'))
    const wide = mount(router)
    expect(wide).toContain('id="candidate-next"')
    expect(wide).not.toContain('id="candidate-current"')
    expect(wide).toContain('の評価詳細')
    expect(fixture.detailFocus).not.toHaveBeenCalled()
    expect(fixture.detailScroll).not.toHaveBeenCalled()
    fixture.toggleSupported!()
    await vi.waitFor(() => expect(new URLSearchParams(router.state.location.search).get('conclusion')).toBe('supported'))
    const supportedOnly = mount(router)
    expect(supportedOnly).toContain('id="candidate-next"')
    expect(supportedOnly).toContain('5078、普通株の評価詳細')
    expect(fixture.detailFocus).not.toHaveBeenCalled()
    expect(fixture.detailScroll).not.toHaveBeenCalled()
    expect(click('?assessment=next', 0)).toBe(true)
    await vi.waitFor(() => expect(router.state.location.search).toBe('?q=5079&conclusion=supported&assessment=next'))
    expect(mount(router)).toContain('id="candidate-next"')
  } finally { router.dispose() }
})

it('preserves urgent IME input until the URL transition resolves and restores external history queries', async () => {
  fixture.view = { ...reportView, items: [
    { ...report, company_name: 'ＷＤＢココ株式会社' },
    { ...report, assessment_id: 'other', ticker: '5079' },
  ] }
  fixture.deferQuery = true
  const router = makeRouter('/opportunities/jp?ticker=5078')
  try {
    expect(mount(router)).toContain('value="5078"')
    fixture.editQuery!('Ｗ')
    expect(router.state.location.search).toBe('?ticker=5078')
    expect(mount(router)).toContain('value="Ｗ"')
    fixture.editQuery!('ＷＤＢ')
    expect(mount(router)).toContain('value="ＷＤＢ"')
    fixture.pendingQuery!()
    await vi.waitFor(() => expect(new URLSearchParams(router.state.location.search).get('q')).toBe('ＷＤＢ'))
    const settled = mount(router)
    expect(settled).toContain('value="ＷＤＢ"')
    expect(settled).toContain('id="candidate-current"')
    expect(settled).not.toContain('id="candidate-other"')
    await router.navigate('/opportunities/jp?ticker=5079')
    expect(mount(router)).toContain('value="5079"')
    await router.navigate(-1)
    expect(mount(router)).toContain('value="ＷＤＢ"')
  } finally { router.dispose() }
})

it('filters by reviewed support without promoting numerical discounts, preserves search and exact report navigation', async () => {
  const supported = { ...report, assessment_id: 'support', company_name: '調査会社', conclusion: 'supported' as const }
  const held = { ...report, assessment_id: 'held', ticker: '5078', company_name: '調査会社', conclusion: 'undetermined' as const, value_discount: '0.9' }
  const rejected = { ...report, assessment_id: 'rejected', ticker: '5079', company_name: '調査先別会社', conclusion: 'not_supported' as const, value_discount: '0.99' }
  fixture.view = { ...reportView, items: [held, rejected, supported] }
  fixture.wide = false
  const router = makeRouter('/opportunities/jp?q=会社')
  try {
    expect(mount(router)).toContain('公開レポート · 3件')
    expect(mount(router)).toContain('aria-pressed="false"')
    fixture.toggleSupported!()
    await vi.waitFor(() => expect(new URLSearchParams(router.state.location.search).get('conclusion')).toBe('supported'))
    expect(new URLSearchParams(router.state.location.search).get('q')).toBe('会社')
    const filtered = mount(router)
    expect(filtered).toContain('aria-pressed="true"')
    expect(filtered).toContain('公開レポート · 1/3件')
    expect(filtered).toContain('id="candidate-support"')
    expect(filtered).not.toMatch(/id="candidate-(held|rejected)"/)
    const readDeps = fixture.effects.find(effect => effect.deps?.length === 4)?.deps
    expect(click('?assessment=support', 1)).toBe(true)
    await vi.waitFor(() => expect(new URLSearchParams(router.state.location.search).get('assessment')).toBe('support'))
    expect(mount(router)).toContain('の評価詳細')
    expect(click('detail-return', 1)).toBe(true)
    await vi.waitFor(() => expect(new URLSearchParams(router.state.location.search).get('assessment')).toBeNull())
    expect(mount(router)).toContain('aria-pressed="true"')
    await router.navigate(-1)
    expect(mount(router)).toContain('の評価詳細')
    expect(fixture.effects.find(effect => effect.deps?.length === 4)?.deps).toEqual(readDeps)
    // A holding/execution link asks about this security, not only the already supported records.
    await router.navigate('/opportunities/jp?ticker=5078')
    const exact = mount(router)
    expect(exact).toContain('aria-pressed="false"')
    expect(exact).toContain('公開レポート · 2/3件')
    expect(exact).toContain('id="candidate-held"')
    expect(exact).toContain('id="candidate-support"')
    expect(exact).not.toContain('id="candidate-rejected"')
    fixture.toggleSupported!()
    await vi.waitFor(() => expect(new URLSearchParams(router.state.location.search).get('conclusion')).toBe('supported'))
    expect(new URLSearchParams(router.state.location.search).get('ticker')).toBe('5078')
    expect(mount(router)).not.toContain('id="candidate-held"')
    fixture.toggleSupported!()
    await vi.waitFor(() => expect(router.state.location.search).toBe('?ticker=5078'))
    expect(mount(router)).toContain('id="candidate-held"')
    fixture.editQuery!('5079')
    await vi.waitFor(() => expect(router.state.location.search).toBe('?q=5079'))
    mount(router)
    fixture.toggleSupported!()
    await vi.waitFor(() => expect(new URLSearchParams(router.state.location.search).get('conclusion')).toBe('supported'))
    expect(mount(router)).toContain('支持は0件。「支持のみ」を外すと1件表示されます。')
    expect(click('/opportunities/us', 1)).toBe(true)
    await vi.waitFor(() => expect(router.state.location.pathname).toBe('/opportunities/us'))
    expect(router.state.location.search).toBe('')
    await router.navigate(-1)
    expect(mount(router)).toContain('aria-pressed="true"')
    expect(new URLSearchParams(router.state.location.search).get('q')).toBe('5079')
  } finally { router.dispose() }
})

it('keeps pending text and decision filter edits together before the URL transition settles', async () => {
  fixture.view = { ...reportView, items: [{ ...report, conclusion: 'supported', company_name: 'ＷＤＢココ株式会社' }] }
  fixture.deferQuery = true
  const router = makeRouter('/opportunities/jp?ticker=5078')
  try {
    mount(router)
    fixture.editQuery!('Ｗ')
    expect(mount(router)).toContain('value="Ｗ"')
    fixture.toggleSupported!()
    expect(router.state.location.search).toBe('?ticker=5078')
    expect(mount(router)).toContain('aria-pressed="true"')
    fixture.editQuery!('ＷＤＢ')
    expect(mount(router)).toContain('value="ＷＤＢ"')
    fixture.pendingQuery!()
    await vi.waitFor(() => expect(new URLSearchParams(router.state.location.search).get('q')).toBe('ＷＤＢ'))
    const settled = mount(router)
    expect(new URLSearchParams(router.state.location.search).get('conclusion')).toBe('supported')
    expect(new URLSearchParams(router.state.location.search).has('ticker')).toBe(false)
    expect(settled).toContain('aria-pressed="true"')
    expect(settled).toContain('id="candidate-current"')
  } finally { router.dispose() }
})


it('distinguishes excluded published reports from no search match without changing the selected detail', async () => {
  const sameTicker = { ...report, assessment_id: 'alternate', share_class: 'common' }
  const supported = { ...report, assessment_id: 'support', ticker: '5079', conclusion: 'supported' as const }
  fixture.view = { ...reportView, items: [report, sameTicker, supported] }
  const router = makeRouter('/opportunities/jp?ticker=5078&conclusion=supported&assessment=current')
  try {
    const filtered = mount(router)
    expect(filtered).toContain('公開レポート · 0/3件')
    expect(filtered).toContain('支持は0件。「支持のみ」を外すと2件表示されます。')
    expect(filtered).not.toContain('該当する公開レポートはありません。')
    expect(filtered).toContain('5078、普通株（ordinary）の評価詳細')
    expect(filtered).not.toContain('id="candidate-current"')
    fixture.toggleSupported!()
    await vi.waitFor(() => expect(router.state.location.search).toBe('?assessment=current&ticker=5078'))
    const restored = mount(router)
    expect(restored).toContain('公開レポート · 2/3件')
    expect(restored).toContain('id="candidate-current"')
    expect(restored).toContain('id="candidate-alternate"')
    expect(restored).not.toContain('支持は0件。')
    await router.navigate('/opportunities/jp?ticker=5077&conclusion=supported&assessment=current')
    const missing = mount(router)
    expect(missing).toContain('該当する公開レポートはありません。')
    expect(missing).not.toContain('支持は0件。')
    expect(missing).toContain('5078、普通株（ordinary）の評価詳細')
  } finally { router.dispose() }
})

// Retain mounted hook state across static renders and run actual read effects
// only when their dependencies change, just as React does on this route.
function actualReadRenderer(router: ReturnType<typeof createMemoryRouter>) {
  const active = new Map<number, { deps?: readonly unknown[]; cleanup?: () => void }>()
  return {
    render() {
      fixture.pageRefIndex = -1
      const html = mount(router)
      for (const [index, effect] of fixture.effects.entries()) {
        if (!effect.deps || effect.deps[0] !== 'jp' && effect.deps[0] !== fixture.displayed) continue
        const previous = active.get(index)
        if (previous?.deps?.length === effect.deps.length && effect.deps.every((value, i) => Object.is(value, previous.deps![i]))) continue
        previous?.cleanup?.()
        const cleanup = effect.run()
        active.set(index, { deps: effect.deps, cleanup: typeof cleanup === 'function' ? cleanup as () => void : undefined })
      }
      return html
    },
    dispose() { for (const effect of active.values()) effect.cleanup?.(); router.dispose() },
  }
}

it('refreshes the current market once on explicit primary tab reselect, retaining A until validated B', async () => {
  fixture.actualRead = true
  const base = '/opportunities/jp'
  const a = { ...reportView, items: [report] }
  const b = { ...reportView, generation: 'b'.repeat(64), published_at: '2026-12-22T12:00:00Z', items: [...a.items, { ...report, assessment_id: 'newer', as_of: '2026-12-22' }] }
  let resolve!: (value: OpportunityView) => void
  vi.mocked(fetchJson).mockResolvedValueOnce(a).mockReturnValueOnce(new Promise(finish => { resolve = finish }))
  const router = makeRouter(base + '?assessment=current', true)
  const page = actualReadRenderer(router)
  try {
    page.render()
    await vi.waitFor(() => expect(fixture.displayed).toHaveBeenLastCalledWith({ source: 'JP', dates: { JP: { dateTime: a.published_at } } }))
    expect(page.render()).toContain('id="candidate-current"')
    expect(fetchJson).toHaveBeenCalledTimes(1)
    expect(click('primary-assessment', 1)).toBe(true)
    await vi.waitFor(() => expect(router.state.location.search).toBe(''))
    page.render()
    page.render()
    expect(fetchJson).toHaveBeenCalledTimes(2)
    const pending = page.render()
    expect(pending).toContain('id="candidate-current"')
    expect(pending).not.toContain('id="candidate-newer"')
    expect(fixture.displayed).toHaveBeenLastCalledWith({ source: 'JP', dates: { JP: { dateTime: a.published_at } } })
    resolve(b)
    await vi.waitFor(() => expect(fixture.displayed).toHaveBeenLastCalledWith({ source: 'JP', dates: { JP: { dateTime: b.published_at } } }))
    const current = page.render()
    expect(current.indexOf('id="candidate-newer"')).toBeLessThan(current.indexOf('id="candidate-current"'))
    expect(fetchJson).toHaveBeenCalledTimes(2)
    await router.navigate(-1)
    expect(page.render()).toContain('id="countercase"')
    await router.navigate(1)
    page.render()
    fixture.editQuery?.('5078')
    await vi.waitFor(() => expect(router.state.location.search).toContain('q=5078'))
    page.render()
    expect(fetchJson).toHaveBeenCalledTimes(2)
  } finally { page.dispose() }
})

it.each(['network', 'unpublished', 'unauthorized'] as const)('preserves only permitted prior publication after refresh failure (%s)', async kind => {
  fixture.actualRead = true
  const previous = { ...reportView, items: [report] }
  vi.mocked(fetchJson).mockResolvedValueOnce(previous).mockRejectedValueOnce(
    kind === 'network' ? new ApiError(503, 'fixture') :
      kind === 'unpublished' ? new UnpublishedViewError(404, 'fixture') : new ApiError(401, 'fixture'),
  )
  const router = makeRouter('/opportunities/jp', true)
  const page = actualReadRenderer(router)
  try {
    page.render()
    await vi.waitFor(() => expect(fixture.displayed).toHaveBeenLastCalledWith({ source: 'JP', dates: { JP: { dateTime: previous.published_at } } }))
    page.render()
    click('primary-assessment', 0)
    await vi.waitFor(() => expect(router.state.historyAction).toBe('REPLACE'))
    page.render()
    page.render()
    await vi.waitFor(() => expect(page.render()).toContain(kind === 'network' ? '更新できません。前回の表示です。' :
      kind === 'unpublished' ? 'この市場の評価は未公開です。' : '認証が必要です。'))
    const html = page.render()
    if (kind === 'network') {
      expect(html).toContain('id="candidate-current"')
      expect(fixture.displayed).toHaveBeenLastCalledWith({ source: 'JP', dates: { JP: { dateTime: previous.published_at } } })
    } else {
      expect(html).not.toContain('id="candidate-current"')
      expect(fixture.displayed).toHaveBeenLastCalledWith({ source: 'JP', dates: { JP: kind === 'unpublished' ? 'unpublished' : 'error' } })
    }
    expect(fetchJson).toHaveBeenCalledTimes(2)
    const recovered = { ...reportView, generation: 'b'.repeat(64), published_at: '2026-12-22T12:00:00Z', items: [{ ...report, assessment_id: 'recovered' }] }
    vi.mocked(fetchJson).mockResolvedValueOnce(recovered)
    const before = router.state.location.key
    click('primary-assessment', 0)
    await vi.waitFor(() => expect(router.state.location.key).not.toBe(before))
    page.render()
    page.render()
    await vi.waitFor(() => expect(fixture.displayed).toHaveBeenLastCalledWith({ source: 'JP', dates: { JP: { dateTime: recovered.published_at } } }))
    expect(page.render()).toContain('id="candidate-recovered"')
    expect(fetchJson).toHaveBeenCalledTimes(3)
  } finally { page.dispose() }
})

it('does not let an aborted earlier reselect replace the newer generation and clock', async () => {
  fixture.actualRead = true
  const a = { ...reportView, items: [report] }
  const b = { ...reportView, generation: 'b'.repeat(64), published_at: '2026-12-22T10:00:00Z', items: [{ ...report, assessment_id: 'old-response' }] }
  const c = { ...reportView, generation: 'c'.repeat(64), published_at: '2026-12-22T12:00:00Z', items: [{ ...report, assessment_id: 'new-response' }] }
  let resolveB!: (value: OpportunityView) => void
  let resolveC!: (value: OpportunityView) => void
  vi.mocked(fetchJson).mockResolvedValueOnce(a)
    .mockReturnValueOnce(new Promise(finish => { resolveB = finish }))
    .mockReturnValueOnce(new Promise(finish => { resolveC = finish }))
  const router = makeRouter('/opportunities/jp', true)
  const page = actualReadRenderer(router)
  const reselect = async () => {
    const before = router.state.location.key
    click('primary-assessment', 0)
    await vi.waitFor(() => expect(router.state.location.key).not.toBe(before))
    page.render()
    page.render()
  }
  try {
    page.render()
    await vi.waitFor(() => expect(fixture.displayed).toHaveBeenLastCalledWith({ source: 'JP', dates: { JP: { dateTime: a.published_at } } }))
    page.render()
    await reselect()
    const oldSignal = vi.mocked(fetchJson).mock.calls[1][1]?.signal
    await reselect()
    expect(fetchJson).toHaveBeenCalledTimes(3)
    expect(oldSignal?.aborted).toBe(true)
    resolveC(c)
    await vi.waitFor(() => expect(fixture.displayed).toHaveBeenLastCalledWith({ source: 'JP', dates: { JP: { dateTime: c.published_at } } }))
    resolveB(b)
    await Promise.resolve()
    await Promise.resolve()
    const html = page.render()
    expect(html).toContain('id="candidate-new-response"')
    expect(html).not.toContain('id="candidate-old-response"')
    expect(fixture.displayed).toHaveBeenLastCalledWith({ source: 'JP', dates: { JP: { dateTime: c.published_at } } })
    expect(fetchJson).toHaveBeenCalledTimes(3)
  } finally { page.dispose() }
})
