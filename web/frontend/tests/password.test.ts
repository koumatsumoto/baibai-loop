import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { describe, expect, it, vi } from 'vitest'

import { PasswordForm, PasswordGate } from '../src/components/PasswordGate'
import {
  PASSWORD_INVALID_NOTICE,
  PASSWORD_REJECTED_NOTICE,
  noticeForAuthRequired,
  resolveViewPasswordSubmit,
} from '../src/lib/password'

function renderForm(notice: string | null): string {
  return renderToStaticMarkup(
    createElement(PasswordForm, {
      value: '',
      notice,
      onValueChange: () => undefined,
      onSubmit: () => undefined,
    }),
  )
}

describe('resolveViewPasswordSubmit', () => {
  it('rejects a non-ASCII password with the invalid notice and yields no password', () => {
    const result = resolveViewPasswordSubmit('ひみつ123')
    expect(result.ok).toBe(false)
    expect(result).toEqual({ ok: false, notice: PASSWORD_INVALID_NOTICE })
  })

  it('accepts a printable-ASCII password and returns it trimmed', () => {
    const result = resolveViewPasswordSubmit('  Str0ng-secret!  ')
    expect(result).toEqual({ ok: true, password: 'Str0ng-secret!' })
  })

  it('treats an empty submit as a no-op with no notice', () => {
    expect(resolveViewPasswordSubmit('   ')).toEqual({ ok: false, notice: null })
  })
})

describe('noticeForAuthRequired', () => {
  it('explains a rejected password on the repeat prompt', () => {
    expect(noticeForAuthRequired('rejected')).toBe(PASSWORD_REJECTED_NOTICE)
  })

  it('shows no notice on a first prompt', () => {
    expect(noticeForAuthRequired('required')).toBeNull()
  })
})

describe('PasswordForm rendering', () => {
  it('associates the visible password label with its input', () => {
    const markup = renderForm(null)
    expect(markup).toContain('<label class="type-heading" for="view-password">閲覧パスワード</label>')
    expect(markup).toMatch(/<input\b[^>]*id="view-password"/)
  })

  it('outlines both controls against the paper outside the control, not only its fill', () => {
    const controls = renderForm(null).match(/<(?:input|button)\b[^>]*>/g)
    expect(controls).toHaveLength(2)
    for (const control of controls ?? []) {
      expect(control).toContain('focus-visible:outline-2')
      expect(control).toContain('focus-visible:outline-offset-2')
      expect(control).toContain('focus-visible:outline-ring')
    }
  })

  it('shows the invalid-input notice when validation fails', () => {
    const markup = renderForm(PASSWORD_INVALID_NOTICE)
    expect(markup).toContain(PASSWORD_INVALID_NOTICE)
    expect(markup).toMatch(/<p class="type-body text-destructive" role="alert">/)
  })

  it('shows the rejected notice when the gate reappears after a 401', () => {
    expect(renderForm(PASSWORD_REJECTED_NOTICE)).toContain(PASSWORD_REJECTED_NOTICE)
  })

  it('renders no alert when there is no notice', () => {
    expect(renderForm(null)).not.toContain('role="alert"')
  })
})

describe('PasswordGate initial rendering', () => {
  it.each([null, ''])('opens the prompt without mounting a protected route for a missing password (%s)', (password) => {
    vi.stubGlobal('localStorage', { getItem: () => password })
    const ProtectedRoute = vi.fn(() => createElement('p', null, 'Protected route'))
    try {
      const markup = renderToStaticMarkup(createElement(PasswordGate, null, createElement(ProtectedRoute)))
      expect(markup).toContain('閲覧パスワード')
      expect(markup).not.toContain('role="alert"')
      expect(ProtectedRoute).not.toHaveBeenCalled()
    } finally {
      vi.unstubAllGlobals()
    }
  })

  it('leaves a storage access failure to the existing page read failure instead of crashing the gate', () => {
    vi.stubGlobal('localStorage', { getItem: () => { throw new DOMException('Storage unavailable', 'SecurityError') } })
    try {
      expect(renderToStaticMarkup(createElement(PasswordGate, null, createElement('p', null, 'Protected route')))).toContain('Protected route')
    } finally {
      vi.unstubAllGlobals()
    }
  })

  it('still mounts the route with a stored password for the server to check', () => {
    vi.stubGlobal('localStorage', { getItem: () => 'synthetic-existing-password' })
    try {
      const markup = renderToStaticMarkup(createElement(PasswordGate, null, createElement('p', null, 'Protected route')))
      expect(markup).toContain('Protected route')
      expect(markup).not.toContain('閲覧パスワード')
    } finally {
      vi.unstubAllGlobals()
    }
  })
})
