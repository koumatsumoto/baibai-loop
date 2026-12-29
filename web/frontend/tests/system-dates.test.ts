import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { afterEach, expect, it, vi } from 'vitest'

import { readSystemDateSource, type DisplayedDates, type SystemDates } from '../src/api/system-dates'
import type { DashboardView } from '../src/api/types'
import { SystemInfo } from '../src/components/AppShell'
import { ACTIONS_URL } from '../src/lib/nav'

const pricedHolding = {
  ticker: '2331', company_name: null, sector: 'サービス業', quantity: 100, deployed_cost_yen: 100_000,
  market_price_yen: '1200', market_price_as_of: '2026-12-10', market_value_yen: 120_000,
  unrealized_pnl_yen: 20_000, unrealized_pnl_pct: 20,
} satisfies DashboardView['holdings'][number]
const dashboard = {
  generated_at: '2026-12-11T15:44:00.123456Z', ledger_as_of: '2026-12-02T00:00:00+09:00',
  ledger_exists: true, ledger_error: null, valuation_error: null, holding_quantity_unresolved: false,
  valuation_as_of: '2026-12-10', holdings: [pricedHolding], reservations: [], warnings: [], executions: [],
  total_capital_yen: 120_000, holdings_market_value_yen: 120_000, available_cash_yen: 0, reserved_cash_yen: 0,
  deployed_cost_yen: 100_000, realized_gross_pnl_yen: 0, unrealized_pnl_yen: 20_000, unrealized_pnl_pct: 20,
  cash_pct: 0, reserved_pct: 0, deployed_pct: 83.3,
} satisfies DashboardView
const publication = { schema_version: 1, generation: 'd'.repeat(64) }
const jp = { ...publication, market: 'JP', published_at: '2026-12-12T04:06:00Z', status: 'empty', items: [] }
const assessment = {
  assessment_id: 'synthetic', ticker: 'XXXX', share_class: 'common', market: 'US', currency: 'USD',
  as_of: '2026-12-11', quote_date: '2026-12-10', horizon_end: '2027-12-11', quote_price: '100',
  conclusion: 'undetermined', rationale: '立論', countercase: '反証', revisit_when: '次回開示',
  evidence: [], scenarios: [], value_upside: null,
}
const us = { ...publication, market: 'US', published_at: '2026-12-11T16:10:00-05:00', status: 'ready', items: [assessment] }

function startAll(update: (dates: SystemDates) => void, active?: DisplayedDates['source']) {
  const feeds = ['dashboard', 'JP', 'US'] as const
  const cancels = feeds.filter(source => source !== active).map(source => readSystemDateSource(source, update))
  return () => cancels.forEach(cancel => cancel())
}

function start(assets: Response, japan: Response, america: Response) {
  const fetch = vi.fn().mockResolvedValueOnce(assets).mockResolvedValueOnce(japan).mockResolvedValueOnce(america)
  vi.stubGlobal('fetch', fetch)
  vi.stubGlobal('localStorage', { getItem: () => null })
  const dates: SystemDates = {}
  const update = vi.fn((patch: SystemDates) => { Object.assign(dates, patch) })
  const cancel = startAll(update)
  const render = () => renderToStaticMarkup(createElement(SystemInfo, { dates }))
  return { fetch, dates, update, cancel, render }
}

afterEach(() => vi.unstubAllGlobals())

it.each([
  ['dashboard', { generated: { dateTime: '2026-12-10T15:44:00Z' }, ledger: 'missing', valuation: { dateTime: '2026-12-09' } }, '/api/dashboard'],
  ['JP', { JP: { dateTime: '2026-12-11T04:06:00Z' } }, '/api/opportunities/jp'],
  ['US', { US: { dateTime: '2026-12-10T16:10:00-05:00' } }, '/api/opportunities/us'],
] as const)('keeps the displayed %s dates after a new publication, reading only the other feeds', async (source, displayed, active) => {
  const latest = { '/api/dashboard': dashboard, '/api/opportunities/jp': jp, '/api/opportunities/us': us }
  const fetch = vi.fn(async (path: keyof typeof latest) => Response.json(latest[path]))
  vi.stubGlobal('fetch', fetch)
  vi.stubGlobal('localStorage', { getItem: () => null })
  const dates: SystemDates = { ...displayed }
  const cancel = startAll(patch => { Object.assign(dates, patch) }, source)
  expect(fetch.mock.calls.map(([path]) => path)).toEqual(Object.keys(latest).filter(path => path !== active))
  await vi.waitFor(() => expect(dates).toMatchObject({
    generated: { dateTime: dashboard.generated_at }, ledger: { dateTime: dashboard.ledger_as_of },
    valuation: { dateTime: dashboard.valuation_as_of }, JP: { dateTime: jp.published_at }, US: { dateTime: us.published_at },
    ...displayed,
  }))
  cancel()
})

it('keeps the five independent clocks in settings and does not use a quote or a run time for publication', async () => {
  const { render, update, fetch } = start(Response.json(dashboard), Response.json(jp), Response.json(us))
  expect(fetch.mock.calls.map(([path]) => path)).toEqual(['/api/dashboard', '/api/opportunities/jp', '/api/opportunities/us'])
  const pending = render()
  expect(pending).toContain('<h2 class="type-heading">システム情報</h2>')
  expect(pending).toContain('<dl aria-live="polite" class="mt-2 grid gap-2 type-meta">')
  expect(pending.match(/aria-hidden="true">—<\/span>/g)).toHaveLength(5)
  expect(pending.match(/role="status"/g)).toHaveLength(1)
  expect(pending).not.toMatch(/読込中|読み込んでいます/)
  await vi.waitFor(() => expect(update).toHaveBeenCalledTimes(3))
  const html = render()
  const text = html.replace(/<[^>]*>/g, '')
  expect(text).toContain('資産データ生成2026-12-12 00:44 JST')
  expect(text).toContain('台帳最終記録2026-12-02 00:00 JST')
  expect(text).toContain('保有株の価格基準2026-12-10一覧公開 · 日本株2026-12-12 13:06 JST')
  expect(text).toContain('一覧公開 · 米国株2026-12-12 06:10 JST')
  expect(html).toContain('dateTime="2026-12-10"')
  expect(html).toContain('href="' + ACTIONS_URL + '"')
  expect(html).toContain('GitHub Actions')
})

it('keeps the data-generation clock when no ledger exists', async () => {
  const assets = {
    ...dashboard, ledger_exists: false, ledger_error: null,
    ledger_as_of: null, valuation_as_of: null, holdings: [],
  }
  const { dates, update } = start(Response.json(assets), Response.json(jp), Response.json(us))
  await vi.waitFor(() => expect(update).toHaveBeenCalledTimes(3))
  expect(dates).toMatchObject({
    generated: { dateTime: dashboard.generated_at }, ledger: 'missing', valuation: 'missing',
  })
})

it('keeps the oldest quote day separate and only labels a verified missing view unpublished', async () => {
  const mixed = { ...dashboard, ledger_as_of: null, holdings: [...dashboard.holdings, { ...pricedHolding, ticker: '5678', market_price_as_of: '2026-12-11' }] }
  const { render, update } = start(Response.json(mixed), Response.json({ detail: 'view not found' }, { status: 404 }), new Response(null, { status: 404 }))
  await vi.waitFor(() => expect(update).toHaveBeenCalledTimes(3))
  const text = render().replace(/<[^>]*>/g, '')
  expect(text).toContain('台帳最終記録記録なし')
  expect(text).toContain('保有株の価格基準（銘柄別・最古）2026-12-10')
  expect(text).toContain('一覧公開 · 日本株未公開')
  expect(text).toContain('一覧公開 · 米国株取得できません')
})

it.each([
  { days: ['2026-12-10', null], expected: '一部未評価' },
  { days: [null, '2026-12-10'], expected: '一部未評価' },
  { days: [null], expected: '未評価' },
  { days: [], expected: '記録なし' },
])('distinguishes missing quotes from no holdings without inventing a common date ($days)', async ({ days, expected }) => {
  const holdings = days.map(day => day ? pricedHolding : {
    ...pricedHolding, ticker: '5678', market_price_as_of: null, market_price_yen: null,
    market_value_yen: null, unrealized_pnl_yen: null, unrealized_pnl_pct: null,
  })
  const assets = { ...dashboard, valuation_as_of: null, holdings }
  const { render, update } = start(Response.json(assets), Response.json(jp), Response.json(us))
  await vi.waitFor(() => expect(update).toHaveBeenCalledTimes(3))
  const text = render().replace(/<[^>]*>/g, '')
  expect(text).toContain(`保有株の価格基準${expected}一覧公開 · 日本株`)
  expect(text).not.toContain('2026-12-10')
})

it('does not infer an invalid clock, swap markets, or hide good dates when a ledger fails', async () => {
  const broken = { ...dashboard, ledger_error: 'private', ledger_as_of: null, valuation_as_of: null }
  const { dates, update, render } = start(Response.json(broken), Response.json(us), Response.json({ ...us, published_at: '0' }))
  await vi.waitFor(() => expect(update).toHaveBeenCalledTimes(3))
  expect(dates).toMatchObject({
    generated: { dateTime: dashboard.generated_at }, ledger: 'error', valuation: 'error', JP: 'error', US: 'error',
  })
  expect(render()).not.toMatch(/private|記録なし|未公開|1970/)
})

it.each([
  ['ledger_error', ''], ['ledger_error', '保存済み台帳を読み取れません。'],
  ['valuation_error', ''], ['valuation_error', '市場評価を読み取れません。'],
])('preserves valid generation and per-source dates when %s is reported (%s)', async (field, message) => {
  const broken = { ...dashboard, [field]: message, valuation_as_of: null }
  const { dates, update } = start(Response.json(broken), Response.json(jp), Response.json(us))
  await vi.waitFor(() => expect(update).toHaveBeenCalledTimes(3))
  expect(dates.generated).toEqual({ dateTime: dashboard.generated_at })
  expect(dates.ledger).toEqual(field === 'ledger_error' ? 'error' : { dateTime: dashboard.ledger_as_of })
  expect(dates.valuation).toBe('error')
})

it('does not show dashboard dates from an HTTP 200 body the assets page cannot read', async () => {
  const malformed: Partial<DashboardView> = { ...dashboard }
  delete malformed.unrealized_pnl_pct // Required by the assets page; the three timestamps themselves still parse.
  const { dates, fetch, update, render } = start(Response.json(malformed), Response.json(jp), Response.json(us))
  await vi.waitFor(() => expect(update).toHaveBeenCalledTimes(3))
  expect(fetch.mock.calls.map(([path]) => path)).toEqual(['/api/dashboard', '/api/opportunities/jp', '/api/opportunities/us'])
  expect(dates).toMatchObject({
    generated: 'error', ledger: 'error', valuation: 'error',
    JP: { dateTime: jp.published_at }, US: { dateTime: us.published_at },
  })
  const info = render().replace(/<[^>]*>/g, '')
  expect(info).toContain('資産データ生成取得できません台帳最終記録取得できません保有株の価格基準取得できません')
})

it.each([
  { ...dashboard, generated_at: '2026-12-11' },
  { ...dashboard, ledger_as_of: '2026-12-02T00:00:00' },
  { ...dashboard, valuation_as_of: '2026-12-10T00:00:00+09:00' },
])('rejects the same mismatched portfolio clock types in the settings read', async malformed => {
  const { dates, update } = start(Response.json(malformed), Response.json(jp), Response.json(us))
  await vi.waitFor(() => expect(update).toHaveBeenCalledTimes(3))
  expect(dates).toMatchObject({
    generated: 'error', ledger: 'error', valuation: 'error',
    JP: { dateTime: jp.published_at }, US: { dateTime: us.published_at },
  })
})

it.each([
  { ...us, generation: 'wrong-generation' },
  { ...us, items: [] },
  { ...us, items: [{ ...assessment, quote_date: '2026-12-12' }] },
])('does not claim publication for an HTTP 200 assessment view the report cannot read', async invalid => {
  const { dates, update } = start(Response.json(dashboard), Response.json(jp), Response.json(invalid))
  await vi.waitFor(() => expect(update).toHaveBeenCalledTimes(3))
  expect(dates).toMatchObject({
    generated: { dateTime: dashboard.generated_at }, JP: { dateTime: jp.published_at }, US: 'error',
  })
})

it('keeps the published markets available when the dashboard read fails', async () => {
  const { dates, update } = start(new Response(null, { status: 503 }), Response.json(jp), Response.json(us))
  await vi.waitFor(() => expect(update).toHaveBeenCalledTimes(3))
  expect(dates).toMatchObject({
    generated: 'error', ledger: 'error', valuation: 'error', JP: { dateTime: jp.published_at }, US: { dateTime: us.published_at },
  })
})

it('cancels outstanding settings reads and ignores their late results', async () => {
  const { cancel, fetch, update } = start(Response.json(dashboard), Response.json(jp), new Response(null, { status: 502 }))
  cancel()
  for (const [, init] of fetch.mock.calls) expect(init.signal.aborted).toBe(true)
  await new Promise(resolve => setTimeout(resolve, 0))
  expect(update).not.toHaveBeenCalled()
})

it('ignores an old market completion while the next market source is being read', async () => {
  let finishOld!: (body: Response) => void
  vi.stubGlobal('localStorage', { getItem: () => null })
  vi.stubGlobal('fetch', vi.fn()
    .mockReturnValueOnce(new Promise<Response>(resolve => { finishOld = resolve }))
    .mockResolvedValueOnce(Response.json(us)))
  const update = vi.fn()
  const closeOld = readSystemDateSource('JP', update)
  closeOld()
  const closeNext = readSystemDateSource('US', update)
  try {
    await vi.waitFor(() => expect(update.mock.calls).toEqual([[{ US: { dateTime: us.published_at } }]]))
    finishOld(Response.json(jp))
    await new Promise(resolve => setTimeout(resolve, 0))
    expect(update.mock.calls).toEqual([[{ US: { dateTime: us.published_at } }]])
  } finally {
    closeNext()
  }
})
