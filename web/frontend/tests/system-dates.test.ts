import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { afterEach, expect, it, vi } from 'vitest'

import { readSystemDateSource, type DisplayedDates, type SystemDates } from '../src/api/system-dates'
import { SystemInfo } from '../src/components/AppShell'
import { ACTIONS_URL } from '../src/lib/nav'

const dashboard = {
  generated_at: '2026-12-11T15:44:00Z', ledger_as_of: '2026-12-02T00:00:00+09:00',
  valuation_as_of: '2026-12-10', holdings: [{ market_price_as_of: '2026-12-10' }],
}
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
  const mixed = { ...dashboard, ledger_as_of: null, holdings: [...dashboard.holdings, { market_price_as_of: '2026-12-11' }] }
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
  const holdings = days.map(day => ({ market_price_as_of: day, market_price_yen: day ? '1200' : null }))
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

it.each(['ledger_error', 'valuation_error'])('treats a %s without a message as an error, not an absent record', async field => {
  const broken = { ...dashboard, [field]: '', valuation_as_of: null }
  const { dates, update } = start(Response.json(broken), Response.json(jp), Response.json(us))
  await vi.waitFor(() => expect(update).toHaveBeenCalledTimes(3))
  expect(dates.ledger).toEqual(field === 'ledger_error' ? 'error' : { dateTime: dashboard.ledger_as_of })
  expect(dates.valuation).toBe('error')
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
