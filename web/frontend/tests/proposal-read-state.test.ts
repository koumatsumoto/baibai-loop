import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { MemoryRouter } from 'react-router'
import { afterEach, expect, it, vi } from 'vitest'

import { ApiError, fetchJson } from '../src/api/client'
import type { LatestProposalView, ProposalHistoryView } from '../src/api/types'
import { ProposalPage } from '../src/pages/ProposalHistoryPage'
import { newProposalFixture } from './fixtures/proposals'

const proposalViewFixture = (): ProposalHistoryView => ({ generated_at: '2026-11-14T03:00:00Z', status: 'ready', error: null, proposals: [newProposalFixture], unavailable_proposal_ids: [] })

const hooks = vi.hoisted(() => ({
  values: new Map<number, unknown>(),
  setters: [] as ReturnType<typeof vi.fn>[],
  effects: [] as (() => () => void)[],
  params: new URLSearchParams(),
}))
vi.mock('react', async original => ({
  ...await original<typeof import('react')>(),
  useState: (initial: unknown) => {
    const index = hooks.setters.length
    const setter = vi.fn()
    hooks.setters.push(setter)
    return [hooks.values.has(index) ? hooks.values.get(index) : initial, setter]
  },
  useEffect: (setup: () => () => void) => { hooks.effects.push(setup) },
}))
vi.mock('react-router', async original => ({ ...await original<typeof import('react-router')>(), useSearchParams: () => [hooks.params] }))
vi.mock('../src/api/client', async original => ({ ...await original<typeof import('../src/api/client')>(), fetchJson: vi.fn() }))

function resetHooks() {
  hooks.values.clear()
  hooks.setters = []
  hooks.effects = []
  hooks.params = new URLSearchParams()
}

afterEach(() => {
  vi.resetAllMocks()
  vi.unstubAllGlobals()
  resetHooks()
})

it('opens a selected report at its summary rather than inheriting the list scroll position', () => {
  const scrollTo = vi.fn()
  vi.stubGlobal('window', { scrollTo })
  hooks.params = new URLSearchParams({ proposal: 'saved-proposal', ticker: '4755' })
  ProposalPage()
  hooks.effects[1]()
  expect(scrollTo).toHaveBeenCalledExactlyOnceWith(0, 0)
})

it('loads only the saved report through the normal API client', async () => {
  const view = proposalViewFixture()
  vi.mocked(fetchJson).mockResolvedValue(view)
  expect(renderToStaticMarkup(ProposalPage())).toContain('日本株の提案履歴を読み込んでいます')
  const cleanup = hooks.effects[0]()
  expect(fetchJson).toHaveBeenCalledExactlyOnceWith('/api/proposal/history', { signal: expect.any(AbortSignal) })
  await Promise.resolve()
  expect(hooks.setters[0]).toHaveBeenCalledExactlyOnceWith(view)
  expect(hooks.setters[1]).not.toHaveBeenCalled()
  cleanup()
})

it('keeps a transport failure distinct from a valid empty report', async () => {
  const failure = new Error('transport failed')
  vi.mocked(fetchJson).mockRejectedValue(failure)
  ProposalPage()
  hooks.effects[0]()
  await Promise.resolve()
  await Promise.resolve()
  expect(hooks.setters[1]).toHaveBeenCalledWith(failure)
  resetHooks()
  hooks.values.set(1, failure)
  const html = renderToStaticMarkup(ProposalPage())
  expect(html).toContain('日本株の提案履歴の通信エラー')
  expect(html).toContain('transport failed')
  expect(html).not.toContain('保存済み提案はありません')
})

it('shows a missing served artifact as pending, not an empty history or a generic error', async () => {
  const missing = new ApiError(404, 'Not Found')
  vi.mocked(fetchJson).mockRejectedValue(missing)
  ProposalPage()
  hooks.effects[0]()
  await Promise.resolve()
  await Promise.resolve()
  expect(hooks.setters[1]).toHaveBeenCalledExactlyOnceWith(missing)
  resetHooks()
  hooks.values.set(1, missing)
  const html = renderToStaticMarkup(ProposalPage())
  expect(html).toContain('日本株の提案履歴は配信準備中です')
  expect(html).toContain('表示データが未配信です')
  expect(html).not.toContain('提案履歴の通信エラー')
  expect(html).not.toContain('保存済みレポートはありません')
})

it.each(['success', 'failure'] as const)('ignores an old %s after leaving and re-entering the page', async result => {
  let resolveOld!: (view: ProposalHistoryView) => void
  let rejectOld!: (error: Error) => void
  vi.mocked(fetchJson).mockReturnValueOnce(new Promise((resolve, reject) => {
    resolveOld = resolve
    rejectOld = reject
  }))
  ProposalPage()
  const oldSetters = [...hooks.setters]
  const cleanup = hooks.effects[0]()
  const oldSignal = vi.mocked(fetchJson).mock.calls[0][1]?.signal
  cleanup()
  expect(oldSignal?.aborted).toBe(true)

  resetHooks()
  const newView: ProposalHistoryView = { ...proposalViewFixture(), status: 'empty', proposals: [] }
  vi.mocked(fetchJson).mockResolvedValueOnce(newView)
  ProposalPage()
  hooks.effects[0]()
  await Promise.resolve()
  if (result === 'success') resolveOld(proposalViewFixture())
  else rejectOld(new Error('obsolete request'))
  await Promise.resolve()
  await Promise.resolve()
  expect(oldSetters[0]).not.toHaveBeenCalled()
  expect(oldSetters[1]).not.toHaveBeenCalled()
  expect(hooks.setters[0]).toHaveBeenCalledExactlyOnceWith(newView)
  expect(hooks.setters[1]).not.toHaveBeenCalled()
  expect(fetchJson).toHaveBeenCalledTimes(2)
})

const unreadableHistory: ProposalHistoryView = {
  generated_at: '2026-11-14T02:00:00Z',
  status: 'unavailable',
  error: '保存提案の履歴を読み取れません。',
  proposals: [],
  unavailable_proposal_ids: ['unreadable-prior-id'],
}
const independentlyReady: LatestProposalView = {
  generated_at: '2026-11-14T03:00:00Z',
  status: 'ready',
  error: null,
  proposal: newProposalFixture,
}
const exactId = newProposalFixture.proposal_id
const exactTicker = newProposalFixture.items[0].ticker

it('opens the exact latest JP report even if the history index or object cannot be read', async () => {
  for (const fromMissingObject of [false, true]) {
    resetHooks()
    vi.mocked(fetchJson).mockClear()
    vi.mocked(fetchJson).mockResolvedValueOnce(independentlyReady)
    hooks.params = new URLSearchParams({ proposal: exactId, ticker: exactTicker })
    if (fromMissingObject) hooks.values.set(1, new ApiError(404, 'Not Found'))
    else hooks.values.set(0, unreadableHistory)
    expect(renderToStaticMarkup(createElement(MemoryRouter, null, ProposalPage()))).toContain('日本株の保存レポートを確認しています')
    const cleanup = hooks.effects[2]()
    expect(fetchJson).toHaveBeenCalledExactlyOnceWith('/api/proposal/latest', { signal: expect.any(AbortSignal) })
    await Promise.resolve()
    expect(hooks.setters[2]).toHaveBeenCalledExactlyOnceWith({ proposalId: exactId, ticker: exactTicker, view: independentlyReady })
    cleanup()
    hooks.setters = []
    hooks.values.set(2, { proposalId: exactId, ticker: exactTicker, view: independentlyReady })
    const html = renderToStaticMarkup(createElement(MemoryRouter, null, ProposalPage()))
    expect(html).toContain('指定された最新の保存レポートを表示しています。')
    expect(html).toContain(exactId)
    expect(html).not.toContain('日本株の保存済みレポートはありません')
  }
})

it.each([
  ['wrong ticker', { proposal: exactId, ticker: '0000' }],
  ['old ID', { proposal: 'different-prior-id', ticker: exactTicker }],
])('does not substitute the latest JP report for %s', (_case, query) => {
  hooks.params = new URLSearchParams(query)
  hooks.values.set(0, unreadableHistory)
  hooks.values.set(2, { proposalId: query.proposal, ticker: query.ticker, view: independentlyReady })
  const html = renderToStaticMarkup(createElement(MemoryRouter, null, ProposalPage()))
  expect(html).toContain('日本株の売買提案を読み取れません')
  expect(html).not.toContain('指定された最新の保存レポートを表示しています。')
  expect(html).not.toContain(exactId)
})

it('does not re-read latest when this exact JP report is disputed by the history result', () => {
  hooks.params = new URLSearchParams({ proposal: exactId, ticker: exactTicker })
  hooks.values.set(0, { ...unreadableHistory, unavailable_proposal_ids: [exactId] })
  expect(renderToStaticMarkup(createElement(MemoryRouter, null, ProposalPage()))).toContain('日本株の売買提案を読み取れません')
  hooks.effects[2]()
  expect(fetchJson).not.toHaveBeenCalled()
})

it.each(['empty', 'ready', 'partial'] as const)('opens the exact latest JP report when a %s history object is older', async status => {
  const stale: ProposalHistoryView = {
    ...proposalViewFixture(), status,
    proposals: status === 'empty' ? [] : [{ ...newProposalFixture, proposal_id: 'older' }],
    error: status === 'partial' ? 'older missing' : null,
    unavailable_proposal_ids: status === 'partial' ? ['another-older'] : [],
  }
  hooks.params = new URLSearchParams({ proposal: exactId, ticker: exactTicker })
  hooks.values.set(0, stale)
  vi.mocked(fetchJson).mockResolvedValueOnce(independentlyReady)
  ProposalPage()
  const cleanup = hooks.effects[2]()
  await Promise.resolve()
  expect(fetchJson).toHaveBeenCalledExactlyOnceWith('/api/proposal/latest', { signal: expect.any(AbortSignal) })
  expect(hooks.setters[2]).toHaveBeenCalledExactlyOnceWith({ proposalId: exactId, ticker: exactTicker, view: independentlyReady })
  cleanup()
  hooks.values.set(2, { proposalId: exactId, ticker: exactTicker, view: independentlyReady })
  const html = renderToStaticMarkup(createElement(MemoryRouter, null, ProposalPage()))
  expect(html).toContain(exactId)
  expect(html).toContain('指定された最新の保存レポートを表示しています。')
})
