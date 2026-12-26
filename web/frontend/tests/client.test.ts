import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { ApiError, fetchJson } from '../src/api/client'
import { opportunityReadFailure } from '../src/api/opportunities'
import { clearViewPassword, getViewPassword, setViewPassword, subscribeAuthRequired } from '../src/api/auth'

function createLocalStorage(): Storage {
  const store = new Map<string, string>()
  return {
    get length() {
      return store.size
    },
    clear: () => store.clear(),
    getItem: (key: string) => store.get(key) ?? null,
    key: (index: number) => Array.from(store.keys())[index] ?? null,
    removeItem: (key: string) => {
      store.delete(key)
    },
    setItem: (key: string, value: string) => {
      store.set(key, value)
    },
  }
}

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  })
}

let fetchMock: ReturnType<typeof vi.fn>

function requestHeaders(): Headers {
  const init = fetchMock.mock.calls[0]?.[1] as RequestInit
  return init.headers as Headers
}

beforeEach(() => {
  vi.stubGlobal('localStorage', createLocalStorage())
  setViewPassword('')
  clearViewPassword()
  fetchMock = vi.fn()
  vi.stubGlobal('fetch', fetchMock)
})

afterEach(() => {
  vi.unstubAllGlobals()
})

describe('fetchJson headers', () => {
  it('uses a cancellable GET for the JSON view, without a caller-controlled method or body', async () => {
    fetchMock.mockResolvedValue(jsonResponse({ ok: true }))
    const signal = new AbortController().signal
    await fetchJson('/api/dashboard', { signal })
    const [url, init] = fetchMock.mock.calls[0]
    expect(url).toBe('/api/dashboard')
    expect(new Request('https://example.test' + url, init).method).toBe('GET')
    expect(init.signal).toBe(signal)
    expect(init.body).toBeUndefined()
    expect(requestHeaders().get('Accept')).toBe('application/json')
  })

  it.each(['/api/dashboard', '/api/opportunities/jp', '/api/strategy'] as const)('adds the existing bearer password for %s', async path => {
    const password = 'stored-view-secret'
    setViewPassword(password)
    fetchMock.mockResolvedValue(jsonResponse({ ok: true }))
    await fetchJson(path)
    expect(requestHeaders().get('Authorization')).toBe(`Bearer ${password}`)
  })

  it('sends no Authorization header when no password is stored (local default)', async () => {
    fetchMock.mockResolvedValue(jsonResponse({ ok: true }))
    await fetchJson('/api/dashboard')
    expect(requestHeaders().get('Authorization')).toBeNull()
  })
})

describe('market publication read state', () => {
  it.each([
    [jsonResponse({ detail: 'view not found' }, 404), 'unpublished'],
    [jsonResponse({ detail: 'unknown API endpoint' }, 404), 'error'],
    [new Response('Not Found', { status: 404 }), 'error'],
  ] as const)('distinguishes a missing publication from a broken route', async (response, expected) => {
    fetchMock.mockResolvedValue(response)
    expect(await fetchJson('/api/opportunities/jp').catch(opportunityReadFailure)).toBe(expected)
  })
})

describe('fetchJson 401 handling', () => {
  it('never requests an unknown page resource or passes it the stored password', async () => {
    setViewPassword('stored-view-secret')
    // Deliberately call past the static route type to exercise the network boundary.
    await expect(Reflect.apply(fetchJson, undefined, ['/manifest.webmanifest'])).rejects.toThrow()
    expect(fetchMock).not.toHaveBeenCalled()
    expect(getViewPassword()).toBe('stored-view-secret')
  })

  it('does not clear or reopen the gate for a forbidden current view', async () => {
    setViewPassword('stored-view-secret')
    const listener = vi.fn()
    const unsubscribe = subscribeAuthRequired(listener)
    fetchMock.mockResolvedValue(jsonResponse({}, 403))
    try {
      await expect(fetchJson('/api/opportunities/jp')).rejects.toMatchObject({ status: 403 })
      expect(requestHeaders().get('Authorization')).toBe('Bearer stored-view-secret')
      expect(getViewPassword()).toBe('stored-view-secret')
      expect(listener).not.toHaveBeenCalled()
    } finally {
      unsubscribe()
    }
  })

  it.each(['/api/dashboard', '/api/opportunities/jp', '/api/strategy'] as const)('clears the rejected password and reopens the gate for %s', async path => {
    setViewPassword('rejected-secret')
    const listener = vi.fn()
    const unsubscribe = subscribeAuthRequired(listener)
    fetchMock.mockResolvedValue(jsonResponse({ detail: 'unauthorized' }, 401))
    try {
      await expect(fetchJson(path)).rejects.toBeInstanceOf(ApiError)
      expect(getViewPassword()).toBeNull()
      expect(listener).toHaveBeenCalledTimes(1)
      expect(listener).toHaveBeenCalledWith('rejected')
    } finally {
      unsubscribe()
    }
  })

  it('signals a first prompt (required) on a 401 with no stored password', async () => {
    const listener = vi.fn()
    const unsubscribe = subscribeAuthRequired(listener)
    fetchMock.mockResolvedValue(jsonResponse({ detail: 'unauthorized' }, 401))
    try {
      await expect(fetchJson('/api/dashboard')).rejects.toBeInstanceOf(ApiError)
      expect(listener).toHaveBeenCalledWith('required')
    } finally {
      unsubscribe()
    }
  })
})

describe('fetchJson non-Latin-1 password self-recovery', () => {
  it('drops an unusable stored password and triggers the gate before any request', async () => {
    // Header values are Latin-1 ByteStrings; a non-ASCII value makes Headers.set throw
    // before the request. The client must recover, not dead-end.
    setViewPassword('ひみつ')
    const listener = vi.fn()
    const unsubscribe = subscribeAuthRequired(listener)
    fetchMock.mockResolvedValue(jsonResponse({ ok: true }))
    try {
      await expect(fetchJson('/api/dashboard')).rejects.toBeInstanceOf(ApiError)
      expect(getViewPassword()).toBeNull()
      expect(listener).toHaveBeenCalledWith('rejected')
      expect(fetchMock).not.toHaveBeenCalled()
    } finally {
      unsubscribe()
    }
  })
})

describe('obsolete 401 responses', () => {
  it('does not reopen the gate for a canceled read after its 401 headers arrive', async () => {
    setViewPassword('current-secret')
    const listener = vi.fn()
    const unsubscribe = subscribeAuthRequired(listener)
    const controller = new AbortController()
    const rejectedView = Promise.resolve(jsonResponse({}, 401))
    fetchMock.mockReturnValueOnce(rejectedView).mockResolvedValueOnce(jsonResponse({ generation: 'current' }))
    try {
      const nextView = rejectedView.then(() => {
        controller.abort()
        return fetchJson('/api/opportunities/us')
      })
      await expect(fetchJson('/api/opportunities/jp', { signal: controller.signal })).rejects.toMatchObject({ status: 401 })
      await expect(nextView).resolves.toEqual({ generation: 'current' })
      expect(listener).not.toHaveBeenCalled()
      expect(getViewPassword()).toBe('current-secret')
    } finally {
      unsubscribe()
    }
  })

  it.each(['owner', 'none'] as const)('does not relock a new owner after a %s request', async (source) => {
    if (source === 'owner') setViewPassword('old-secret')
    let respond!: (response: Response) => void
    fetchMock.mockReturnValue(new Promise<Response>((resolve) => { respond = resolve }))
    const listener = vi.fn()
    const unsubscribe = subscribeAuthRequired(listener)
    try {
      const pending = fetchJson('/api/dashboard')
      setViewPassword('new-secret')
      respond(jsonResponse({}, 401))
      await expect(pending).rejects.toMatchObject({ status: 401 })
      expect(listener).not.toHaveBeenCalled()
      expect(getViewPassword()).toBe('new-secret')
    } finally {
      unsubscribe()
    }
  })


})


describe('auth signal before the password gate subscribes', () => {
  it('does not reset an open prompt when a second unauthenticated request returns 401', async () => {
    const responses: ((response: Response) => void)[] = []
    fetchMock.mockImplementation(() => new Promise<Response>((resolve) => { responses.push(resolve) }))
    const listener = vi.fn()
    const unsubscribe = subscribeAuthRequired(listener)
    try {
      const dashboard = fetchJson('/api/dashboard')
      const jpReports = fetchJson('/api/opportunities/jp')
      responses[0](jsonResponse({}, 401))
      await expect(dashboard).rejects.toMatchObject({ status: 401 })
      expect(listener).toHaveBeenCalledExactlyOnceWith('required')
      // The user may already be typing in the prompt opened by the first response.
      responses[1](jsonResponse({}, 401))
      await expect(jpReports).rejects.toMatchObject({ status: 401 })
      expect(listener).toHaveBeenCalledExactlyOnceWith('required')
    } finally {
      unsubscribe()
    }
  })

  it('keeps a rejected prompt when an already-started passwordless request returns 401', async () => {
    setViewPassword('ひみつ')
    const listener = vi.fn()
    const unsubscribe = subscribeAuthRequired(listener)
    try {
      await expect(fetchJson('/api/dashboard')).rejects.toMatchObject({ status: 401 })
      fetchMock.mockResolvedValue(jsonResponse({}, 401))
      await expect(fetchJson('/api/opportunities/jp')).rejects.toMatchObject({ status: 401 })
      expect(listener).toHaveBeenCalledExactlyOnceWith('rejected')
    } finally {
      unsubscribe()
    }
  })

  it('allows a new rejection after the user submits another password', async () => {
    fetchMock.mockResolvedValue(jsonResponse({}, 401))
    const listener = vi.fn()
    const unsubscribe = subscribeAuthRequired(listener)
    try {
      await expect(fetchJson('/api/dashboard')).rejects.toMatchObject({ status: 401 })
      setViewPassword('another-rejected-secret')
      await expect(fetchJson('/api/dashboard')).rejects.toMatchObject({ status: 401 })
      expect(listener.mock.calls).toEqual([['required'], ['rejected']])
    } finally {
      unsubscribe()
    }
  })

  it('replays a synchronous invalid-header rejection after initial mounting', async () => {
    setViewPassword('ひみつ')
    await expect(fetchJson('/api/dashboard')).rejects.toBeInstanceOf(ApiError)
    expect(fetchMock).not.toHaveBeenCalled()
    const listener = vi.fn()
    const unsubscribe = subscribeAuthRequired(listener)
    try {
      expect(listener).toHaveBeenCalledExactlyOnceWith('rejected')
    } finally {
      unsubscribe()
    }
  })

  it('keeps a required prompt through resubscription, but clears it for a new submit', async () => {
    fetchMock.mockResolvedValue(jsonResponse({}, 401))
    await expect(fetchJson('/api/dashboard')).rejects.toBeInstanceOf(ApiError)
    const first = vi.fn()
    subscribeAuthRequired(first)()
    expect(first).toHaveBeenCalledExactlyOnceWith('required')
    const second = vi.fn()
    subscribeAuthRequired(second)()
    expect(second).toHaveBeenCalledExactlyOnceWith('required')
    setViewPassword('new-view-secret')
    const afterSubmit = vi.fn()
    subscribeAuthRequired(afterSubmit)()
    expect(afterSubmit).not.toHaveBeenCalled()
  })
})
